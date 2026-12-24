"""Main check engine coordinating AdsPower workers, Etix page checks, and cart allocations."""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import random
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
import pandas as pd

from src.adspower.client import AdsPowerClient
from src.adspower.profile_manager import AdsPowerProfileManager
from src.browser.cdp_pool import BrowserWorker, CDPBrowserPool
from src.browser.human_actions import (
    accept_cookies_if_present,
    close_blocking_popups,
    deep_storage_wipe,
    handle_empty_shopping_cart_conflict,
    human_sleep,
    is_recaptcha_challenge_visible,
    solve_datadome_slider,
    solve_recaptcha_challenge,
)
from src.config.settings import AppConfig, CONFIG
from src.domain.enums import ProfileRole, ShowStatus
from src.domain.models import CheckResult, Show
from src.etix.cart_handler import EtixCartHandler
from src.etix.detector import EtixDetector
from src.storage.checkpoint import RunContext
from src.storage.mars_proxies import MarsProxiesClient
from src.storage.proxy_manager import ProxyManager
from src.storage.proxy_sync import ProxySyncService
from src.storage.reporter import Reporter
from src.utils.logger import LOGGER

CallbackType = Optional[Callable[[CheckResult, int, int], Any]]


def make_show_id(name: str, url: str) -> str:
    """Generate deterministic show ID."""
    raw = f"{name.strip().lower()}|{url.strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def extract_performance_id(url: str) -> Optional[str]:
    """Extract numeric performance/event id from Etix or partner URL."""
    import re
    m = re.search(r"(?:/p/|performance_id=|/e/|event_id=)(\d+)", url)
    if m:
        return m.group(1)
    return None


