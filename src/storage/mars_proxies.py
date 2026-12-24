"""MarsProxies provider client supporting Residential (EU sticky HTTP 7d), ISP, and Mobile pools."""

from __future__ import annotations

from dataclasses import dataclass
import random
import string
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx

from src.adspower.client import AdsPowerClient
from src.config.settings import AppConfig
from src.storage.proxy_manager import ProxyManager
from src.utils.logger import LOGGER

# Default pool of EU member-state ISO alpha-2 country codes
EU_COUNTRIES: Tuple[str, ...] = (
    "de", "nl", "fr", "pl", "es", "it", "se", "fi",
    "at", "be", "cz", "dk", "ie", "pt", "ro", "hu",
    "gr", "sk", "bg", "hr", "lt", "lv", "ee", "si",
)

MARS_API_BASE_URL = "https://api.marsproxies.com"


@dataclass
class MarsProxyAllocation:
    """Represents a single allocated MarsProxies endpoint ready for AdsPower user_proxy_config."""

    proxy_config: Dict[str, Any]
    proxy_key: str
    country: str
    session_id: str
    lifetime: str
    proxy_type: str


class MarsProxiesClient:
    """
    Client for MarsProxies dynamic Residential proxy generation and optional REST API
    account/order queries (Bearer token auth).
    """

    def __init__(
        self,
        enabled: bool = False,
        api_token: str = "",
        proxy_type: str = "residential",
        protocol: str = "http",
        host: str = "ultra.marsproxies.com",
        port: str = "44443",
        username: str = "",
        password: str = "",
        params_target: str = "password",
        session_lifetime: str = "7d",
        countries_csv: str = "",
        api_base_url: str = MARS_API_BASE_URL,
        timeout: float = 12.0,
    ) -> None:
        self.enabled = enabled
        self.api_token = api_token.strip()
        self.proxy_type = (proxy_type or "residential").strip().lower()
        if self.proxy_type not in ("residential", "isp", "mobile"):
            self.proxy_type = "residential"
        self.protocol = (protocol or "http").strip().lower()
        if self.protocol not in ("http", "https", "socks5"):
            self.protocol = "http"
        self.host = host.strip()
        self.port = str(port).strip()
        self.username = username.strip()
        self.password = password.strip()
        self.params_target = (params_target or "password").strip().lower()
        if self.params_target not in ("password", "username"):
            self.params_target = "password"
        self.session_lifetime = (session_lifetime or "7d").strip()
        self.countries = self.parse_countries(countries_csv)
        self.api_base_url = api_base_url.rstrip("/")
        self.timeout = timeout

        self._used_sessions: Set[str] = set()
        self._last_country: Optional[str] = None
        self._static_pool: List[str] = []
        self._used_static_proxies: Set[str] = set()

    @classmethod
    def from_config(cls, config: AppConfig) -> "MarsProxiesClient":
        """Build MarsProxiesClient strictly from AppConfig (.env)."""
        return cls(
            enabled=bool(getattr(config, "mars_proxy_enabled", False)),
            api_token=str(getattr(config, "mars_api_token", "")),
            proxy_type=str(getattr(config, "mars_proxy_type", "residential")),
            protocol=str(getattr(config, "mars_proxy_protocol", "http")),
            host=str(getattr(config, "mars_proxy_host", "ultra.marsproxies.com")),
            port=str(getattr(config, "mars_proxy_port", "44443")),
            username=str(getattr(config, "mars_proxy_user", "")),
            password=str(getattr(config, "mars_proxy_pass", "")),
            params_target=str(getattr(config, "mars_params_target", "password")),
            session_lifetime=str(getattr(config, "mars_session_lifetime", "7d")),
            countries_csv=str(getattr(config, "mars_countries", "")),
        )

    @staticmethod
    def parse_countries(countries_csv: str) -> List[str]:
        """Parse comma-separated 2-letter ISO codes, defaulting to EU_COUNTRIES."""
        if not countries_csv or not countries_csv.strip():
            return list(EU_COUNTRIES)
        parsed: List[str] = []
        for token in countries_csv.split(","):
            code = token.strip().lower()
            if len(code) == 2 and code.isalpha() and code not in parsed:
                parsed.append(code)
        return parsed if parsed else list(EU_COUNTRIES)

    def is_configured(self) -> bool:
        """Return True when MarsProxies is enabled and has sufficient credentials for the selected type."""
        if not self.enabled:
            return False
        if self.proxy_type == "residential":
            return bool(self.host and self.port and self.username and self.password)
        return bool(self.api_token or self._static_pool)

    def generate_session_id(self, length: int = 8) -> str:
        """Generate a unique lowercase alphanumeric sticky session ID (default 8 chars)."""
        alphabet = string.ascii_lowercase + string.digits
        for _ in range(100):
            sid = "".join(random.choices(alphabet, k=length))
            if sid not in self._used_sessions:
                self._used_sessions.add(sid)
                return sid
        # Fallback with expanded search space
        sid = "".join(random.choices(alphabet, k=length))
        self._used_sessions.add(sid)
        return sid

    def _pick_country(self, country: Optional[str] = None) -> str:
        """Pick requested country or a random EU country rotating away from the last used one."""
        if country and len(country.strip()) == 2 and country.strip().isalpha():
            chosen = country.strip().lower()
            self._last_country = chosen
            return chosen

        candidates = list(self.countries) if self.countries else list(EU_COUNTRIES)
        if len(candidates) > 1 and self._last_country in candidates:
            rotated = [c for c in candidates if c != self._last_country]
            chosen = random.choice(rotated)
        else:
            chosen = random.choice(candidates)
        self._last_country = chosen
        return chosen

    def generate_residential_proxy(
        self,
        country: Optional[str] = None,
        lifetime: Optional[str] = None,
    ) -> Optional[MarsProxyAllocation]:
        """
        Generate a fresh MarsProxies Residential sticky HTTP proxy configuration.
        Appends inline targeting & session modifiers:
          _country-<cc>_session-<8chars>_lifetime-<duration>
        """
        if not (self.host and self.port and self.username and self.password):
            LOGGER.warning("MarsProxies residential credentials are incomplete in .env.")
            return None

        chosen_country = self._pick_country(country)
        session_id = self.generate_session_id(length=8)
        chosen_lifetime = (lifetime or self.session_lifetime or "7d").strip()
        modifiers = f"_country-{chosen_country}_session-{session_id}_lifetime-{chosen_lifetime}"

        if self.params_target == "username":
            proxy_user = f"{self.username}{modifiers}"
            proxy_password = self.password
        else:
            proxy_user = self.username
            proxy_password = f"{self.password}{modifiers}"

        proxy_config: Dict[str, Any] = {
            "proxy_soft": "other",
            "proxy_type": self.protocol,
            "proxy_host": self.host,
            "proxy_port": self.port,
            "proxy_user": proxy_user,
            "proxy_password": proxy_password,
            "proxy_url": "",
        }
        proxy_key = f"{self.host}:{self.port}:{chosen_country}:{session_id}"
        LOGGER.info(
            f"Generated MarsProxies Residential endpoint ({self.protocol.upper()}, "
            f"country={chosen_country.upper()}, session={session_id}, lifetime={chosen_lifetime})"
        )
        return MarsProxyAllocation(
            proxy_config=proxy_config,
            proxy_key=proxy_key,
            country=chosen_country,
            session_id=session_id,
            lifetime=chosen_lifetime,
            proxy_type="residential",
        )

    def _auth_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_token}",
            "Accept": "application/json",
        }

    async def get_residential_account_info(self) -> Optional[Dict[str, Any]]:
        """
        Query MarsProxies Residential account summary via GET /v1/residential/me.
        Never logs or exposes raw API token.
        """
        if not self.api_token:
            LOGGER.warning("MARS_API_TOKEN is not set in .env; cannot query MarsProxies account balance.")
            return None

        url = f"{self.api_base_url}/v1/residential/me"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.get(url, headers=self._auth_headers())
                if resp.status_code != 200:
                    LOGGER.warning(f"MarsProxies API /v1/residential/me returned HTTP {resp.status_code}")
                    return None
                data = resp.json()
                return data if isinstance(data, dict) else {"data": data}
        except Exception as exc:
            LOGGER.warning(f"MarsProxies API account info request failed: {exc}")
            return None

    async def fetch_static_proxies(self, proxy_type: Optional[str] = None) -> List[str]:
        """
        Attempt to retrieve ISP/Mobile proxy strings from MarsProxies REST API.
        Gracefully returns [] if the endpoint is unavailable or token is missing.
        """
        ptype = (proxy_type or self.proxy_type or "isp").strip().lower()
        if ptype not in ("isp", "mobile"):
            ptype = "isp"
        if not self.api_token:
            return []

        endpoints = [f"/v1/{ptype}/orders", f"/v1/{ptype}/proxies"]
        for ep in endpoints:
            url = f"{self.api_base_url}{ep}"
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    resp = await client.get(url, headers=self._auth_headers())
                    if resp.status_code != 200:
                        continue
                    extracted = ProxyManager.extract_proxies_from_text(resp.text)
                    if extracted:
                        self._static_pool = list(dict.fromkeys(extracted))
                        LOGGER.info(
                            f"Fetched {len(self._static_pool)} MarsProxies {ptype.upper()} proxies via {ep}"
                        )
                        return list(self._static_pool)
            except Exception as exc:
                LOGGER.debug(f"MarsProxies static fetch notice ({ep}): {exc}")
                continue
        return []

    async def allocate_proxy(self, proxy_manager: Optional[Any] = None) -> Optional[MarsProxyAllocation]:
        """
        Allocate a fresh proxy according to configured proxy_type:
          - 'residential': dynamic EU sticky HTTP string (default 7d)
          - 'isp' / 'mobile': pick unused static proxy from MarsProxies API, falling back to proxy_manager
        """
        if self.proxy_type == "residential":
            return self.generate_residential_proxy()

        # ISP or Mobile static pool flow
        if not self._static_pool:
            await self.fetch_static_proxies(self.proxy_type)

        in_use: Set[str] = set()
        if proxy_manager is not None and hasattr(proxy_manager, "in_use_proxies"):
            in_use = set(proxy_manager.in_use_proxies)

        for raw_proxy in self._static_pool:
            if raw_proxy in self._used_static_proxies or raw_proxy in in_use:
                continue
            parsed = AdsPowerClient.parse_proxy_string(raw_proxy)
            if not parsed:
                continue
            if not raw_proxy.startswith(("http://", "https://", "socks5://")):
                parsed["proxy_type"] = self.protocol
            self._used_static_proxies.add(raw_proxy)
            proxy_key = f"{parsed['proxy_host']}:{parsed['proxy_port']}"
            return MarsProxyAllocation(
                proxy_config=parsed,
                proxy_key=proxy_key,
                country="eu",
                session_id="",
                lifetime="static",
                proxy_type=self.proxy_type,
            )

        # Fallback to ProxyManager local pool if ISP/Mobile API returned nothing
        if proxy_manager is not None and hasattr(proxy_manager, "get_next_available_proxy"):
            next_proxy = proxy_manager.get_next_available_proxy()
            if next_proxy:
                raw_proxy, pool_type = next_proxy
                parsed = AdsPowerClient.parse_proxy_string(raw_proxy)
                if parsed:
                    if not raw_proxy.startswith(("http://", "https://", "socks5://")):
                        parsed["proxy_type"] = self.protocol
                    proxy_key = f"{parsed['proxy_host']}:{parsed['proxy_port']}"
                    return MarsProxyAllocation(
                        proxy_config=parsed,
                        proxy_key=proxy_key,
                        country="pool",
                        session_id="",
                        lifetime=pool_type,
                        proxy_type=self.proxy_type,
                    )

        LOGGER.warning(f"MarsProxies could not allocate a fresh {self.proxy_type.upper()} proxy.")
        return None
