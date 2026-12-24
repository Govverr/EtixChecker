"""Playwright CDP connection pool over AdsPower browsers."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set
try:
    from rebrowser_playwright.async_api import (
        Browser,
        BrowserContext,
        Page,
        Playwright,
        async_playwright,
    )
except ImportError:
    from playwright.async_api import (
        Browser,
        BrowserContext,
        Page,
        Playwright,
        async_playwright,
    )

from src.adspower.client import AdsPowerClient
from src.adspower.profile_manager import AdsPowerProfileManager
from src.browser.human_actions import deep_storage_wipe
from src.config.settings import AppConfig
from src.domain.enums import ProfileRole
from src.domain.models import AdsPowerProfile
from src.etix.detector import EtixDetector
from src.storage.mars_proxies import MarsProxiesClient
from src.utils.logger import LOGGER


@dataclass
class BrowserWorker:
    """Worker encapsulating an AdsPower profile and its Playwright CDP connection."""
    profile: AdsPowerProfile
    browser: Browser
    context: BrowserContext
    page: Page
    worker_index: int


class CDPBrowserPool:
    """Manages concurrent Playwright browser sessions connected to AdsPower."""

    def __init__(
        self,
        config: AppConfig,
        client: AdsPowerClient,
        profile_manager: AdsPowerProfileManager,
        detector: Optional[EtixDetector] = None,
        proxy_manager: Optional[Any] = None,
        mars_client: Optional[MarsProxiesClient] = None,
    ) -> None:
        self.config = config
        self.client = client
        self.profile_manager = profile_manager
        self.detector = detector or EtixDetector(config)
        self.proxy_manager = proxy_manager
        self.mars_client = mars_client
        self.playwright: Optional[Playwright] = None
        self.workers: List[BrowserWorker] = []
        self._lock = asyncio.Lock()
        self._owned_open_user_ids: Set[str] = set()
        self.consecutive_bv_count: int = 0
        self.MAX_CONSECUTIVE_BV: int = 8

    async def validate_worker_connection(
        self,
        worker: BrowserWorker,
        timeout_s: float = 3.0,
    ) -> tuple[bool, str]:
        """
        Validate that the worker's browser has a working proxy and active internet connection.
        Inspects start.adspower.net with up to timeout_s (3.0s) polling:
          - If Proxy failure or Chrome error -> immediate (False, reason)
          - If valid public IPv4 resolved -> immediate (True, ip)
          - If timeout expires with '---.---.---.---' -> (False, "IP detection timed out")
        If start page is blank or not start.adspower.net, runs a lightweight probe ping.
        """
        page = worker.page
        try:
            curr_url = (page.url or "").lower()
            if "start.adspower.net" in curr_url:
                start_time = asyncio.get_running_loop().time()
                while (asyncio.get_running_loop().time() - start_time) < timeout_s:
                    # 1. Check for immediate proxy failure or Chrome error
                    is_failure, reason = await self.detector.is_adspower_proxy_failure(page)
                    if is_failure:
                        return False, reason

                    # 2. Check for resolved public IP
                    resolved_ip = await self.detector.extract_resolved_ip_from_start_page(page)
                    if resolved_ip:
                        return True, f"Verified IP: {resolved_ip}"

                    await asyncio.sleep(0.25)

                # Final check after timeout
                is_failure, reason = await self.detector.is_adspower_proxy_failure(page)
                if is_failure:
                    return False, reason

                resolved_ip = await self.detector.extract_resolved_ip_from_start_page(page)
                if resolved_ip:
                    return True, f"Verified IP: {resolved_ip}"

                return False, "Proxy timed out (IP stayed '---.---.---.---' on start.adspower.net)"

            # Fallback probe if start.adspower.net was not opened (e.g. blank page or custom URL)
            if "chrome-error://" in curr_url or "about:error" in curr_url:
                return False, f"Chrome network error: {curr_url}"

            try:
                probe_resp = await page.request.get("http://cp.cloudflare.com/generate_204", timeout=2500)
                if probe_resp.status in (200, 204):
                    return True, "Probe 204 successful"
                return False, f"Probe returned unexpected status {probe_resp.status}"
            except Exception as probe_err:
                return False, f"Probe connection failed: {probe_err}"

        except Exception as exc:
            return False, f"Health check exception: {exc}"

    async def _initialize_slot(
        self,
        slot_idx: int,
        initial_profile: AdsPowerProfile,
        max_swaps: int = 3,
    ) -> Optional[BrowserWorker]:
        """
        Initialize and validate a single worker slot with up to max_swaps replacements.
        If proxy fails, cleanly closes browser, marks profile failed (without writing to audit files),
        and hot-swaps from group 'Inventory Etix (DO NOT TOUCH)'.
        """
        swaps_done = 0
        current_profile: Optional[AdsPowerProfile] = initial_profile

        while swaps_done <= max_swaps:
            if not current_profile:
                async with self._lock:
                    current_profile = self.profile_manager.get_next_available_reserve()
                if not current_profile:
                    LOGGER.warning(
                        f"[Slot #{slot_idx}] No reserve profiles available in group for replacement."
                    )
                    return None

            LOGGER.info(
                f"[Slot #{slot_idx}] Launching profile '{current_profile.name}' (ID: {current_profile.user_id}, "
                f"attempt {swaps_done + 1}/{max_swaps + 1})..."
            )
            worker = await self._connect_profile(current_profile, worker_index=slot_idx)
            if not worker:
                LOGGER.warning(
                    f"[Slot #{slot_idx}] Failed to connect profile '{current_profile.name}'."
                )
                try:
                    await self.client.stop_browser(current_profile.user_id)
                except Exception:
                    pass
                current_profile.is_open = False
                self._owned_open_user_ids.discard(current_profile.user_id)
                self.profile_manager.mark_profile_failed(current_profile)
                swaps_done += 1
                current_profile = None
                continue

            # Validate connection (Pre-flight Health Check with 3s threshold)
            is_healthy, status_msg = await self.validate_worker_connection(worker, timeout_s=3.0)
            if is_healthy:
                LOGGER.info(
                    f"[Slot #{slot_idx}] Profile '{current_profile.name}' VERIFIED HEALTHY ({status_msg})."
                )
                return worker

            # Health check failed -> cleanly close browser immediately
            LOGGER.warning(
                f"[Slot #{slot_idx}] Profile '{current_profile.name}' (ID: {current_profile.user_id}) "
                f"FAILED health check: {status_msg}. Closing browser immediately..."
            )
            try:
                await worker.browser.close()
            except Exception:
                pass
            try:
                await self.client.stop_browser(current_profile.user_id)
            except Exception:
                pass
            current_profile.is_open = False
            self._owned_open_user_ids.discard(current_profile.user_id)
            self.profile_manager.mark_profile_failed(current_profile)
            # NOTE: Do NOT log to bad_proxies.txt or blocked_profiles.txt on startup (user requirement)

            swaps_done += 1
            if swaps_done <= max_swaps:
                async with self._lock:
                    current_profile = self.profile_manager.get_next_available_reserve()
                if current_profile:
                    LOGGER.info(
                        f"[Slot #{slot_idx}] Hot-Swapping with reserve profile '{current_profile.name}' "
                        f"(ID: {current_profile.user_id}, replacement {swaps_done}/{max_swaps})..."
                    )
                else:
                    LOGGER.error(
                        f"[Slot #{slot_idx}] No more reserve profiles available in group for hot-swap."
                    )
                    return None
            else:
                LOGGER.error(
                    f"[Slot #{slot_idx}] Exceeded max replacements ({max_swaps}) for this slot."
                )
                return None

        return None

    async def initialize(self, count_needed: Optional[int] = None) -> List[BrowserWorker]:
        """
        Launch active profiles and establish verified CDP connections in parallel batches.
        Performs Pre-flight Health Check on every profile (3.0s threshold).
        Failing profiles are cleanly closed and replaced up to 3 times per slot
        with fresh reserve profiles from group 'Inventory Etix (DO NOT TOUCH)'.
        """
        if count_needed is not None and count_needed > 0:
            target_count = count_needed
        else:
            free_profiles = self.profile_manager.get_available_free_profiles()
            target_count = len(free_profiles)

        selected_profiles = self.profile_manager.allocate_random_profiles(target_count)
        LOGGER.info(
            f"Allocated {len(selected_profiles)} initial profiles for browser pool (target: {target_count})."
        )

        if not selected_profiles:
            LOGGER.error("No available free profiles in AdsPower group to initialize!")
            return []

        if not self.playwright:
            self.playwright = await async_playwright().start()

        # Launch and validate slots in batches of 3 to avoid overwhelming local system
        batch_size = 3
        verified_workers: List[BrowserWorker] = []

        for i in range(0, len(selected_profiles), batch_size):
            batch = selected_profiles[i : i + batch_size]
            tasks = [
                self._initialize_slot(
                    slot_idx=i + offset + 1,
                    initial_profile=profile,
                    max_swaps=3,
                )
                for offset, profile in enumerate(batch)
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for res in results:
                if isinstance(res, BrowserWorker) and res is not None:
                    verified_workers.append(res)
                elif isinstance(res, Exception):
                    LOGGER.error(f"Slot initialization raised exception: {res}")
            await asyncio.sleep(0.5)

        # Normalize worker indices
        for idx, w in enumerate(verified_workers, 1):
            w.worker_index = idx

        self.workers = verified_workers
        # Register active proxies in proxy_manager for strict Collision Prevention
        if self.proxy_manager and hasattr(self.proxy_manager, "in_use_proxies"):
            for w in self.workers:
                if w.profile.proxy_key:
                    self.proxy_manager.in_use_proxies.add(w.profile.proxy_key)

        LOGGER.info(
            f"CDP Browser Pool initialization complete: {len(self.workers)}/{target_count} "
            f"confirmed healthy workers ready for checking."
        )
        return self.workers

    async def ensure_pool_size(self, count_needed: int) -> List[BrowserWorker]:
        """
        Lazily replenish worker pool up to count_needed right before a show runs.
        Avoids opening idle replacement windows after cart failures.
        """
        deficit = max(0, count_needed - len(self.workers))
        if deficit <= 0:
            return self.workers

        if not self.playwright:
            self.playwright = await async_playwright().start()

        new_profiles = self.profile_manager.allocate_random_profiles(deficit)
        if not new_profiles:
            LOGGER.warning(
                f"Pool replenishment requested {deficit} worker(s), but no free reserve profiles remain."
            )
            return self.workers

        LOGGER.info(
            f"Replenishing pool before next show: launching {len(new_profiles)} worker(s) "
            f"(current: {len(self.workers)}, target: {count_needed})."
        )
        start_idx = len(self.workers) + 1
        max_swaps = max(1, int(getattr(self.config, "max_proxy_swaps", 2)))
        tasks = [
            self._initialize_slot(slot_idx=start_idx + offset, initial_profile=prof, max_swaps=max_swaps)
            for offset, prof in enumerate(new_profiles)
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for res in results:
            if isinstance(res, BrowserWorker) and res is not None:
                self.workers.append(res)
                if self.proxy_manager and hasattr(self.proxy_manager, "in_use_proxies") and res.profile.proxy_key:
                    self.proxy_manager.in_use_proxies.add(res.profile.proxy_key)
            elif isinstance(res, Exception):
                LOGGER.error(f"Pool replenishment raised exception: {res}")

        for idx, w in enumerate(self.workers, 1):
            w.worker_index = idx
        return self.workers

    async def _connect_profile(
        self,
        profile: AdsPowerProfile,
        worker_index: int,
    ) -> Optional[BrowserWorker]:
        """Start single AdsPower profile and connect via CDP with strict rollback on failure."""
        started_in_adspower = False
        try:
            ws_url = await self.client.start_browser(
                user_id=profile.user_id,
                open_tabs=1,
                headless=self.config.headless,
            )
            if not ws_url:
                raise RuntimeError(f"AdsPower failed to start profile {profile.user_id}")

            started_in_adspower = True
            self._owned_open_user_ids.add(profile.user_id)
            profile.ws_endpoint = ws_url
            profile.is_open = True

            assert self.playwright is not None
            browser = await self.playwright.chromium.connect_over_cdp(
                ws_url,
                slow_mo=self.config.slowmo_ms,
                timeout=self.config.nav_timeout,
            )

            context = browser.contexts[0] if browser.contexts else await browser.new_context()

            # Enhanced tab sanitization: briefly wait for AdsPower start tab to appear if only blank
            pages = list(context.pages)
            if not pages or all(((p.url or "").strip().lower() in ("", "about:blank")) for p in pages):
                for _ in range(5):
                    await asyncio.sleep(0.1)
                    pages = list(context.pages)
                    if any("start.adspower.net" in (p.url or "").lower() for p in pages):
                        break
                    if any(((p.url or "").strip().lower() not in ("", "about:blank")) for p in pages):
                        break

            if not pages:
                page = await context.new_page()
            else:
                # Prefer start.adspower.net tab or first non-blank tab
                chosen = None
                for p in pages:
                    u = (p.url or "").lower()
                    if "start.adspower.net" in u:
                        chosen = p
                        break
                if chosen is None:
                    for p in pages:
                        u = (p.url or "").strip().lower()
                        if u and u != "about:blank":
                            chosen = p
                            break
                page = chosen or pages[0]
                for extra_page in pages:
                    if extra_page is page:
                        continue
                    try:
                        await extra_page.close()
                    except Exception:
                        pass

            try:
                await page.bring_to_front()
            except Exception:
                pass

            page.set_default_navigation_timeout(self.config.nav_timeout)
            page.set_default_timeout(self.config.click_timeout)

            # Mask CDP / Runtime.enable traps in console serialization and navigator
            try:
                await context.add_init_script("""
                    (() => {
                        try {
                            const origDebug = console.debug;
                            console.debug = function(...args) {
                                return origDebug.apply(console, args);
                            };
                            Object.defineProperty(navigator, 'webdriver', {
                                get: () => undefined,
                                configurable: true
                            });
                        } catch (e) {}
                    })();
                """)
            except Exception:
                pass

            # Global auto-confirm handler for native browser dialogs (e.g. Confirm Form Resubmission)
            async def _default_dialog_handler(dialog):
                LOGGER.info(
                    f"[Worker #{worker_index}] Intercepted browser dialog: type='{dialog.type}', "
                    f"message='{dialog.message}' -> Auto-accepting..."
                )
                try:
                    await dialog.accept()
                except Exception as diag_err:
                    LOGGER.debug(f"Dialog accept error: {diag_err}")

            page.on("dialog", _default_dialog_handler)

            subnet = EtixDetector.extract_ip_subnet(profile.proxy_key)
            LOGGER.info(
                f"[Worker #{worker_index}] Connected profile '{profile.name}' (ID: {profile.user_id}) "
                f"via proxy {profile.proxy_key} (Subnet: {subnet})"
            )

            return BrowserWorker(
                profile=profile,
                browser=browser,
                context=context,
                page=page,
                worker_index=worker_index,
            )
        except Exception as exc:
            LOGGER.error(f"Error connecting profile {profile.user_id}: {exc}")
            if started_in_adspower:
                LOGGER.warning(
                    f"Rolling back orphaned AdsPower browser for profile {profile.user_id}..."
                )
                try:
                    await self.client.stop_browser(profile.user_id)
                except Exception:
                    pass
                profile.is_open = False
                self._owned_open_user_ids.discard(profile.user_id)
            return None

    def record_hard_verdict_bv(self) -> bool:
        """Record a hard verdict='bv' event. Returns True if circuit breaker threshold (8) is reached."""
        self.consecutive_bv_count += 1
        LOGGER.warning(
            f"Circuit Breaker count: {self.consecutive_bv_count}/{self.MAX_CONSECUTIVE_BV} consecutive DataDome 'bv' verdicts."
        )
        return self.consecutive_bv_count >= self.MAX_CONSECUTIVE_BV

    def reset_circuit_breaker(self) -> None:
        """Reset circuit breaker counter upon successful navigation or ready worker."""
        if self.consecutive_bv_count > 0:
            LOGGER.debug(f"Resetting circuit breaker (was {self.consecutive_bv_count}).")
            self.consecutive_bv_count = 0

    def is_circuit_breaker_tripped(self) -> bool:
        """Check if circuit breaker has tripped."""
        return self.consecutive_bv_count >= self.MAX_CONSECUTIVE_BV

    async def in_place_proxy_swap(
        self,
        worker: BrowserWorker,
        reason: str = "In-Place Proxy Swap",
    ) -> Optional[BrowserWorker]:
        """
        Executes In-Place Hot-Swap v2 on an existing AdsPower profile:
          1. Deep Storage Wipe (wiping localStorage, cookies, caches).
          2. Closes browser window & stops AdsPower instance cleanly.
          3. Releases previous proxy from in_use_proxies and marks it bad.
          4. Allocates next clean proxy from ProxyManager (good -> slow) without collisions.
          5. Updates profile in AdsPower via POST /api/v1/user/update.
          6. Launches browser and reconnects Playwright CDP.
          7. Validates connection (Pre-flight 3s health check).
          8. Two-Level Cascade: If external proxy pool is exhausted, smoothly falls back
             to replace_worker_with_reserve from target AdsPower group (up to 3 replacements).
        """
        async with self._lock:
            LOGGER.warning(
                f"[Worker #{worker.worker_index}] Initiating In-Place Hot-Swap v2 for profile '{worker.profile.name}' (ID: {worker.profile.user_id}). Reason: {reason}"
            )
            old_proxy = worker.profile.proxy_key

            # 1. Deep Storage Wipe before closing browser
            try:
                if worker.page and not worker.page.is_closed():
                    await deep_storage_wipe(worker.page)
            except Exception as wipe_err:
                LOGGER.debug(f"[Worker #{worker.worker_index}] Deep storage wipe notice: {wipe_err}")

            # 2. Close browser session and stop in AdsPower
            try:
                await asyncio.wait_for(worker.browser.close(), timeout=2.5)
            except Exception:
                pass
            try:
                await self.client.stop_browser(worker.profile.user_id)
            except Exception:
                pass
            worker.profile.is_open = False
            self._owned_open_user_ids.discard(worker.profile.user_id)

            # 3. Mark old proxy as bad in ProxyManager and release it
            if old_proxy:
                if self.proxy_manager and hasattr(self.proxy_manager, "mark_proxy_bad"):
                    self.proxy_manager.mark_proxy_bad(old_proxy, reason=reason)
                if self.profile_manager:
                    self.profile_manager.record_bad_proxy(old_proxy, reason)

            # 4. Try allocating next clean proxy from ProxyManager
            allocated_proxy = None
            if self.proxy_manager and hasattr(self.proxy_manager, "get_next_available_proxy"):
                next_proxy = self.proxy_manager.get_next_available_proxy()
                if next_proxy:
                    allocated_proxy, pool_type = next_proxy
                    LOGGER.info(
                        f"[Worker #{worker.worker_index}] Allocated clean {pool_type.upper()} proxy for In-Place Hot-Swap: {allocated_proxy}"
                    )

            # 5. If clean external proxy available -> perform In-Place update on existing profile
            if allocated_proxy:
                parsed_cfg = AdsPowerClient.parse_proxy_string(allocated_proxy)
                if parsed_cfg:
                    update_ok = await self.client.update_profile_proxy(
                        user_id=worker.profile.user_id,
                        proxy_config=parsed_cfg,
                    )
                    if update_ok:
                        # Update in-memory profile proxy details
                        worker.profile.proxy_host = parsed_cfg["proxy_host"]
                        worker.profile.proxy_port = parsed_cfg["proxy_port"]
                        worker.profile.proxy_user = parsed_cfg.get("proxy_user", "")
                        worker.profile.proxy_password = parsed_cfg.get("proxy_password", "")
                        worker.profile.proxy_type = parsed_cfg.get("proxy_type", "http")

                        # Reconnect profile with new proxy
                        new_worker = await self._connect_profile(worker.profile, worker_index=worker.worker_index)
                        if new_worker:
                            # Pre-flight health check
                            is_healthy, status_msg = await self.validate_worker_connection(new_worker, timeout_s=3.0)
                            if is_healthy:
                                if worker in self.workers:
                                    idx = self.workers.index(worker)
                                    self.workers[idx] = new_worker
                                else:
                                    self.workers.append(new_worker)
                                LOGGER.info(
                                    f"[Worker #{worker.worker_index}] In-Place Hot-Swap v2 SUCCESS! Reconnected profile '{worker.profile.name}' with proxy {allocated_proxy} ({status_msg})."
                                )
                                return new_worker
                            else:
                                LOGGER.warning(
                                    f"[Worker #{worker.worker_index}] In-Place proxy {allocated_proxy} failed health check: {status_msg}. Closing browser..."
                                )
                                try:
                                    await asyncio.wait_for(new_worker.browser.close(), timeout=2.5)
                                except Exception:
                                    pass
                                try:
                                    await self.client.stop_browser(worker.profile.user_id)
                                except Exception:
                                    pass
                                self._owned_open_user_ids.discard(worker.profile.user_id)
                                if self.proxy_manager and hasattr(self.proxy_manager, "mark_proxy_bad"):
                                    self.proxy_manager.mark_proxy_bad(allocated_proxy, reason=f"In-Place Health Check Failed: {status_msg}")
                    else:
                        LOGGER.warning(
                            f"[Worker #{worker.worker_index}] AdsPower API update_profile_proxy failed for {worker.profile.user_id}."
                        )
                        if self.proxy_manager and hasattr(self.proxy_manager, "release_proxy"):
                            self.proxy_manager.release_proxy(allocated_proxy)

            # 6. Two-Level Cascade Fallback:
            # If external proxy pool is exhausted or in-place update failed, fall back to reserve profiles from group
            LOGGER.warning(
                f"[Worker #{worker.worker_index}] External proxy pool exhausted or In-Place swap unavailable. "
                f"Falling back to Cascade Level 2: Reserve profiles from AdsPower group..."
            )
            return await self._replace_worker_with_reserve_unlocked(worker, reason=reason)

    async def _allocate_fresh_proxy_config(self) -> Optional[tuple[Dict[str, Any], str, str]]:
        """
        Allocate a fresh proxy from MarsProxies (priority) or local ProxyManager.
        Returns (user_proxy_config, proxy_key, source_label) or None.
        """
        if self.mars_client and self.mars_client.is_configured():
            alloc = await self.mars_client.allocate_proxy(proxy_manager=self.proxy_manager)
            if alloc:
                label = f"MarsProxies/{alloc.proxy_type}/{alloc.country.upper()}"
                return alloc.proxy_config, alloc.proxy_key, label

        if self.proxy_manager and hasattr(self.proxy_manager, "get_next_available_proxy"):
            next_proxy = self.proxy_manager.get_next_available_proxy()
            if next_proxy:
                raw_proxy, pool_type = next_proxy
                parsed = AdsPowerClient.parse_proxy_string(raw_proxy)
                if parsed:
                    return parsed, raw_proxy, f"LocalPool/{pool_type}"

        return None

    async def recreate_profile_with_fresh_proxy(
        self,
        worker: BrowserWorker,
        reason: str = "DataDome block",
    ) -> Optional[BrowserWorker]:
        """
        Variant B profile recreation with fresh fingerprint & MarsProxies EU HTTP proxy:
          1. Close & stop banned profile (NO cookie/cache clearing on the new profile).
          2. Record old proxy as bad & old profile as blocked.
          3. Verify a fresh proxy source is available (else cascade directly to reserve).
          4. Delete old banned profile in AdsPower (generates brand-new fingerprint on create).
          5. Up to max_proxy_swaps (default 2) attempts:
             - Attempt 1: create brand-new profile in same group_id with fresh proxy.
             - Attempt 2 (if proxy failed start.adspower.net check): update proxy on that fresh profile.
             - Connect & run 3s start.adspower.net health check (NO cookie wipe).
          6. If all proxy attempts fail, cascade cleanly to reserve profiles from AdsPower group.
        """
        async with self._lock:
            max_attempts = max(1, int(getattr(self.config, "max_proxy_swaps", 2)))
            old_profile = worker.profile
            old_user_id = old_profile.user_id
            old_name = old_profile.name
            old_group_id = old_profile.group_id
            old_group_name = old_profile.group_name
            old_proxy = old_profile.proxy_key

            LOGGER.warning(
                f"[Worker #{worker.worker_index}] Initiating Variant B profile recreation for "
                f"'{old_name}' (ID: {old_user_id}). Reason: {reason} (max proxy attempts: {max_attempts})"
            )

            # 1. Close & stop banned browser immediately
            try:
                await asyncio.wait_for(worker.browser.close(), timeout=2.5)
            except Exception:
                pass
            try:
                await self.client.stop_browser(old_user_id)
            except Exception:
                pass
            old_profile.is_open = False
            self._owned_open_user_ids.discard(old_user_id)

            # 2. Record bad proxy & blocked profile
            if old_proxy:
                if self.proxy_manager and hasattr(self.proxy_manager, "mark_proxy_bad"):
                    self.proxy_manager.mark_proxy_bad(old_proxy, reason=reason)
                if self.profile_manager:
                    self.profile_manager.record_bad_proxy(old_proxy, reason)
            if self.profile_manager:
                self.profile_manager.record_blocked_profile(old_profile, reason)
                self.profile_manager.mark_profile_failed(old_profile)

            # 3. Allocate first fresh proxy before deleting old profile
            first_alloc = await self._allocate_fresh_proxy_config()
            if not first_alloc:
                LOGGER.warning(
                    f"[Worker #{worker.worker_index}] No fresh proxy available from MarsProxies or local pool. "
                    f"Cascading to reserve profiles from AdsPower group..."
                )
                return await self._replace_worker_with_reserve_unlocked(worker, reason=reason, already_closed=True)

            # 4. Delete old banned profile (with 1 retry for rate limit)
            deleted = await self.client.delete_profiles([old_user_id])
            if not deleted:
                await asyncio.sleep(1.1)
                deleted = await self.client.delete_profiles([old_user_id])

            if not deleted:
                LOGGER.warning(
                    f"[Worker #{worker.worker_index}] Could not delete old profile {old_user_id} in AdsPower. "
                    f"Falling back to reserve profiles..."
                )
                if self.proxy_manager and hasattr(self.proxy_manager, "release_proxy"):
                    self.proxy_manager.release_proxy(first_alloc[1])
                return await self._replace_worker_with_reserve_unlocked(worker, reason=reason, already_closed=True)

            # Remove deleted profile from in-memory pool list
            if self.profile_manager and hasattr(self.profile_manager, "profiles"):
                if old_profile in self.profile_manager.profiles:
                    self.profile_manager.profiles.remove(old_profile)

            await asyncio.sleep(0.4)

            # 5. Create fresh profile (attempt 1) and retry proxy up to max_attempts (default 2)
            new_profile: Optional[AdsPowerProfile] = None
            for attempt in range(1, max_attempts + 1):
                alloc = first_alloc if attempt == 1 else await self._allocate_fresh_proxy_config()
                if not alloc:
                    LOGGER.warning(
                        f"[Worker #{worker.worker_index}] Proxy allocation exhausted on attempt {attempt}/{max_attempts}."
                    )
                    break

                proxy_cfg, proxy_key, source_label = alloc
                if self.proxy_manager and hasattr(self.proxy_manager, "in_use_proxies"):
                    self.proxy_manager.in_use_proxies.add(proxy_key)

                if new_profile is None:
                    created = await self.client.create_profile(
                        name=old_name,
                        group_id=old_group_id,
                        proxy_config=proxy_cfg,
                    )
                    if not created:
                        await asyncio.sleep(1.1)
                        created = await self.client.create_profile(
                            name=old_name,
                            group_id=old_group_id,
                            proxy_config=proxy_cfg,
                        )
                    if not created:
                        LOGGER.error(
                            f"[Worker #{worker.worker_index}] Failed to create replacement profile '{old_name}' in AdsPower."
                        )
                        if self.proxy_manager and hasattr(self.proxy_manager, "release_proxy"):
                            self.proxy_manager.release_proxy(proxy_key)
                        break

                    new_profile = AdsPowerProfile(
                        user_id=created["user_id"],
                        name=created.get("name", old_name),
                        serial_number=created.get("serial_number", ""),
                        group_id=old_group_id,
                        group_name=old_group_name,
                        proxy_host=proxy_cfg.get("proxy_host", ""),
                        proxy_port=proxy_cfg.get("proxy_port", ""),
                        proxy_user=proxy_cfg.get("proxy_user", ""),
                        proxy_password=proxy_cfg.get("proxy_password", ""),
                        proxy_type=proxy_cfg.get("proxy_type", "http"),
                        role=ProfileRole.IN_USE,
                    )
                    if self.profile_manager and hasattr(self.profile_manager, "profiles"):
                        self.profile_manager.profiles.append(new_profile)
                else:
                    # Attempt 2+: fresh profile already has a brand-new fingerprint & zero cookies
                    upd_ok = await self.client.update_profile_proxy(new_profile.user_id, proxy_cfg)
                    if not upd_ok:
                        LOGGER.warning(
                            f"[Worker #{worker.worker_index}] Failed to update proxy on recreated profile {new_profile.user_id}."
                        )
                        if self.proxy_manager and hasattr(self.proxy_manager, "release_proxy"):
                            self.proxy_manager.release_proxy(proxy_key)
                        continue
                    new_profile.proxy_host = proxy_cfg.get("proxy_host", "")
                    new_profile.proxy_port = proxy_cfg.get("proxy_port", "")
                    new_profile.proxy_user = proxy_cfg.get("proxy_user", "")
                    new_profile.proxy_password = proxy_cfg.get("proxy_password", "")
                    new_profile.proxy_type = proxy_cfg.get("proxy_type", "http")

                LOGGER.info(
                    f"[Worker #{worker.worker_index}] Launching recreated profile '{new_profile.name}' "
                    f"(NEW ID: {new_profile.user_id}, source: {source_label}, attempt {attempt}/{max_attempts})..."
                )
                new_worker = await self._connect_profile(new_profile, worker_index=worker.worker_index)
                if not new_worker:
                    try:
                        await self.client.stop_browser(new_profile.user_id)
                    except Exception:
                        pass
                    new_profile.is_open = False
                    self._owned_open_user_ids.discard(new_profile.user_id)
                    if self.proxy_manager and hasattr(self.proxy_manager, "release_proxy"):
                        self.proxy_manager.release_proxy(proxy_key)
                    continue

                # Pre-flight start.adspower.net check (3s). NO cookie/cache wipe on recreated profile!
                is_healthy, status_msg = await self.validate_worker_connection(new_worker, timeout_s=3.0)
                if is_healthy:
                    if worker in self.workers:
                        idx = self.workers.index(worker)
                        self.workers[idx] = new_worker
                    else:
                        self.workers.append(new_worker)
                    LOGGER.info(
                        f"[Worker #{worker.worker_index}] Variant B recreation SUCCESS! "
                        f"'{new_profile.name}' ({old_user_id} -> {new_profile.user_id}) via {source_label} ({status_msg})."
                    )
                    return new_worker

                LOGGER.warning(
                    f"[Worker #{worker.worker_index}] Recreated profile proxy failed start.adspower.net check "
                    f"({status_msg}) on attempt {attempt}/{max_attempts}. Closing browser..."
                )
                try:
                    await asyncio.wait_for(new_worker.browser.close(), timeout=2.5)
                except Exception:
                    pass
                try:
                    await self.client.stop_browser(new_profile.user_id)
                except Exception:
                    pass
                new_profile.is_open = False
                self._owned_open_user_ids.discard(new_profile.user_id)
                if self.proxy_manager and hasattr(self.proxy_manager, "mark_proxy_bad"):
                    self.proxy_manager.mark_proxy_bad(proxy_key, reason=f"Recreated health check failed: {status_msg}")

            # 6. Exhausted max_attempts -> keep fresh closed profile as reserve & cascade to reserve pool
            if new_profile is not None:
                new_profile.is_open = False
                new_profile.role = ProfileRole.RESERVE
            LOGGER.warning(
                f"[Worker #{worker.worker_index}] Variant B recreation exhausted {max_attempts} proxy attempt(s). "
                f"Falling back to reserve profiles from AdsPower group..."
            )
            return await self._replace_worker_with_reserve_unlocked(worker, reason=reason, already_closed=True)

    async def replace_worker_with_reserve(
        self,
        failing_worker: BrowserWorker,
        reason: str = "DataDome block",
        max_attempts: Optional[int] = None,
    ) -> Optional[BrowserWorker]:
        """
        Public thread-safe interface for worker hot-swap.
        If auto_swap_profile_proxy is True:
          - If recreate_profile_on_swap is True and MarsProxies (or local proxy pool) is configured:
              Variant B: delete banned profile + create fresh profile with new fingerprint & proxy (max_proxy_swaps).
          - Else: Level 1 In-Place Hot-Swap v2 (updating proxy via API).
          - Level 2 fallback: Reserve profiles from AdsPower group.
        If auto_swap_profile_proxy is False:
          Immediately closes problematic profile and switches to reserve profile from group.
        """
        auto_swap_enabled = getattr(self.config, "auto_swap_profile_proxy", True)
        if auto_swap_enabled:
            recreate_enabled = getattr(self.config, "recreate_profile_on_swap", True)
            mars_client = getattr(self, "mars_client", None)
            proxy_manager = getattr(self, "proxy_manager", None)
            has_mars = bool(mars_client and mars_client.is_configured())
            if recreate_enabled and (has_mars or proxy_manager is not None):
                return await self.recreate_profile_with_fresh_proxy(failing_worker, reason=reason)
            return await self.in_place_proxy_swap(failing_worker, reason=reason)

        LOGGER.info(
            f"[Worker #{failing_worker.worker_index}] Автоматическая замена прокси в профиле выключена в настройках. "
            f"Закрываем проблемный профиль '{failing_worker.profile.name}' ({failing_worker.profile.user_id}) "
            f"и переключаемся на резервный профиль из папки AdsPower..."
        )
        async with self._lock:
            return await self._replace_worker_with_reserve_unlocked(
                failing_worker, reason=reason, max_attempts=max_attempts
            )

    async def _replace_worker_with_reserve_unlocked(
        self,
        failing_worker: BrowserWorker,
        reason: str = "DataDome block",
        max_attempts: Optional[int] = None,
        already_closed: bool = False,
    ) -> Optional[BrowserWorker]:
        """
        Internal implementation of reserve profile hot-swap assuming self._lock is already held.
        """
        LOGGER.warning(
            f"Initiating Reserve Hot-Swap for Worker #{failing_worker.worker_index} ({failing_worker.profile.user_id}). Reason: {reason}"
        )
        if not already_closed:
            # 1. Record failing proxy as session bad, record blocked profile, and mark profile failed
            if failing_worker.profile.proxy_key:
                self.profile_manager.record_bad_proxy(failing_worker.profile.proxy_key, reason)
                if self.proxy_manager and hasattr(self.proxy_manager, "mark_proxy_bad"):
                    self.proxy_manager.mark_proxy_bad(failing_worker.profile.proxy_key, reason=reason)
            self.profile_manager.record_blocked_profile(failing_worker.profile, reason)
            self.profile_manager.mark_profile_failed(failing_worker.profile)

            # 2. Close failing browser
            try:
                await asyncio.wait_for(failing_worker.browser.close(), timeout=2.5)
            except Exception:
                pass
            try:
                await self.client.stop_browser(failing_worker.profile.user_id)
            except Exception:
                pass
            failing_worker.profile.is_open = False
            self._owned_open_user_ids.discard(failing_worker.profile.user_id)

            # Release old proxy if tracked
            if failing_worker.profile.proxy_key and self.proxy_manager and hasattr(self.proxy_manager, "release_proxy"):
                self.proxy_manager.release_proxy(failing_worker.profile.proxy_key)

        # 3. Iterate through available reserve profiles until one connects and passes health check
        profiles_list = getattr(self.profile_manager, "profiles", []) if self.profile_manager else []
        attempt_limit = max_attempts if max_attempts is not None else max(10, len(profiles_list))
        attempt = 0

        while attempt < attempt_limit:
            attempt += 1
            reserve_prof = self.profile_manager.get_next_available_reserve()
            if not reserve_prof:
                LOGGER.error(
                    f"[Worker #{failing_worker.worker_index}] No reserve profiles available in target group for hot-swap (attempt {attempt}/{attempt_limit})!"
                )
                break

            LOGGER.info(
                f"[Worker #{failing_worker.worker_index}] Trying reserve profile '{reserve_prof.name}' "
                f"({reserve_prof.user_id}, attempt {attempt}/{attempt_limit}) with native settings..."
            )

            # Connect new reserve profile directly with native AdsPower settings (Strict Immutability)
            new_worker = await self._connect_profile(reserve_prof, worker_index=failing_worker.worker_index)
            if not new_worker:
                LOGGER.warning(
                    f"[Worker #{failing_worker.worker_index}] Failed to launch/connect reserve profile "
                    f"'{reserve_prof.name}' ({reserve_prof.user_id}). Marking failed and trying next reserve candidate..."
                )
                reserve_prof.is_open = False
                self._owned_open_user_ids.discard(reserve_prof.user_id)
                self.profile_manager.mark_profile_failed(reserve_prof)
                try:
                    await self.client.stop_browser(reserve_prof.user_id)
                except Exception:
                    pass
                await asyncio.sleep(0.5)
                continue

            # Pre-flight health check on new reserve worker
            is_healthy, status_msg = await self.validate_worker_connection(new_worker, timeout_s=3.0)
            if not is_healthy:
                LOGGER.warning(
                    f"[Worker #{failing_worker.worker_index}] Reserve profile '{reserve_prof.name}' "
                    f"failed health check ({status_msg}). Closing and trying next reserve candidate..."
                )
                try:
                    await asyncio.wait_for(new_worker.browser.close(), timeout=2.5)
                except Exception:
                    pass
                try:
                    await self.client.stop_browser(reserve_prof.user_id)
                except Exception:
                    pass
                reserve_prof.is_open = False
                self._owned_open_user_ids.discard(reserve_prof.user_id)
                self.profile_manager.mark_profile_failed(reserve_prof)
                await asyncio.sleep(0.5)
                continue

            # Successful connection and verified healthy
            if reserve_prof.proxy_key and self.proxy_manager and hasattr(self.proxy_manager, "in_use_proxies"):
                self.proxy_manager.in_use_proxies.add(reserve_prof.proxy_key)

            if failing_worker in self.workers:
                idx = self.workers.index(failing_worker)
                self.workers[idx] = new_worker
            else:
                self.workers.append(new_worker)

            LOGGER.info(
                f"[Worker #{failing_worker.worker_index}] Hot-swap complete! Replaced with profile "
                f"'{reserve_prof.name}' ({reserve_prof.user_id})"
            )
            return new_worker

        # If all reserve candidates failed or pool exhausted
        LOGGER.error(
            f"[Worker #{failing_worker.worker_index}] Hot-swap failed: all reserve candidates failed or pool exhausted."
        )
        if failing_worker in self.workers:
            self.workers.remove(failing_worker)
        return None

    async def stop_and_remove_worker(self, worker: BrowserWorker, reason: str = "") -> None:
        """
        Safely close browser, stop AdsPower instance, mark profile failed,
        and remove worker from active pool.
        """
        async with self._lock:
            LOGGER.warning(
                f"Stopping and removing worker #{worker.worker_index} ({worker.profile.name}, {worker.profile.user_id}). Reason: {reason}"
            )
            try:
                await asyncio.wait_for(worker.browser.close(), timeout=2.5)
            except Exception:
                pass
            try:
                await self.client.stop_browser(worker.profile.user_id)
            except Exception:
                pass
            worker.profile.is_open = False
            self._owned_open_user_ids.discard(worker.profile.user_id)
            self.profile_manager.mark_profile_failed(worker.profile)
            if self.profile_manager:
                self.profile_manager.record_blocked_profile(
                    worker.profile, reason=reason or "Worker stopped / readiness failed"
                )
            if self.proxy_manager and worker.profile.proxy_key and hasattr(self.proxy_manager, "release_proxy"):
                self.proxy_manager.release_proxy(worker.profile.proxy_key)
            if worker in self.workers:
                self.workers.remove(worker)

    async def close_all(self) -> None:
        """
        Gracefully close all browser connections and stop ONLY the AdsPower instances
        opened by this session (Strict Multi-User Concurrency ownership), including any
        orphaned windows tracked in _owned_open_user_ids.
        """
        LOGGER.info(f"Closing {len(self.workers)} CDP Browser workers owned by this session...")
        stopped_uids: Set[str] = set()
        for worker in self.workers:
            try:
                await worker.browser.close()
            except Exception:
                pass
            try:
                await self.client.stop_browser(worker.profile.user_id)
            except Exception:
                pass
            stopped_uids.add(worker.profile.user_id)
            worker.profile.is_open = False
            self._owned_open_user_ids.discard(worker.profile.user_id)
            self.profile_manager.release_profile(worker.profile)

        # Clean up any leftover orphaned browser windows opened by this session
        for orphan_uid in list(self._owned_open_user_ids):
            if orphan_uid not in stopped_uids:
                LOGGER.warning(f"Closing orphaned session browser window: {orphan_uid}")
                try:
                    await self.client.stop_browser(orphan_uid)
                except Exception:
                    pass
            self._owned_open_user_ids.discard(orphan_uid)

        self.workers.clear()
        self.profile_manager.reset_session_statuses()
        if self.proxy_manager and hasattr(self.proxy_manager, "in_use_proxies"):
            self.proxy_manager.in_use_proxies.clear()

        if self.playwright:
            try:
                await self.playwright.stop()
            except Exception:
                pass
            self.playwright = None
        LOGGER.info("All session browser workers closed successfully.")