class EtixCheckEngine:
    """Orchestrates multi-worker ticket availability checks via AdsPower CDP sessions."""

    def __init__(
        self,
        config: AppConfig = CONFIG,
        client: Optional[AdsPowerClient] = None,
        profile_manager: Optional[AdsPowerProfileManager] = None,
        reporter: Optional[Reporter] = None,
        proxy_manager: Optional[ProxyManager] = None,
        mars_client: Optional[MarsProxiesClient] = None,
    ) -> None:
        self.config = config
        self.client = client or AdsPowerClient(base_url=config.adspower_api_url)
        self.profile_manager = profile_manager or AdsPowerProfileManager(
            client=self.client,
            good_proxies_file=config.good_proxies_file,
            bad_proxies_file=config.bad_proxies_file,
        )
        self.proxy_manager = proxy_manager or ProxyManager(
            good_proxies_file=config.good_proxies_file,
            bad_proxies_file=config.bad_proxies_file,
        )
        self.mars_client = mars_client or MarsProxiesClient.from_config(config)
        self.detector = EtixDetector(config)
        self.cart_handler = EtixCartHandler(config, self.detector)
        self.reporter = reporter or Reporter()
        self.cdp_pool: Optional[CDPBrowserPool] = None

    def load_shows(self, csv_path: Path) -> List[Show]:
        """Load and validate shows from CSV file."""
        if not csv_path.exists():
            LOGGER.error(f"Shows file not found: {csv_path}")
            return []

        try:
            df = pd.read_csv(csv_path).fillna("")
            df = df.rename(columns={c: c.strip().lower() for c in df.columns})
        except Exception as exc:
            LOGGER.error(f"Failed to parse shows CSV {csv_path}: {exc}")
            return []

        if "url" not in df.columns:
            LOGGER.error("Shows CSV must contain a 'url' column!")
            return []

        shows: List[Show] = []
        for _, row in df.iterrows():
            url = str(row.get("url", "")).strip()
            if not url or not url.startswith("http"):
                continue

            name = str(row.get("name", "")).strip() or url
            target_total = 1
            if "target_total" in row and str(row["target_total"]).strip().isdigit():
                target_total = max(1, int(str(row["target_total"]).strip()))

            max_per_order = 1
            if "max_per_order" in row and str(row["max_per_order"]).strip().isdigit():
                max_per_order = max(1, int(str(row["max_per_order"]).strip()))

            ticket_index = None
            if "ticket_index" in row and str(row["ticket_index"]).strip().isdigit():
                ticket_index = int(str(row["ticket_index"]).strip())

            show_id = make_show_id(name, url)
            shows.append(
                Show(
                    show_id=show_id,
                    name=name,
                    url=url,
                    target_total=target_total,
                    max_per_order=max_per_order,
                    ticket_index=ticket_index,
                    raw_row=dict(row),
                )
            )

        LOGGER.info(f"Loaded {len(shows)} valid shows from {csv_path}")
        return shows

    async def run(
        self,
        shows_csv: Path = Path("data/shows.csv"),
        shows: Optional[List[Show]] = None,
        resume: bool = True,
        on_show_done: CallbackType = None,
        group_name: Optional[str] = None,
    ) -> List[CheckResult]:
        """Execute full checking pipeline across all loaded shows (or specific selected shows)."""
        if shows is None:
            shows = self.load_shows(shows_csv)
        if not shows:
            return []

        target_group = group_name or self.config.adspower_group_name

        # Sync good proxies from remote source (e.g. GitHub Raw / Gist) if configured
        sync_url = os.getenv("GOOD_PROXIES_SYNC_URL", None)
        proxy_sync = ProxySyncService(local_file=self.config.good_proxies_file, sync_url=sync_url)
        await proxy_sync.sync()

        # Check AdsPower connection
        if not await self.client.check_status():
            raise RuntimeError(
                f"AdsPower Local API is not reachable at {self.client.base_url}. "
                f"Please ensure AdsPower is running and Local API is enabled."
            )

        # Load and organize dynamic profile pool with concurrency detection
        profiles = await self.profile_manager.load_and_organize_profiles(
            group_name=target_group,
        )
        if not profiles:
            raise RuntimeError(
                f"В группе AdsPower '{target_group}' не найдено ни одного профиля!"
            )

        free_profiles = self.profile_manager.get_available_free_profiles()
        busy_profiles = self.profile_manager.get_busy_external_profiles()

        # Calculate maximum workers needed across all shows in this run
        max_needed_workers = 1
        for s in shows:
            limit = s.max_per_order if s.max_per_order and s.max_per_order > 0 else 1
            needed_for_show = math.ceil(s.target_total / limit)
            if needed_for_show > max_needed_workers:
                max_needed_workers = needed_for_show

        profiles_count_to_start = max_needed_workers
        LOGGER.info(
            f"Calculated maximum needed profiles for run: {profiles_count_to_start} "
            f"(Target pool needed: {max_needed_workers}, Available free: {len(free_profiles)}, Busy externally: {len(busy_profiles)})"
        )

        # Multi-user concurrency barrier: if insufficient free profiles, BLOCK run with clear explanation
        if len(free_profiles) < profiles_count_to_start:
            busy_ids = [p.user_id for p in busy_profiles]
            busy_details = (
                f" Занято другими процессами/пользователями: {len(busy_profiles)} шт. "
                f"(ID: {', '.join(busy_ids[:6])}{'...' if len(busy_ids) > 6 else ''})."
                if busy_profiles else ""
            )
            raise RuntimeError(
                f"Недостаточно свободных профилей в группе '{target_group}'.\n"
                f"Требуется для проверки: {profiles_count_to_start} профилей.\n"
                f"Свободно в группе: {len(free_profiles)} профилей.{busy_details}\n"
                f"Пожалуйста, закройте открытые профили в AdsPower или добавьте новые свободные профили в группу."
            )

        # Reset session blocked profiles for this run cycle before pool initialization
        self.profile_manager.clear_session_blocked_profiles()

        # Initialize CDP Browser Pool with only needed profiles
        self.cdp_pool = CDPBrowserPool(
            config=self.config,
            client=self.client,
            profile_manager=self.profile_manager,
            detector=self.detector,
            proxy_manager=self.proxy_manager,
            mars_client=self.mars_client,
        )
        workers = await self.cdp_pool.initialize(count_needed=profiles_count_to_start)
        if not workers:
            raise RuntimeError(
                f"Фатальная ошибка: 0 рабочих профилей. Все проверенные профили в группе "
                f"'{target_group}' имеют нерабочие прокси (Proxy failure). "
                f"Проверьте статус прокси в AdsPower."
            )
        if len(workers) < profiles_count_to_start:
            LOGGER.warning(
                f"Пул инициализирован частично: {len(workers)}/{profiles_count_to_start} рабочих воркеров. "
                f"Продолжаем проверку доступным составом воркеров."
            )

        # Setup RunContext / Checkpoint
        checkpoint_path = RunContext.find_last_active_checkpoint(self.config.runs_dir)
        if resume and checkpoint_path:
            ctx = RunContext.load_from_checkpoint(checkpoint_path, shows) or RunContext(shows)
        else:
            ctx = RunContext(shows)

        results: List[CheckResult] = []
        # Restore already done results if resumed
        for show in shows:
            if show.show_id in ctx.done_results:
                saved = ctx.done_results[show.show_id]
                res = CheckResult(
                    show_id=show.show_id,
                    name=saved.get("name", show.name),
                    url=show.url,
                    status=ShowStatus(saved.get("status", ShowStatus.OK.value)),
                    target=int(saved.get("target", show.target_total)),
                    reserved=int(saved.get("reserved", 0)),
                    available_approx=str(saved.get("available_approx", "")),
                    details=str(saved.get("details", "")),
                    notes=str(saved.get("notes", "")),
                )
                results.append(res)
                if on_show_done:
                    on_show_done(res, len(results), len(shows))

        try:
            # Process remaining shows
            pending_shows = [s for s in shows if s.show_id in ctx.pending_ids]
            LOGGER.info(f"Starting check for {len(pending_shows)} pending shows...")

            for show in pending_shows:
                # Lazily replenish worker pool only if this show needs more active workers
                limit = show.max_per_order if show.max_per_order and show.max_per_order > 0 else 1
                needed_for_show = max(1, math.ceil(show.target_total / limit))
                if self.cdp_pool and len(self.cdp_pool.workers) < needed_for_show:
                    if hasattr(self.cdp_pool, "ensure_pool_size"):
                        await self.cdp_pool.ensure_pool_size(needed_for_show)
                if self.cdp_pool and not self.cdp_pool.workers:
                    LOGGER.error(f"No healthy workers left to check '{show.name}'. Stopping remaining shows.")
                    break
                ctx.mark_inflight(show.show_id)
                res = await self._check_single_show(show, self.cdp_pool.workers)
                results.append(res)
                ctx.commit_done(res)

                if on_show_done:
                    on_show_done(res, len(results), len(shows))

            # Complete and write report
            ctx.complete_run()
            self.reporter.save_report(results)
            return results

        finally:
            if self.cdp_pool:
                await self.cdp_pool.close_all()

    async def _check_single_show(
        self,
        show: Show,
        workers: List[BrowserWorker],
    ) -> CheckResult:
        """Check a single event URL across the pool of browser workers."""
        LOGGER.info(f"--> Checking event '{show.name}' (Target: {show.target_total} tickets, Ticket index: {show.ticket_index})")

        # Step 1: Open show URL in primary worker (randomly chosen for uniform proxy distribution)
        primary_worker = random.choice(workers)
        try:
            curr_prim_url = (primary_worker.page.url or "").lower()
            if any(k in curr_prim_url for k in ["viewshoppingcart", "shoppingcart", "/cart"]):
                try:
                    await primary_worker.context.clear_cookies()
                except Exception:
                    pass
            await primary_worker.page.goto(
                show.url,
                wait_until="domcontentloaded",
                timeout=self.config.nav_timeout,
            )
            # FAST-PATH: If DataDome hard block immediately appeared on primary worker, bypass cookie/selector waits
            if await self.detector.is_blocked_page(primary_worker.page):
                LOGGER.warning(
                    f"Primary worker '{primary_worker.profile.name}' hit DataDome hard block immediately on {show.url}."
                )
            else:
                await human_sleep((300, 600))
                await accept_cookies_if_present(primary_worker.page)
                await close_blocking_popups(primary_worker.page)
                await handle_empty_shopping_cart_conflict(primary_worker.page, target_url=show.url)

                # Switch to Price Level IMMEDIATELY if Seating Chart tabs are present
                await self.detector.switch_to_price_level_if_seating_chart(primary_worker.page)

                try:
                    await primary_worker.page.wait_for_selector(
                        ".smoketest-ticket-quantity, [role='combobox'], .MuiSelect-select, select, button:has-text('Add Tickets'), input[value*='Add Tickets'], div[role='alert']",
                        timeout=3500,
                    )
                except Exception:
                    pass
        except Exception as exc:
            LOGGER.warning(f"Navigation failed for primary worker on {show.url}: {exc}")
            if self.detector.is_bad_proxy_error(exc) and self.cdp_pool:
                LOGGER.info("Attempting Hot-Swap for primary worker due to dead/timed out proxy...")
                new_primary = await self.cdp_pool.replace_worker_with_reserve(
                    primary_worker, reason=f"Primary nav error: {exc}"
                )
                if new_primary:
                    primary_worker = new_primary
                    try:
                        await primary_worker.page.goto(show.url, wait_until="domcontentloaded", timeout=self.config.nav_timeout)
                        await human_sleep((500, 1000))
                        await accept_cookies_if_present(primary_worker.page)
                        await close_blocking_popups(primary_worker.page)
                        await handle_empty_shopping_cart_conflict(primary_worker.page, target_url=show.url)
                    except Exception as retry_exc:
                        LOGGER.error(f"Navigation failed again after primary hot-swap: {retry_exc}")
                        return CheckResult(
                            show_id=show.show_id,
                            name=show.name,
                            url=show.url,
                            status=ShowStatus.FAILED,
                            target=show.target_total,
                            reserved=0,
                            details=f"Ошибка навигации (прокси не отвечает): {retry_exc}",
                        )
            else:
                return CheckResult(
                    show_id=show.show_id,
                    name=show.name,
                    url=show.url,
                    status=ShowStatus.FAILED,
                    target=show.target_total,
                    reserved=0,
                    details=f"Ошибка навигации: {exc}",
                )

        # Step 2: Check SOLD OUT / OFF SALE
        if not await self.detector.is_blocked_page(primary_worker.page) and await self.detector.is_soldout_page(primary_worker.page):
            screen = await self.reporter.save_screenshot(primary_worker.page, show.name, prefix="soldout")
            body_txt = ""
            try:
                body_txt = (await primary_worker.page.inner_text("body", timeout=1000)).lower()
            except Exception:
                pass
            is_off_sale = "off sale online" in body_txt
            details_str = (
                "Билеты сняты с онлайн-продажи (Off Sale Online)"
                if is_off_sale
                else "Билеты распроданы (SOLD OUT)"
            )
            LOGGER.info(f"Event '{show.name}' is {details_str}.")
            return CheckResult(
                show_id=show.show_id,
                name=show.name,
                url=show.url,
                status=ShowStatus.SOLD_OUT,
                target=show.target_total,
                reserved=0,
                details=details_str,
                screenshot_path=screen,
            )

        # Step 3: Check Sales Ended
        if not await self.detector.is_blocked_page(primary_worker.page) and await self.detector.is_event_ended_page(primary_worker.page):
            screen = await self.reporter.save_screenshot(primary_worker.page, show.name, prefix="ended")
            LOGGER.info(f"Sales for event '{show.name}' have ENDED.")
            return CheckResult(
                show_id=show.show_id,
                name=show.name,
                url=show.url,
                status=ShowStatus.ENDED,
                target=show.target_total,
                reserved=0,
                details="Продажи завершены (Sales Ended)",
                screenshot_path=screen,
            )

        # Step 4: Check DataDome Block / Slider and execute 3-step recovery
        accessible_primary = await self._ensure_worker_accessible(primary_worker, show)
        if not accessible_primary:
            is_blocked = (
                await self.detector.is_blocked_page(primary_worker.page)
                or await self.detector.is_slider_captcha(primary_worker.page)
            )
            await self.reporter.save_dom_dump(
                primary_worker.page, show.name, prefix="blocked" if is_blocked else "failed",
                reason="DataDome Blocked" if is_blocked else "Unresponsive/Inaccessible page"
            )
            screen = await self.reporter.save_screenshot(
                primary_worker.page, show.name, prefix="blocked" if is_blocked else "failed"
            )
            return CheckResult(
                show_id=show.show_id,
                name=show.name,
                url=show.url,
                status=ShowStatus.BLOCKED if is_blocked else ShowStatus.FAILED,
                target=show.target_total,
                reserved=0,
                details="Заблокировано защитой DataDome (все 3 шага восстановления исчерпаны)"
                if is_blocked
                else "Не удалось подтвердить доступность страницы события или контролов билетов",
                screenshot_path=screen,
            )
        primary_worker = accessible_primary

        # Step 5: Check ticket control availability and determine per-order limit
        all_controls = await self.cart_handler.get_all_quantity_controls(primary_worker.page)
        if not all_controls:
            if await self.detector.is_soldout_page(primary_worker.page):
                screen = await self.reporter.save_screenshot(primary_worker.page, show.name, prefix="soldout")
                return CheckResult(
                    show_id=show.show_id,
                    name=show.name,
                    url=show.url,
                    status=ShowStatus.SOLD_OUT,
                    target=show.target_total,
                    reserved=0,
                    details="Билеты распроданы (селекторы отсутствуют)",
                    screenshot_path=screen,
                )
            if await self.detector.is_event_ended_page(primary_worker.page):
                screen = await self.reporter.save_screenshot(primary_worker.page, show.name, prefix="ended")
                return CheckResult(
                    show_id=show.show_id,
                    name=show.name,
                    url=show.url,
                    status=ShowStatus.ENDED,
                    target=show.target_total,
                    reserved=0,
                    details="Продажи завершены (Sales Ended)",
                    screenshot_path=screen,
                )
            await self.reporter.save_dom_dump(
                primary_worker.page, show.name, prefix="no_controls",
                reason="Ticket quantity controls not rendered"
            )
            screen = await self.reporter.save_screenshot(primary_worker.page, show.name, prefix="no_controls")
            return CheckResult(
                show_id=show.show_id,
                name=show.name,
                url=show.url,
                status=ShowStatus.FAILED,
                target=show.target_total,
                reserved=0,
                details="Контролы выбора билетов не найдены на странице",
                screenshot_path=screen,
            )

        if show.ticket_index is not None and show.ticket_index > len(all_controls):
            LOGGER.warning(
                f"ticket_index {show.ticket_index} exceeds available categories ({len(all_controls)}). "
                f"Will default to available controls."
            )

        if show.max_per_order and show.max_per_order > 0:
            effective_max_per_order = show.max_per_order
        else:
            detected_limit = await self.cart_handler.detect_per_order_limit(
                primary_worker.page, show.ticket_index
            )
            effective_max_per_order = detected_limit if (detected_limit and detected_limit > 0) else 4

        if effective_max_per_order <= 0:
            effective_max_per_order = 1

        # Calculate required workers
        required_workers_count = min(math.ceil(show.target_total / effective_max_per_order), len(workers))
        other_workers = [w for w in workers if w != primary_worker]
        needed_others = max(0, required_workers_count - 1)
        selected_others = random.sample(other_workers, min(needed_others, len(other_workers)))
        selected_workers = [primary_worker] + selected_others

        LOGGER.info(
            f"Using {len(selected_workers)} workers for '{show.name}' "
            f"(Target: {show.target_total}, Max/Order: {effective_max_per_order}, Needed workers: {required_workers_count})"
        )

        # Step 6: Strict Readiness Barrier across all selected workers
        LOGGER.info(
            f"Entering Readiness Barrier for {len(selected_workers)} workers on '{show.name}'..."
        )
        ready_tasks = []
        accumulated_nav_delay = 0.0
        for idx, w in enumerate(selected_workers):
            # Primary worker was pre-loaded in Step 1, so no initial delay needed
            delay = 0.0 if w == primary_worker else accumulated_nav_delay
            if w != primary_worker:
                # Add wave jitter every 4 workers to prevent concurrent burst on same show URL
                wave_jitter = random.uniform(1.5, 3.0) if (idx > 0 and idx % 4 == 0) else 0.0
                accumulated_nav_delay += (
                    random.uniform(
                        self.config.batch_nav_delay_ms[0], self.config.batch_nav_delay_ms[1]
                    ) / 1000.0 + wave_jitter
                )
            ready_tasks.append(
                self._ensure_worker_ready_for_show(w, show, initial_delay_s=delay)
            )

        ready_results = await asyncio.gather(*ready_tasks, return_exceptions=True)

        if self.cdp_pool and getattr(self.cdp_pool, 'is_circuit_breaker_tripped', lambda: False)() is True:
            LOGGER.critical(
                "Circuit Breaker Tripped! Stopping run due to 8 consecutive DataDome 'bv' blocks."
            )
            raise RuntimeError(
                "Circuit Breaker Tripped: Зафиксировано 8 подряд жестких блокировок DataDome (verdict='bv'). "
                "Проверка остановлена для защиты пула прокси и профилей AdsPower."
            )

        verified_workers: List[BrowserWorker] = []
        excluded_details: List[str] = []
        for idx, res in enumerate(ready_results):
            original_worker = selected_workers[idx]
            if isinstance(res, BrowserWorker) and res is not None:
                verified_workers.append(res)
            elif isinstance(res, Exception):
                LOGGER.error(f"[Worker #{original_worker.worker_index}] Readiness check raised exception: {res}")
                excluded_details.append(f"[Worker #{original_worker.worker_index}] Ошибка готовности: {res}")
            else:
                LOGGER.warning(f"[Worker #{original_worker.worker_index}] Excluded: did not reach ready state on {show.url}")
                excluded_details.append(f"[Worker #{original_worker.worker_index}] Страница не открыта")

        LOGGER.info(
            f"Readiness Barrier complete: {len(verified_workers)}/{len(selected_workers)} workers confirmed READY on {show.url}"
        )

        selected_workers = verified_workers
        if not selected_workers:
            return CheckResult(
                show_id=show.show_id,
                name=show.name,
                url=show.url,
                status=ShowStatus.BLOCKED,
                target=show.target_total,
                reserved=0,
                details="Все задействованные профили не смогли открыть страницу события или заблокированы.",
            )

        # Step 7: Staggered addition to cart across verified workers
        cart_tasks = []
        remaining_to_reserve = show.target_total
        accumulated_add_delay = 0.0
        active_cart_workers: List[BrowserWorker] = []

        for w in selected_workers:
            qty_for_worker = min(remaining_to_reserve, effective_max_per_order)
            if qty_for_worker <= 0:
                break
            active_cart_workers.append(w)
            cart_tasks.append(
                self._staggered_add_to_cart(
                    worker=w,
                    qty=qty_for_worker,
                    ticket_index=show.ticket_index,
                    delay_s=accumulated_add_delay,
                )
            )
            remaining_to_reserve -= qty_for_worker
            accumulated_add_delay += random.uniform(
                self.config.add_sequential_delay_ms[0], self.config.add_sequential_delay_ms[1]
            ) / 1000.0

        cart_results = await asyncio.gather(*cart_tasks, return_exceptions=True)

        total_reserved = 0
        success_workers: List[BrowserWorker] = []
        details_list = list(excluded_details)

        for idx, res in enumerate(cart_results):
            worker = active_cart_workers[idx]
            w_tag = f"Worker #{worker.worker_index}"
            if isinstance(res, tuple):
                ok, qty, msg = res
                if ok and qty > 0:
                    total_reserved += qty
                    success_workers.append(worker)
                    self.profile_manager.record_good_proxy(worker.profile.proxy_key)
                else:
                    details_list.append(f"[{w_tag}] {msg}")
                    is_captcha_blocked = (
                        "капч" in msg.lower()
                        or "recaptcha" in msg.lower()
                        or "blocked" in msg.lower()
                        or "sys-bs-004" in msg.lower()
                    )
                    if not is_captcha_blocked:
                        try:
                            if (
                                await is_recaptcha_challenge_visible(worker.page)
                                or await self.detector.is_slider_captcha(worker.page)
                                or await self.detector.is_blocked_page(worker.page)
                                or await self.detector.is_captcha_required_error(worker.page)
                            ):
                                is_captcha_blocked = True
                                msg += " (капча/блокировка обнаружена на странице)"
                        except Exception:
                            pass

                    if is_captcha_blocked:
                        LOGGER.warning(
                            f"[{w_tag}] Add to Cart blocked/unsolved: {msg}. "
                            f"Closing failing browser without opening idle replacement..."
                        )
                        if self.cdp_pool:
                            try:
                                await self.cdp_pool.stop_and_remove_worker(
                                    worker, reason=f"Add to Cart blocked: {msg}"
                                )
                            except Exception as close_err:
                                LOGGER.error(f"[{w_tag}] Error closing worker on cart failure: {close_err}")
                        else:
                            self.profile_manager.record_blocked_profile(worker.profile, f"Add to Cart blocked: {msg}")
            elif isinstance(res, Exception):
                details_list.append(f"[{w_tag}] Ошибка: {res}")
            else:
                details_list.append(f"[{w_tag}] Неизвестный результат: {res}")

        # Step 8: Calculate overall status with accurate cart and ticket count
        active_workers_count = len(active_cart_workers)
        success_workers_count = len(success_workers)

        if total_reserved >= show.target_total and not details_list and (success_workers_count == active_workers_count or active_workers_count == 0):
            status = ShowStatus.OK
            details_str = f"Успешно зарезервировано {total_reserved}/{show.target_total} ({success_workers_count}/{active_workers_count} корзин)"
        elif total_reserved > 0:
            status = ShowStatus.PARTIAL
            details_str = f"Частично набрано: {total_reserved}/{show.target_total} ({success_workers_count}/{active_workers_count} корзин)."
            if details_list:
                details_str += " " + "; ".join(details_list)
        else:
            status = ShowStatus.INSUFFICIENT
            details_str = f"0/{show.target_total} билетов набрано."
            if details_list:
                details_str += " " + "; ".join(details_list)

        LOGGER.info(
            f"Event '{show.name}' result: [{status.value}] Reserved: {total_reserved}/{show.target_total} "
            f"({success_workers_count}/{active_workers_count} carts)"
        )

        # Step 9: Staggered release of carts after hold delay
        workers_to_clear = list(success_workers)
        # Defense-in-depth safety net: If total_reserved is 0 due to an unexpected edge case,
        # inspect active workers to ensure no reserved tickets are abandoned in shopping carts!
        if not workers_to_clear:
            for w in active_cart_workers:
                try:
                    if await self.detector.is_cart_page(w.page):
                        LOGGER.warning(
                            f"[Worker #{w.worker_index}] Detected on cart page despite total_reserved=0. "
                            f"Adding to cart release list to prevent abandoned reservations."
                        )
                        workers_to_clear.append(w)
                except Exception:
                    pass

        if workers_to_clear:
            hold_time = self.config.delay_before_clear_carts_s if total_reserved > 0 else 1.0
            LOGGER.info(
                f"Holding reservations for {hold_time}s before clearing carts "
                f"({len(workers_to_clear)} workers)..."
            )
            await asyncio.sleep(hold_time)

            clear_tasks = []
            accumulated_clear_delay = 0.0
            for w in workers_to_clear:
                clear_tasks.append(
                    self._staggered_clear_cart(w, delay_s=accumulated_clear_delay)
                )
                accumulated_clear_delay += random.uniform(
                    self.config.clear_cart_stagger_ms[0], self.config.clear_cart_stagger_ms[1]
                ) / 1000.0

            await asyncio.gather(*clear_tasks, return_exceptions=True)
            LOGGER.info("All carts released successfully.")

        return CheckResult(
            show_id=show.show_id,
            name=show.name,
            url=show.url,
            status=status,
            target=show.target_total,
            reserved=total_reserved,
            available_approx=str(total_reserved) if total_reserved > 0 else "0",
            details=details_str,
        )

    async def _staggered_add_to_cart(
        self,
        worker: BrowserWorker,
        qty: int,
        ticket_index: Optional[int],
        delay_s: float,
    ) -> Tuple[bool, int, str]:
        """Wrapper to introduce incremental randomized offset before adding tickets."""
        if delay_s > 0:
            LOGGER.debug(f"[Worker #{worker.worker_index}] Waiting {delay_s:.2f}s stagger before Add Tickets...")
            await asyncio.sleep(delay_s)

        return await self.cart_handler.select_quantity_and_add(
            worker.page,
            requested_qty=qty,
            ticket_index=ticket_index,
        )

    async def _staggered_clear_cart(
        self,
        worker: BrowserWorker,
        delay_s: float,
    ) -> None:
        """Wrapper to introduce incremental randomized offset before clearing cart."""
        if delay_s > 0:
            LOGGER.debug(f"[Worker #{worker.worker_index}] Waiting {delay_s:.2f}s stagger before Clear Cart...")
            await asyncio.sleep(delay_s)

        await self.cart_handler.clear_cart(worker.page)

    async def _pre_warm_worker_session(self, worker: BrowserWorker, base_url: str = "https://www.etix.com") -> bool:
        """
        Pre-warm a cold browser worker by visiting the base venue domain (etix.com)
        to harvest a trusted DataDome clearance cookie before hitting specific ticket pages.
        """
        page = worker.page
        try:
            cookies = await worker.context.cookies([base_url])
            has_dd = any(c.get("name") == "datadome" for c in cookies)
            if has_dd:
                return True

            LOGGER.info(
                f"[Worker #{worker.worker_index}] Pre-warming cold profile '{worker.profile.name}' on {base_url}..."
            )
            try:
                await page.goto(base_url, wait_until="domcontentloaded", timeout=12000)
                await human_sleep((1200, 2000))
                await accept_cookies_if_present(page, timeout_ms=300)
                cookies_after = await worker.context.cookies([base_url])
                dd_cookie = next((c for c in cookies_after if c.get("name") == "datadome"), None)
                if dd_cookie:
                    LOGGER.info(
                        f"[Worker #{worker.worker_index}] Pre-warming complete: harvested trusted datadome cookie "
                        f"(len={len(dd_cookie.get('value', ''))})."
                    )
                else:
                    LOGGER.info(f"[Worker #{worker.worker_index}] Pre-warming navigation complete on {base_url}.")
                return True
            except Exception as warm_err:
                LOGGER.debug(f"[Worker #{worker.worker_index}] Pre-warming notice: {warm_err}")
                return False
        except Exception:
            return False

    async def _ensure_worker_ready_for_show(
        self,
        worker: BrowserWorker,
        show: Show,
        initial_delay_s: float = 0.0,
        max_profile_swaps: Optional[int] = None,
    ) -> Optional[BrowserWorker]:
        """
        Guarantees that a worker directly opens the target show URL (no etix.com pre-warming),
        passes bot challenges, dismisses popups, and confirms the page is ready for carting.
        Logs explicit PASS/FAIL account verdict on the show page.
        If blocked by DataDome, attempts resuscitation (deep_storage_wipe + 1 reload) only in
        the resuscitation branch, never after recreating a fresh profile.
        """
        if max_profile_swaps is None:
            max_profile_swaps = max(1, int(getattr(self.config, "max_proxy_swaps", 2)))
        if initial_delay_s > 0:
            await asyncio.sleep(initial_delay_s)

        current_worker = worker
        target_path = show.url.split("?")[0].rstrip("/")
        perf_id = extract_performance_id(show.url)
        swaps_done = 0

        while swaps_done <= max_profile_swaps:
            try:
                # 1. Check if page is valid / not closed
                try:
                    if current_worker.page.is_closed():
                        current_worker.page = await current_worker.context.new_page()
                        current_worker.page.set_default_navigation_timeout(self.config.nav_timeout)
                        current_worker.page.set_default_timeout(self.config.click_timeout)
                except Exception:
                    pass

                try:
                    await current_worker.page.bring_to_front()
                except Exception:
                    pass

                # 2. Check if current URL needs navigation (flexible performance_id and partner matching)
                curr_url = (current_worker.page.url or "").strip().lower()
                target_path_lower = target_path.lower()

                on_target = False
                if any(k in curr_url for k in ["viewshoppingcart", "shoppingcart", "/cart", "checkout"]):
                    LOGGER.info(
                        f"[Worker #{current_worker.worker_index}] Currently in shopping cart, clearing cookies to start clean for {show.name}."
                    )
                    try:
                        await current_worker.context.clear_cookies()
                    except Exception:
                        pass
                    on_target = False
                elif perf_id:
                    if f"/p/{perf_id}" in curr_url or f"/{perf_id}" in curr_url or perf_id in curr_url:
                        on_target = True
                elif target_path_lower:
                    if target_path_lower in curr_url:
                        on_target = True

                needs_nav = (
                    not curr_url
                    or curr_url == "about:blank"
                    or "chrome-error://" in curr_url
                    or "chrome://" in curr_url
                    or "start.adspower.net" in curr_url
                    or not on_target
                )

                nav_error: Optional[Exception] = None
                if needs_nav:
                    LOGGER.info(
                        f"[Worker #{current_worker.worker_index}] Navigating profile '{current_worker.profile.name}' directly to {show.url}..."
                    )
                    try:
                        await current_worker.page.goto(
                            show.url,
                            wait_until="domcontentloaded",
                            timeout=self.config.nav_timeout,
                        )
                    except Exception as nav_exc:
                        nav_error = nav_exc
                        LOGGER.warning(
                            f"[Worker #{current_worker.worker_index}] Navigation error on {current_worker.profile.name}: {nav_exc}"
                        )

                # 2b. Fail fast if navigation threw an error and browser is still stuck off-target (e.g. start.adspower.net)
                if nav_error is not None:
                    post_nav_url = (current_worker.page.url or "").strip().lower()
                    stuck_off_target = (
                        not post_nav_url
                        or post_nav_url == "about:blank"
                        or "start.adspower.net" in post_nav_url
                        or "chrome-error://" in post_nav_url
                        or self.detector.is_bad_proxy_error(nav_error)
                    )
                    if stuck_off_target:
                        LOGGER.warning(
                            f"[Worker #{current_worker.worker_index}] ❌ Account FAILED on show URL ({show.url}) — "
                            f"profile '{current_worker.profile.name}': navigation error ({nav_error})"
                        )
                        if current_worker.profile.proxy_key:
                            self.profile_manager.record_bad_proxy(
                                current_worker.profile.proxy_key, f"Nav error: {nav_error}"
                            )
                        self.profile_manager.record_blocked_profile(
                            current_worker.profile, f"Navigation failed: {nav_error}"
                        )
                        if swaps_done < max_profile_swaps and self.cdp_pool:
                            new_w = await self.cdp_pool.replace_worker_with_reserve(
                                current_worker, reason=f"Navigation error: {nav_error}"
                            )
                            if new_w:
                                current_worker = new_w
                                swaps_done += 1
                                continue
                        if self.cdp_pool:
                            await self.cdp_pool.stop_and_remove_worker(
                                current_worker, reason=f"Navigation failed and swaps exhausted: {nav_error}"
                            )
                        return None

                # 3. FAST-PATH Pre-check: Bad Proxy (Chrome network error)
                if await self.detector.is_bad_proxy_page(current_worker.page):
                    LOGGER.warning(
                        f"[Worker #{current_worker.worker_index}] Chrome network error / bad proxy on '{current_worker.profile.name}'."
                    )
                    try:
                        await self.reporter.save_dom_dump(
                            current_worker.page, show.name, prefix="bad_proxy",
                            reason="Chrome network error / bad proxy unreachable"
                        )
                        await self.reporter.save_screenshot(current_worker.page, show.name, prefix="bad_proxy")
                    except Exception:
                        pass
                    if current_worker.profile.proxy_key:
                        self.profile_manager.record_bad_proxy(current_worker.profile.proxy_key, "Network unreachable")
                    self.profile_manager.record_blocked_profile(current_worker.profile, "Network / proxy unreachable")

                    if swaps_done < max_profile_swaps and self.cdp_pool:
                        LOGGER.info(
                            f"[Worker #{current_worker.worker_index}] Hot-swapping due to bad proxy (Swap {swaps_done + 1}/{max_profile_swaps})..."
                        )
                        new_w = await self.cdp_pool.replace_worker_with_reserve(
                            current_worker, reason="Bad proxy connection error"
                        )
                        if new_w:
                            current_worker = new_w
                            swaps_done += 1
                            continue

                    if self.cdp_pool:
                        await self.cdp_pool.stop_and_remove_worker(current_worker, reason="Bad proxy and swaps exhausted")
                    return None

                # 4. FAST-PATH Pre-check: Immediate DataDome Hard Block & Bad Verdict
                v_verdict, v_rt = await self.detector.get_datadome_verdict(current_worker.page)
                if v_verdict == "bv" or await self.detector.is_blocked_page(current_worker.page):
                    LOGGER.warning(
                        f"[Worker #{current_worker.worker_index}] ❌ Account FAILED on show URL ({show.url}) — "
                        f"profile '{current_worker.profile.name}' (ID: {current_worker.profile.user_id}) "
                        f"is HARD-BLOCKED by DataDome (verdict='{v_verdict or 'bv'}'). Fast-swapping immediately..."
                    )
                    if self.cdp_pool:
                        self.cdp_pool.record_hard_verdict_bv()
                    await self.reporter.save_dom_dump(
                        current_worker.page, show.name, prefix="hard_block_bv",
                        reason=f"DataDome Hard Block (verdict={v_verdict or 'bv'})"
                    )
                    await self.reporter.save_screenshot(current_worker.page, show.name, prefix="hard_block_bv")
                    if not getattr(self.config, "recreate_profile_on_swap", True):
                        await deep_storage_wipe(current_worker.page)
                    self.profile_manager.record_blocked_profile(
                        current_worker.profile, f"DataDome: Hard Block (verdict={v_verdict or 'bv'})"
                    )
                    if current_worker.profile.proxy_key:
                        self.profile_manager.record_bad_proxy(
                            current_worker.profile.proxy_key, "DataDome Blocked"
                        )
                    if swaps_done < max_profile_swaps and self.cdp_pool:
                        new_w = await self.cdp_pool.replace_worker_with_reserve(
                            current_worker, reason="DataDome Hard Block"
                        )
                        if new_w:
                            current_worker = new_w
                            swaps_done += 1
                            continue
                    if self.cdp_pool:
                        await self.cdp_pool.stop_and_remove_worker(
                            current_worker, reason="DataDome Hard Block"
                        )
                    return None

                # Support multi-round consecutive sliders (e.g. 2 in a row or post-reload challenge)
                max_consecutive_rounds = 3
                round_num = 0
                is_slider = await self.detector.is_slider_captcha(current_worker.page)

                while is_slider and round_num < max_consecutive_rounds:
                    round_num += 1
                    # Check DataDome verdict before solving
                    v_verdict, v_rt = await self.detector.get_datadome_verdict(current_worker.page)
                    if v_verdict == "bv":
                        LOGGER.warning(
                            f"[Worker #{current_worker.worker_index}] DataDome challenge #{round_num} is HARD-BLOCKED (verdict='bv'). "
                            f"Proxy/IP is blacklisted. Solving is futile. Executing deep storage wipe and hot-swapping..."
                        )
                        if self.cdp_pool:
                            self.cdp_pool.record_hard_verdict_bv()
                        await self.reporter.save_dom_dump(
                            current_worker.page, show.name, prefix="hard_block_bv",
                            reason="DataDome Hard Block (verdict=bv)"
                        )
                        await self.reporter.save_screenshot(current_worker.page, show.name, prefix="hard_block_bv")
                        await deep_storage_wipe(current_worker.page)
                        self.profile_manager.record_blocked_profile(
                            current_worker.profile, "DataDome: Hard Block (verdict=bv)"
                        )
                        if current_worker.profile.proxy_key:
                            self.profile_manager.record_bad_proxy(
                                current_worker.profile.proxy_key, "DataDome Blocked (verdict=bv)"
                            )
                        if swaps_done < max_profile_swaps and self.cdp_pool:
                            new_w = await self.cdp_pool.replace_worker_with_reserve(
                                current_worker, reason="DataDome Hard Block (verdict=bv)"
                            )
                            if new_w:
                                current_worker = new_w
                                swaps_done += 1
                                continue
                        if self.cdp_pool:
                            await self.cdp_pool.stop_and_remove_worker(
                                current_worker, reason="DataDome Hard Block (verdict=bv)"
                            )
                        return None

                    LOGGER.info(
                        f"[Worker #{current_worker.worker_index}] DataDome slider challenge #{round_num} detected (verdict={v_verdict or 'standard'}). "
                        f"Solving (consecutive solve {round_num}/{max_consecutive_rounds})..."
                    )
                    solved = await solve_datadome_slider(current_worker.page)
                    if not solved:
                        LOGGER.warning(
                            f"[Worker #{current_worker.worker_index}] Slider challenge #{round_num} was not solved."
                        )
                        break

                    LOGGER.info(
                        f"[Worker #{current_worker.worker_index}] Slider challenge #{round_num} passed! "
                        f"Awaiting session sync & checking for follow-up challenges..."
                    )
                    # Poll for DataDome sync, frame detachment, or ticket controls appearance (up to 4.5s)
                    poll_synced = False
                    sync_deadline = asyncio.get_event_loop().time() + 3.0
                    while asyncio.get_event_loop().time() < sync_deadline:
                        await asyncio.sleep(0.3)
                        # Check if ticket controls or content have appeared!
                        try:
                            has_ctrls = await current_worker.page.locator(
                                ".smoketest-ticket-quantity, [role='combobox'], select, button:has-text('Add Tickets'), .ticket-type, .price-level"
                            ).first.is_visible(timeout=100)
                            if has_ctrls:
                                LOGGER.info(
                                    f"[Worker #{current_worker.worker_index}] Ticket controls detected after solving challenge #{round_num}! Proceeding directly."
                                )
                                poll_synced = True
                                is_slider = False
                                break
                        except Exception:
                            pass

                    if poll_synced:
                        break

                    # Check if page is currently navigating or stuck on raw captcha delivery page
                    curr_u = (current_worker.page.url or "").lower()
                    if ("captcha" in curr_u or "datadome" in curr_u) and (perf_id and perf_id not in curr_u):
                        LOGGER.info(
                            f"[Worker #{current_worker.worker_index}] Returning to event URL {show.url} after solving challenge #{round_num}..."
                        )
                        try:
                            await current_worker.page.goto(
                                show.url,
                                wait_until="domcontentloaded",
                                timeout=self.config.nav_timeout,
                            )
                            await human_sleep((800, 1200))
                        except Exception as re_nav_err:
                            LOGGER.warning(f"[Worker #{current_worker.worker_index}] Post-captcha navigation warning: {re_nav_err}")

                    # Check if another consecutive slider popped up after sync / reload
                    is_slider = await self.detector.is_slider_captcha(current_worker.page)

                is_blocked = not is_slider and await self.detector.is_blocked_page(current_worker.page)

                # 5. Check if blocked (DataDome "Access Temporarily Blocked" or unsolved slider)
                if is_blocked:
                    # HARD BLOCK: DataDome returned "Access Temporarily Blocked".
                    # Reloading or wiping storage on the same IP is completely futile and hangs the worker for 15-30s.
                    # Fast-exit immediately: record blocked profile, mark proxy bad, and trigger hot-swap with zero reload.
                    LOGGER.warning(
                        f"[Worker #{current_worker.worker_index}] Profile '{current_worker.profile.name}' (ID: {current_worker.profile.user_id}) "
                        f"is HARD-BLOCKED by DataDome ('Access Temporarily Blocked'). Fast-swapping immediately without reload..."
                    )
                    try:
                        await self.reporter.save_dom_dump(
                            current_worker.page, show.name, prefix="hard_block",
                            reason="DataDome Hard Block ('Access Temporarily Blocked')"
                        )
                        await self.reporter.save_screenshot(current_worker.page, show.name, prefix="hard_block")
                    except Exception:
                        pass

                    self.profile_manager.record_blocked_profile(
                        current_worker.profile,
                        reason="Access Temporarily Blocked / DataDome"
                    )
                    if current_worker.profile.proxy_key:
                        self.profile_manager.record_bad_proxy(
                            current_worker.profile.proxy_key,
                            reason="DataDome Hard Block"
                        )

                    # Close failing browser and hot-swap if replacements remaining
                    if swaps_done < max_profile_swaps and self.cdp_pool:
                        LOGGER.info(
                            f"[Worker #{current_worker.worker_index}] Closing hard-blocked profile '{current_worker.profile.name}' "
                            f"and opening reserve from group (Replacement {swaps_done + 1}/{max_profile_swaps})..."
                        )
                        new_w = await self.cdp_pool.replace_worker_with_reserve(
                            current_worker,
                            reason="DataDome Hard Block"
                        )
                        if new_w:
                            current_worker = new_w
                            swaps_done += 1
                            continue
                        else:
                            LOGGER.error(
                                f"[Worker #{current_worker.worker_index}] No reserve profiles available in group for hot-swap."
                            )
                            await self.cdp_pool.stop_and_remove_worker(current_worker, reason="No reserve profiles")
                            return None
                    else:
                        LOGGER.error(
                            f"[Worker #{current_worker.worker_index}] Profile replacement limit ({max_profile_swaps}) "
                            f"exhausted for this slot. Closing failing browser."
                        )
                        if self.cdp_pool:
                            await self.cdp_pool.stop_and_remove_worker(current_worker, reason="Max profile replacements reached")
                        return None

                elif is_slider or (round_num > 0 and not poll_synced):
                    if round_num > 0:
                        LOGGER.warning(
                            f"[Worker #{current_worker.worker_index}] Slider was solved ({round_num} rounds), but page needs refresh. "
                            f"Preserving clearance cookies and reloading..."
                        )
                        try:
                            await current_worker.page.reload(
                                wait_until="domcontentloaded",
                                timeout=min(self.config.nav_timeout, 8000),
                            )
                        except Exception as reload_err:
                            LOGGER.warning(f"[Worker #{current_worker.worker_index}] Reload attempt error: {reload_err}")
                    else:
                        LOGGER.warning(
                            f"[Worker #{current_worker.worker_index}] DataDome block/captcha active on '{current_worker.profile.name}'. "
                            f"Executing deep storage wipe and 1 fast reload attempt..."
                        )
                        try:
                            await deep_storage_wipe(current_worker.page)
                            try:
                                await current_worker.context.clear_cookies()
                            except Exception:
                                pass
                            await human_sleep((100, 200))
                            await current_worker.page.goto(
                                show.url,
                                wait_until="domcontentloaded",
                                timeout=min(self.config.nav_timeout, 8000),
                            )
                        except Exception as reload_err:
                            LOGGER.warning(f"[Worker #{current_worker.worker_index}] Reload attempt error: {reload_err}")

                    # After reload, wait for asynchronous DataDome hydration or controls rendering
                    await human_sleep((600, 1000))

                    # Fast-path check: Did ticket controls appear after reload?
                    controls_ready_after_reload = False
                    try:
                        c_loc = current_worker.page.locator(
                            ".smoketest-ticket-quantity, [role='combobox'], select, button:has-text('Add Tickets'), .ticket-type, .price-level"
                        ).first
                        if await c_loc.is_visible(timeout=300):
                            controls_ready_after_reload = True
                    except Exception:
                        pass

                    if controls_ready_after_reload:
                        LOGGER.info(
                            f"[Worker #{current_worker.worker_index}] Ticket controls rendered ready after reload! Block cleared."
                        )
                        still_slider = False
                        still_blocked = False
                    else:
                        # Support consecutive sliders after reload (up to 2 rounds)
                        reload_slider_round = 0
                        while reload_slider_round < 2 and await self.detector.is_slider_captcha(current_worker.page):
                            reload_slider_round += 1
                            LOGGER.info(
                                f"[Worker #{current_worker.worker_index}] Slider challenge appeared after reload (round {reload_slider_round}/2). Solving..."
                            )
                            r_solved = await solve_datadome_slider(current_worker.page)
                            if not r_solved:
                                break
                            await human_sleep((1500, 2000))
                            # Check if controls appeared after post-reload solve
                            try:
                                if await current_worker.page.locator(
                                    ".smoketest-ticket-quantity, [role='combobox'], select, button:has-text('Add Tickets'), .ticket-type"
                                ).first.is_visible(timeout=300):
                                    break
                            except Exception:
                                pass

                        still_slider = await self.detector.is_slider_captcha(current_worker.page)
                        still_blocked = not still_slider and await self.detector.is_blocked_page(current_worker.page)

                    if still_blocked or still_slider:
                        reason = "DataDome block after 1 reload" if still_blocked else "Unsolved DataDome slider after 1 reload"
                        LOGGER.warning(
                            f"[Worker #{current_worker.worker_index}] Profile '{current_worker.profile.name}' (ID: {current_worker.profile.user_id}) "
                            f"STILL BLOCKED after 1 reload."
                        )
                        await self.reporter.save_dom_dump(
                            current_worker.page, show.name, prefix="still_blocked",
                            reason="DataDome Still Blocked after reload"
                        )
                        await self.reporter.save_screenshot(current_worker.page, show.name, prefix="still_blocked")
                        # Record blocked profile & bad proxy
                        self.profile_manager.record_blocked_profile(
                            current_worker.profile,
                            reason="Access Temporarily Blocked / DataDome"
                        )
                        if current_worker.profile.proxy_key:
                            self.profile_manager.record_bad_proxy(
                                current_worker.profile.proxy_key,
                                reason="DataDome Blocked"
                            )

                        # Close failing browser and hot-swap if replacements remaining
                        if swaps_done < max_profile_swaps and self.cdp_pool:
                            LOGGER.info(
                                f"[Worker #{current_worker.worker_index}] Closing blocked profile '{current_worker.profile.name}' "
                                f"and opening reserve from group (Replacement {swaps_done + 1}/{max_profile_swaps})..."
                            )
                            new_w = await self.cdp_pool.replace_worker_with_reserve(
                                current_worker,
                                reason=reason
                            )
                            if new_w:
                                current_worker = new_w
                                swaps_done += 1
                                continue
                            else:
                                LOGGER.error(
                                    f"[Worker #{current_worker.worker_index}] No reserve profiles available in group for hot-swap."
                                )
                                await self.cdp_pool.stop_and_remove_worker(current_worker, reason="No reserve profiles")
                                return None
                        else:
                            LOGGER.error(
                                f"[Worker #{current_worker.worker_index}] Profile replacement limit ({max_profile_swaps}) "
                                f"exhausted for this slot. Closing failing browser."
                            )
                            if self.cdp_pool:
                                await self.cdp_pool.stop_and_remove_worker(current_worker, reason="Max profile replacements reached")
                            return None
                    else:
                        LOGGER.info(
                            f"[Worker #{current_worker.worker_index}] Block on '{current_worker.profile.name}' successfully cleared after 1 reload!"
                        )

                # 6. Hydrate and prepare page controls (only if NOT blocked)
                if needs_nav or is_blocked or is_slider or round_num > 0:
                    await human_sleep((100, 300))
                    await accept_cookies_if_present(current_worker.page)
                    await close_blocking_popups(current_worker.page)
                    await handle_empty_shopping_cart_conflict(current_worker.page, target_url=show.url)
                    await self.detector.switch_to_price_level_if_seating_chart(current_worker.page)

                # 7. Check if page reached Sold Out or Sales Ended
                if (
                    await self.detector.is_soldout_page(current_worker.page)
                    or await self.detector.is_event_ended_page(current_worker.page)
                ):
                    LOGGER.info(
                        f"[Worker #{current_worker.worker_index}] ✅ Account PASSED on show URL ({show.url}) — "
                        f"profile '{current_worker.profile.name}' (Sold Out / Ended)."
                    )
                    if self.cdp_pool:
                        self.cdp_pool.reset_circuit_breaker()
                    return current_worker

                # 8. Verify Ticket Controls & DOM Readiness
                await close_blocking_popups(current_worker.page)
                await handle_empty_shopping_cart_conflict(current_worker.page, target_url=show.url)
                await self.detector.switch_to_price_level_if_seating_chart(current_worker.page)

                # 8a. Check if reCAPTCHA challenge is active on page entry
                if await is_recaptcha_challenge_visible(current_worker.page):
                    LOGGER.warning(
                        f"[Worker #{current_worker.worker_index}] reCAPTCHA challenge active on page entry for '{current_worker.profile.name}'. Solving..."
                    )
                    solved_rc, r_reason = await solve_recaptcha_challenge(current_worker.page, max_attempts=3)
                    if not solved_rc:
                        LOGGER.warning(
                            f"[Worker #{current_worker.worker_index}] reCAPTCHA not resolved on show entry ({r_reason}). Hot-swapping..."
                        )
                        try:
                            await self.reporter.save_dom_dump(
                                current_worker.page, show.name, prefix="recaptcha_entry_fail",
                                reason=f"reCAPTCHA not resolved on show entry: {r_reason}"
                            )
                            await self.reporter.save_screenshot(current_worker.page, show.name, prefix="recaptcha_entry_fail")
                        except Exception:
                            pass
                        self.profile_manager.record_blocked_profile(
                            current_worker.profile, f"reCAPTCHA on entry: {r_reason}"
                        )
                        if current_worker.profile.proxy_key:
                            self.profile_manager.record_bad_proxy(
                                current_worker.profile.proxy_key, f"reCAPTCHA on entry: {r_reason}"
                            )
                        if swaps_done < max_profile_swaps and self.cdp_pool:
                            new_w = await self.cdp_pool.replace_worker_with_reserve(
                                current_worker, reason=f"reCAPTCHA on entry: {r_reason}"
                            )
                            if new_w:
                                current_worker = new_w
                                swaps_done += 1
                                continue
                        if self.cdp_pool:
                            await self.cdp_pool.stop_and_remove_worker(
                                current_worker, reason=f"reCAPTCHA on entry: {r_reason}"
                            )
                        return None

                try:
                    await current_worker.page.wait_for_selector(
                        ".smoketest-ticket-quantity, [role='combobox'], .MuiSelect-select, select, button:has-text('Add Tickets'), input[value*='Add Tickets'], div[role='alert']",
                        timeout=3000,
                    )
                except Exception:
                    pass

                controls = await self.cart_handler.get_all_quantity_controls(current_worker.page)
                add_btn = await self.cart_handler.find_add_button(current_worker.page)

                has_ticket_content = False
                try:
                    has_ticket_content = await current_worker.page.locator(
                        ".ticket-type, .price-level, #ticket-form, form[name='performanceSaleForm'], .ticket-table, .performance-detail, .price-list, .ticket-selection"
                    ).first.is_visible(timeout=500)
                except Exception:
                    pass

                if controls or add_btn or has_ticket_content:
                    LOGGER.info(
                        f"[Worker #{current_worker.worker_index}] ✅ Account PASSED on show URL ({show.url}) — "
                        f"profile '{current_worker.profile.name}' "
                        f"(Controls: {len(controls)}, Add button: {bool(add_btn)}, Content: {bool(has_ticket_content)})"
                    )
                    if self.cdp_pool:
                        self.cdp_pool.reset_circuit_breaker()
                    return current_worker

                is_slider_now = await self.detector.is_slider_captcha(current_worker.page)

                # FAST-PATH: If page is hard-blocked by DataDome, hot-swap immediately without waiting 20s
                if not is_slider_now and await self.detector.is_blocked_page(current_worker.page):
                    inc_info = await self.detector.get_block_incident_info(current_worker.page)
                    inc_msg = f" (Incident ID: {inc_info.get('incident_id')}, Timestamp: {inc_info.get('timestamp')})" if inc_info.get("incident_id") else ""
                    LOGGER.warning(
                        f"[Worker #{current_worker.worker_index}] ❌ Account FAILED on show URL ({show.url}) — "
                        f"Hard DataDome block ('Access Temporarily Blocked'){inc_msg} "
                        f"for '{current_worker.profile.name}'. Fast-swapping..."
                    )
                    await self.reporter.save_dom_dump(
                        current_worker.page, show.name, prefix="blocked",
                        reason=f"DataDome Hard Block{inc_msg}"
                    )
                    await self.reporter.save_screenshot(current_worker.page, show.name, prefix="blocked")
                    if not getattr(self.config, "recreate_profile_on_swap", True):
                        await deep_storage_wipe(current_worker.page)
                    self.profile_manager.record_blocked_profile(
                        current_worker.profile, f"DataDome: Access Temporarily Blocked{inc_msg}"
                    )
                    if current_worker.profile.proxy_key:
                        self.profile_manager.record_bad_proxy(
                            current_worker.profile.proxy_key, "DataDome Blocked"
                        )
                    if swaps_done < max_profile_swaps and self.cdp_pool:
                        new_w = await self.cdp_pool.replace_worker_with_reserve(
                            current_worker, reason="DataDome: Access Temporarily Blocked"
                        )
                        if new_w:
                            current_worker = new_w
                            swaps_done += 1
                            continue
                    if self.cdp_pool:
                        await self.cdp_pool.stop_and_remove_worker(
                            current_worker, reason="DataDome: Access Temporarily Blocked"
                        )
                    return None

                # Check if DataDome slider appeared asynchronously while awaiting controls (support consecutive rounds)
                async_slider_round = 0
                while async_slider_round < 2 and is_slider_now:
                    async_slider_round += 1
                    LOGGER.warning(
                        f"[Worker #{current_worker.worker_index}] DataDome slider challenge appeared asynchronously while awaiting controls (round {async_slider_round}/2). Solving..."
                    )
                    solved_async = await solve_datadome_slider(current_worker.page)
                    if not solved_async:
                        break
                    LOGGER.info(f"[Worker #{current_worker.worker_index}] Asynchronous DataDome slider #{async_slider_round} solved! Waiting for sync...")
                    await human_sleep((1800, 2400))
                    await self.detector.switch_to_price_level_if_seating_chart(current_worker.page)
                    controls = await self.cart_handler.get_all_quantity_controls(current_worker.page)
                    add_btn = await self.cart_handler.find_add_button(current_worker.page)
                    if controls or add_btn:
                        LOGGER.info(f"[Worker #{current_worker.worker_index}] Verified READY after solving slider on {show.url}")
                        if self.cdp_pool:
                            self.cdp_pool.reset_circuit_breaker()
                        return current_worker
                    is_slider_now = await self.detector.is_slider_captcha(current_worker.page)

                # If on venue domain or etix but controls not yet visible, reload once
                curr_url = current_worker.page.url or ""
                if any(d in curr_url for d in ["etix.com", "cascadetickets.com", "catscradle"]):
                    LOGGER.warning(
                        f"[Worker #{current_worker.worker_index}] URL is open but controls not rendered. Reloading once..."
                    )
                    try:
                        await current_worker.page.reload(
                            wait_until="domcontentloaded",
                            timeout=self.config.nav_timeout,
                        )
                        await human_sleep((800, 1400))
                        await accept_cookies_if_present(current_worker.page)
                        await close_blocking_popups(current_worker.page)
                        await handle_empty_shopping_cart_conflict(current_worker.page, target_url=show.url)
                    except Exception:
                        pass

                    # Check if page is blocked after reload
                    if not await self.detector.is_slider_captcha(current_worker.page) and await self.detector.is_blocked_page(current_worker.page):
                        LOGGER.warning(
                            f"[Worker #{current_worker.worker_index}] Page hard-blocked by DataDome after soft reload. Hot-swapping immediately..."
                        )
                        try:
                            await self.reporter.save_dom_dump(
                                current_worker.page, show.name, prefix="blocked_after_reload",
                                reason="DataDome Hard Block after reload"
                            )
                            await self.reporter.save_screenshot(current_worker.page, show.name, prefix="blocked_after_reload")
                        except Exception:
                            pass
                        self.profile_manager.record_blocked_profile(
                            current_worker.profile, "DataDome: Access Temporarily Blocked after reload"
                        )
                        if current_worker.profile.proxy_key:
                            self.profile_manager.record_bad_proxy(
                                current_worker.profile.proxy_key, "DataDome Blocked after reload"
                            )
                        if swaps_done < max_profile_swaps and self.cdp_pool:
                            new_w = await self.cdp_pool.replace_worker_with_reserve(
                                current_worker, reason="DataDome Blocked after reload"
                            )
                            if new_w:
                                current_worker = new_w
                                swaps_done += 1
                                continue
                        if self.cdp_pool:
                            await self.cdp_pool.stop_and_remove_worker(
                                current_worker, reason="DataDome Blocked after reload"
                            )
                        return None

                    # Check slider again after reload (support consecutive rounds)
                    reload_slider_round2 = 0
                    while reload_slider_round2 < 2 and await self.detector.is_slider_captcha(current_worker.page):
                        reload_slider_round2 += 1
                        LOGGER.warning(
                            f"[Worker #{current_worker.worker_index}] DataDome slider challenge active after reload (round {reload_slider_round2}/2). Solving..."
                        )
                        solved_re = await solve_datadome_slider(current_worker.page)
                        if not solved_re:
                            break
                        await human_sleep((1800, 2400))
                        await self.detector.switch_to_price_level_if_seating_chart(current_worker.page)

                    controls = await self.cart_handler.get_all_quantity_controls(current_worker.page)
                    add_btn = await self.cart_handler.find_add_button(current_worker.page)
                    if controls or add_btn or has_ticket_content:
                        LOGGER.info(f"[Worker #{current_worker.worker_index}] Verified READY after soft reload on {show.url}")
                        if self.cdp_pool:
                            self.cdp_pool.reset_circuit_breaker()
                        return current_worker

                # If still not ready and swaps remaining, try hot-swap
                if swaps_done < max_profile_swaps and self.cdp_pool:
                    LOGGER.warning(
                        f"[Worker #{current_worker.worker_index}] Page controls missing on '{current_worker.profile.name}'. "
                        f"Swapping with reserve ({swaps_done + 1}/{max_profile_swaps})..."
                    )
                    try:
                        await self.reporter.save_dom_dump(
                            current_worker.page, show.name, prefix="controls_missing",
                            reason="Page controls missing / unresponsive"
                        )
                        await self.reporter.save_screenshot(current_worker.page, show.name, prefix="controls_missing")
                    except Exception:
                        pass
                    new_w = await self.cdp_pool.replace_worker_with_reserve(
                        current_worker, reason="Controls missing / page unresponsive"
                    )
                    if new_w:
                        current_worker = new_w
                        swaps_done += 1
                        continue

                # Swaps exhausted or no pool
                LOGGER.error(
                    f"[Worker #{current_worker.worker_index}] Failed to confirm readiness on {show.url}. Closing failing browser."
                )
                if self.cdp_pool:
                    try:
                        await self.reporter.save_dom_dump(
                            current_worker.page, show.name, prefix="readiness_failed",
                            reason="Readiness confirmation failed"
                        )
                        await self.reporter.save_screenshot(current_worker.page, show.name, prefix="readiness_failed")
                    except Exception:
                        pass
                    self.profile_manager.record_blocked_profile(
                        current_worker.profile, reason="Страница события не отвечает / элементы отсутствуют"
                    )
                    await self.cdp_pool.stop_and_remove_worker(current_worker, reason="Readiness confirmation failed")
                return None

            except Exception as exc:
                LOGGER.warning(
                    f"[Worker #{current_worker.worker_index}] Readiness check exception on {current_worker.profile.name}: {exc}"
                )
                if swaps_done < max_profile_swaps and self.cdp_pool:
                    new_w = await self.cdp_pool.replace_worker_with_reserve(
                        current_worker, reason=f"Readiness error: {exc}"
                    )
                    if new_w:
                        current_worker = new_w
                        swaps_done += 1
                        continue

                if self.cdp_pool:
                    await self.cdp_pool.stop_and_remove_worker(current_worker, reason=f"Readiness exception: {exc}")
                return None

        LOGGER.error(
            f"[Worker #{current_worker.worker_index}] Exceeded max swaps ({max_profile_swaps}). Closing browser."
        )
        if self.cdp_pool:
            await self.cdp_pool.stop_and_remove_worker(current_worker, reason="Max profile swaps exceeded")
        return None

    async def _ensure_worker_accessible(
        self,
        worker: BrowserWorker,
        show: Show,
    ) -> Optional[BrowserWorker]:
        """Backwards-compatible wrapper around _ensure_worker_ready_for_show."""
        return await self._ensure_worker_ready_for_show(worker, show, initial_delay_s=0.0)
