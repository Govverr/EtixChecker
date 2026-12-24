"""AdsPower Local API asynchronous client."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional
import httpx

from src.utils.logger import LOGGER


class AdsPowerClient:
    """Client for AdsPower Local REST API."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:50325",
        fallback_url: str = "http://local.adspower.net:50325",
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.fallback_url = fallback_url.rstrip("/")
        self.timeout = timeout
        self._active_base_url: Optional[str] = self.base_url
        self._cached_groups: List[Dict[str, Any]] = []
        self._groups_cached_at: float = 0.0

    async def _request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        json_data: Optional[Dict[str, Any]] = None,
        retries: int = 3,
    ) -> Dict[str, Any]:
        """Send HTTP request with automatic URL fallback and rate limit handling."""
        urls_to_try = [self.base_url, self.fallback_url]
        if self._active_base_url and self._active_base_url in urls_to_try:
            urls_to_try.remove(self._active_base_url)
            urls_to_try.insert(0, self._active_base_url)

        last_err: Optional[Exception] = None
        for attempt in range(retries):
            for b_url in urls_to_try:
                full_url = f"{b_url}{endpoint}"
                try:
                    async with httpx.AsyncClient(timeout=self.timeout) as client:
                        resp = await client.request(
                            method=method,
                            url=full_url,
                            params=params,
                            json=json_data,
                        )
                        data = resp.json()
                        msg = str(data.get("msg", "")).lower()
                        if data.get("code") == -1 and "too many request" in msg:
                            LOGGER.warning(f"AdsPower API rate limit reached ({endpoint}). Waiting 1.1s before retrying...")
                            await asyncio.sleep(1.1)
                            break
                        if data.get("code") == 0:
                            self._active_base_url = b_url
                        return data
                except Exception as exc:
                    last_err = exc
                    continue

        LOGGER.error(f"AdsPower API request failed for {endpoint}: {last_err}")
        return {"code": -1, "msg": f"Connection failed: {last_err}", "data": {}}

    async def check_status(self) -> bool:
        """Check if AdsPower Local API is alive."""
        res = await self._request("GET", "/status")
        return res.get("code") == 0

    async def get_groups(self, page_size: int = 100, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Get all profile groups with cache support to avoid rate limits."""
        now = time.time()
        if not force_refresh and self._cached_groups and (now - self._groups_cached_at < 30.0):
            return self._cached_groups

        res = await self._request("GET", "/api/v1/group/list", params={"page_size": page_size})
        if res.get("code") == 0:
            groups = res.get("data", {}).get("list", [])
            self._cached_groups = groups
            self._groups_cached_at = now
            return groups
        return self._cached_groups if self._cached_groups else []

    async def find_group_id_by_name(
        self,
        group_name: str,
        cached_groups: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[str]:
        """Find group_id by exact or partial name match."""
        groups = cached_groups if cached_groups is not None else await self.get_groups()
        target = group_name.strip().lower()
        for g in groups:
            g_name = g.get("group_name", "").strip().lower()
            if g_name == target or target in g_name:
                return str(g.get("group_id"))
        return None

    async def get_profiles_by_group(
        self,
        group_id: Optional[str] = None,
        group_name: Optional[str] = None,
        page_size: int = 100,
    ) -> List[Dict[str, Any]]:
        """
        Get all profiles in a given group, paginating through all available pages.
        If group_name is None, empty, or 'Все группы', fetches profiles across all groups.
        """
        is_all = not group_name or group_name.strip().lower() in ("все группы", "all groups", "все профили", "all")
        if not group_id and group_name and not is_all:
            group_id = await self.find_group_id_by_name(group_name)
            if not group_id:
                LOGGER.warning(f"Group '{group_name}' not found in AdsPower.")
                return []

        all_profiles: List[Dict[str, Any]] = []
        page = 1
        while True:
            params: Dict[str, Any] = {"page_size": page_size, "page": page}
            if group_id:
                params["group_id"] = group_id

            res = await self._request("GET", "/api/v1/user/list", params=params)
            if res.get("code") != 0:
                break

            p_list = res.get("data", {}).get("list", [])
            if not p_list:
                break

            all_profiles.extend(p_list)
            if len(p_list) < page_size:
                break

            page += 1
            await asyncio.sleep(0.3)

        return all_profiles

    async def start_browser(
        self,
        user_id: str,
        open_tabs: int = 1,
        headless: bool = False,
    ) -> Optional[str]:
        """
        Start browser for profile user_id and return WebSocket debugging URL.
        """
        params: Dict[str, Any] = {
            "user_id": user_id,
            "open_tabs": open_tabs,
        }
        if headless:
            params["headless"] = "1"

        res = await self._request("GET", "/api/v1/browser/start", params=params)
        if res.get("code") == 0:
            ws_puppeteer = res.get("data", {}).get("ws", {}).get("puppeteer")
            if ws_puppeteer:
                return str(ws_puppeteer)
        LOGGER.warning(f"Failed to start AdsPower browser for {user_id}: {res.get('msg')}")
        return None

    async def update_profile_proxy(
        self,
        user_id: str,
        proxy_config: Dict[str, Any],
    ) -> bool:
        """
        Update the proxy configuration of an existing AdsPower profile via Local REST API.
        Enables In-Place Hot-Swap v2 without creating new profiles or exceeding subscription limits.
        Sends POST /api/v1/user/update.
        """
        body = {
            "user_id": user_id,
            "user_proxy_config": proxy_config,
        }
        res = await self._request("POST", "/api/v1/user/update", json_data=body)
        if res.get("code") == 0:
            LOGGER.info(f"Successfully updated proxy for profile {user_id} in AdsPower")
            return True
        LOGGER.warning(f"Failed to update proxy for profile {user_id}: {res.get('msg')}")
        return False

    async def delete_profiles(self, user_ids: List[str]) -> bool:
        """
        Delete existing AdsPower profiles via POST /api/v1/user/delete.
        """
        clean_ids = [str(uid).strip() for uid in user_ids if str(uid).strip()]
        if not clean_ids:
            return False
        res = await self._request("POST", "/api/v1/user/delete", json_data={"user_ids": clean_ids})
        if res.get("code") == 0:
            LOGGER.info(f"Successfully deleted AdsPower profile(s): {clean_ids}")
            return True
        LOGGER.warning(f"Failed to delete AdsPower profile(s) {clean_ids}: {res.get('msg')}")
        return False

    async def create_profile(
        self,
        name: str,
        group_id: str,
        proxy_config: Dict[str, Any],
        fingerprint_config: Optional[Dict[str, Any]] = None,
        domain_name: str = "",
        open_urls: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Create a brand-new AdsPower profile via POST /api/v1/user/create.
        Uses AdsPower's native fingerprint generator (equivalent to UI 'New Fingerprint').
        """
        fp_cfg = fingerprint_config or {
            "automatic_timezone": "1",
            "language_switch": "1",
            "webrtc": "disabled",
        }
        body: Dict[str, Any] = {
            "name": name,
            "group_id": str(group_id) if group_id else "0",
            "domain_name": domain_name,
            "open_urls": open_urls or [],
            "user_proxy_config": proxy_config,
            "fingerprint_config": fp_cfg,
        }
        res = await self._request("POST", "/api/v1/user/create", json_data=body)
        if res.get("code") == 0:
            data = res.get("data") or {}
            new_id = data.get("id")
            if new_id:
                LOGGER.info(
                    f"Successfully created AdsPower profile '{name}' (ID: {new_id}, group_id: {group_id})"
                )
                return {
                    "user_id": str(new_id),
                    "serial_number": str(data.get("serial_number", "")),
                    "name": name,
                }
        LOGGER.warning(f"Failed to create AdsPower profile '{name}': {res.get('msg')}")
        return None

    async def delete_profile_cache(
        self,
        user_id: str,
        cache_types: Optional[List[str]] = None,
    ) -> bool:
        """
        Clear cache data strictly for a single stopped AdsPower profile via
        POST /api/v2/browser-profile/delete-cache.
        """
        body = {
            "profile_id": [str(user_id)],
            "type": cache_types or ["cookie", "local_storage", "history", "image_file"],
        }
        res = await self._request("POST", "/api/v2/browser-profile/delete-cache", json_data=body)
        if res.get("code") == 0:
            LOGGER.info(f"Successfully cleared cache for profile {user_id} in AdsPower")
            return True
        LOGGER.warning(f"Failed to clear cache for profile {user_id}: {res.get('msg')}")
        return False

    @staticmethod
    def parse_proxy_string(proxy_str: str) -> Optional[Dict[str, Any]]:
        """
        Parse proxy string into AdsPower user_proxy_config dictionary.
        Supports:
          - host:port:user:pass
          - user:pass@host:port
          - http://user:pass@host:port
          - socks5://user:pass@host:port
          - host:port
        """
        raw = proxy_str.strip()
        if not raw:
            return None

        # Strip pipe metadata tags (e.g. |PVgzj) and comments
        raw = raw.split("|")[0].split("#")[0].strip()
        if not raw:
            return None

        proxy_type = "http"
        if raw.startswith("socks5://"):
            proxy_type = "socks5"
            raw = raw[len("socks5://") :]
        elif raw.startswith("http://"):
            proxy_type = "http"
            raw = raw[len("http://") :]
        elif raw.startswith("https://"):
            proxy_type = "https"
            raw = raw[len("https://") :]

        user = ""
        password = ""
        host = ""
        port = ""

        if "@" in raw:
            # user:pass@host:port
            auth, host_port = raw.split("@", 1)
            if ":" in auth:
                user, password = auth.split(":", 1)
            else:
                user = auth
            if ":" in host_port:
                host, port = host_port.split(":", 1)
            else:
                host = host_port
        elif raw.count(":") == 3:
            # host:port:user:pass
            parts = raw.split(":")
            host, port, user, password = parts[0], parts[1], parts[2], parts[3]
        elif raw.count(":") == 1:
            # host:port
            host, port = raw.split(":")
        else:
            return None

        return {
            "proxy_soft": "other",
            "proxy_type": proxy_type,
            "proxy_host": host.strip(),
            "proxy_port": port.strip(),
            "proxy_user": user.strip(),
            "proxy_password": password.strip(),
            "proxy_url": "",
        }

    async def stop_browser(self, user_id: str) -> bool:
        """Stop browser instance for profile user_id."""
        res = await self._request("GET", "/api/v1/browser/stop", params={"user_id": user_id})
        if res.get("code") == 0:
            LOGGER.info(f"Successfully stopped browser for profile {user_id}")
            return True
        LOGGER.warning(f"Failed to stop browser {user_id}: {res.get('msg')}")
        return False

    async def get_active_browsers(self) -> List[str]:
        """Get list of active browser user_ids."""
        res = await self._request("GET", "/api/v1/browser/active")
        if res.get("code") == 0:
            items = res.get("data", {}).get("list", [])
            active_ids = []
            for item in items:
                if isinstance(item, dict):
                    uid = item.get("user_id") or item.get("id")
                    if uid:
                        active_ids.append(str(uid))
                elif isinstance(item, (str, int)):
                    active_ids.append(str(item))
            return active_ids
        return []

    async def stop_all_active_browsers(self) -> int:
        """Stop all currently open AdsPower browsers."""
        active = await self.get_active_browsers()
        count = 0
        for uid in active:
            if await self.stop_browser(uid):
                count += 1
        return count
