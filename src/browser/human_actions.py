"""Human interaction helpers, dialog dismissers, and DataDome slider solvers."""

from __future__ import annotations

import asyncio
import math
import random
import re
from typing import List, Optional, Tuple
from playwright.async_api import Frame, Page, Locator

from src.utils.logger import LOGGER


async def human_sleep(delay_range_ms: Tuple[int, int]) -> None:
    """Sleep for a randomized duration within delay_range_ms."""
    lo, hi = delay_range_ms
    if hi < lo:
        lo, hi = hi, lo
    delay_ms = random.randint(lo, hi)
    await asyncio.sleep(delay_ms / 1000.0)


TRUSTARC_ACCEPT_SELECTORS: List[str] = [
    "button#truste-consent-button",
    "#truste-consent-button",
    "#truste-consent-buttons button:not(#truste-consent-required):not(#truste-show-consent)",
    "#truste-consent-track button:not(#truste-consent-required):not(#truste-show-consent)",
    "#consent_blackbar button:not(#truste-consent-required):not(#truste-show-consent)",
    "button#truste-consent-required",
    "#truste-consent-required",
]

TRUSTARC_IFRAME_SELECTORS: List[str] = [
    "a.call",
    "a.required",
]

ONETRUST_ACCEPT_SELECTORS: List[str] = [
    "button#onetrust-accept-btn-handler",
    "#onetrust-accept-btn-handler",
    "button#accept-recommended-btn-handler",
    "#onetrust-banner-sdk button[id*='accept']",
    (
        "#onetrust-button-group button"
        ":not(#onetrust-pc-btn-handler)"
        ":not(#onetrust-reject-all-handler)"
        ":not([id*='reject'])"
        ":not([id*='pc-btn'])"
        ":not([class*='cookie-setting'])"
        ":not([class*='setting'])"
    ),
    (
        "#onetrust-banner-sdk .ot-sdk-row button"
        ":not(#onetrust-pc-btn-handler)"
        ":not(#onetrust-reject-all-handler)"
        ":not(.ot-close-icon)"
        ":not([id*='reject'])"
        ":not([id*='pc-btn'])"
        ":not([class*='close'])"
    ),
    "#onetrust-banner-sdk button.onetrust-close-btn-handler, #onetrust-banner-sdk .ot-close-icon",
]

GENERIC_COOKIE_SELECTORS: List[str] = [
    "button:has-text('Accept All Cookies')",
    "button:has-text('Accept Cookies')",
    "button:has-text('I Accept')",
    "button:has-text('Allow All')",
    "button:has-text('Принять')",
    "button:has-text('Согласен')",
    # Etix Cookie Consent Overlay
    "div[class*='cookie'] button:has-text('OK')",
    "div[class*='cookie'] button.btn-primary",
    "div[class*='cookie'] button",
    "#cookie-consent button",
    ".cookie-banner button",
    "button:text-is('OK')",
    "button:has-text('OK')",
]

_ASYNC_COOKIE_WAIT_UNION = (
    "#truste-consent-button, "
    "#truste-consent-required, "
    "#truste-consent-track button, "
    "#consent_blackbar button, "
    "#onetrust-accept-btn-handler, "
    "#accept-recommended-btn-handler, "
    "#onetrust-banner-sdk button, "
    "#cookie-consent button, "
    ".cookie-banner button, "
    "div[class*='cookie'] button"
)


def _get_cookie_scopes(page: Page) -> List[Page | Frame]:
    """Return main page followed by non-captcha, non-datadome child frames."""
    scopes: List[Page | Frame] = [page]
    try:
        main_frame = getattr(page, "main_frame", None)
        for frame in getattr(page, "frames", []) or []:
            if main_frame is not None and frame == main_frame:
                continue
            f_url = (getattr(frame, "url", "") or "").lower()
            if "captcha" in f_url or "datadome" in f_url:
                continue
            scopes.append(frame)
    except Exception:
        pass
    return scopes


async def _try_click_cookie_selectors(
    scope: Page | Frame,
    selectors: List[str],
) -> Optional[str]:
    """Check cookie selectors in priority order and click the first visible one."""
    for sel in selectors:
        try:
            btn = scope.locator(sel).first
            if not await btn.is_visible():
                continue
            try:
                await btn.click(timeout=1500)
            except Exception:
                await btn.evaluate("el => el.click()")

            if "truste" in sel or "consent_blackbar" in sel:
                try:
                    await scope.locator("#truste-consent-track").first.wait_for(
                        state="hidden", timeout=600
                    )
                except Exception:
                    pass
            elif "onetrust" in sel:
                try:
                    await scope.locator("#onetrust-banner-sdk").first.wait_for(
                        state="hidden", timeout=600
                    )
                except Exception:
                    pass
            await asyncio.sleep(0.2)
            return sel
        except Exception:
            continue
    return None


async def accept_cookies_if_present(page: Page, timeout_ms: int = 1500) -> bool:
    """Detect and click cookie consent buttons (language-independent TrustArc, OneTrust, and Etix fallback)."""

    async def _scan_all_scopes() -> bool:
        scopes = _get_cookie_scopes(page)

        # 1. TrustArc (primary CMP used on Etix)
        for scope in scopes:
            matched = await _try_click_cookie_selectors(scope, TRUSTARC_ACCEPT_SELECTORS)
            if matched:
                LOGGER.info(f"Accepted cookies via {matched}")
                return True
            scope_url = (getattr(scope, "url", "") or "").lower()
            if scope is not page and "trustarc.com" in scope_url:
                matched = await _try_click_cookie_selectors(scope, TRUSTARC_IFRAME_SELECTORS)
                if matched:
                    LOGGER.info(f"Accepted cookies via {matched}")
                    return True

        # 2. OneTrust (secondary CMP)
        for scope in scopes:
            matched = await _try_click_cookie_selectors(scope, ONETRUST_ACCEPT_SELECTORS)
            if matched:
                LOGGER.info(f"Accepted cookies via {matched}")
                return True

        # 3. Generic cookie banners fallback
        for scope in scopes:
            matched = await _try_click_cookie_selectors(scope, GENERIC_COOKIE_SELECTORS)
            if matched:
                LOGGER.debug(f"Accepted cookies via {matched}")
                return True

        return False

    # 1. Fast path: immediate scan if banner is already rendered
    if await _scan_all_scopes():
        return True

    # 2. Async wait path: TrustArc/OneTrust SDK mounts banner asynchronously after domcontentloaded
    if timeout_ms > 0:
        try:
            await page.locator(_ASYNC_COOKIE_WAIT_UNION).first.wait_for(
                state="visible", timeout=timeout_ms
            )
        except Exception:
            pass
        if await _scan_all_scopes():
            return True

    return False


async def close_blocking_popups(page: Page, timeout_ms: int = 1500) -> None:
    """Close age verification, newsletter popups, idle modals, and venue disclaimer dialogues."""
    popup_selectors = [
        "button[aria-label='Close']",
        "button.close",
        ".modal-header button.close",
        ".modal-footer button:has-text('I am 21 or older')",
        "button:has-text('Continue to Event')",
        "button:has-text('Close')",
        "button:has-text('Закрыть')",
        "button:has-text('Yes, I am over 21')",
        "button:has-text('I Agree')",
        "button:has-text('Agree')",
        "button:has-text('I agree')",
        "button:has-text('Accept')",
        "button:has-text('Got it')",
        "button:has-text('Understood')",
        "button:has-text('Enter Site')",
        "button:has-text('Enter')",
        "button:has-text('Continue')",
        "button:has-text('Proceed')",
        "button:has-text('OK')",
        "button[data-dismiss='modal']",
        "button[data-bs-dismiss='modal']",
        "a[data-dismiss='modal']",
        ".modal-close",
    ]
    for sel in popup_selectors:
        try:
            btn = page.locator(sel).first
            if await btn.is_visible(timeout=timeout_ms):
                await btn.click(timeout=1000)
                await asyncio.sleep(0.3)
        except Exception:
            continue

    # Extra safety: remove blocking backdrop if present and inactive
    try:
        backdrop = page.locator(".modal-backdrop")
        if await backdrop.is_visible(timeout=300):
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.2)
    except Exception:
        pass

    # Extra check: Etix venue tax scheme cart conflict
    try:
        await handle_empty_shopping_cart_conflict(page, timeout_ms=250)
    except Exception:
        pass


def _extract_perf_id(url: str) -> Optional[str]:
    """Extract performance ID from URL."""
    m = re.search(r"/(?:p|e)/(\d+)", url, re.I)
    if m:
        return m.group(1)
    m = re.search(r"performance_id=(\d+)", url, re.I)
    if m:
        return m.group(1)
    return None


async def handle_empty_shopping_cart_conflict(
    page: Page,
    target_url: Optional[str] = None,
    timeout_ms: int = 1500,
) -> bool:
    """
    Detect and resolve Etix venue tax scheme conflict:
    'You requested venue has different tax scheme with the venue in cart.
     Please click the button to go back, or click the link of View Shopping Cart to view shopping cart info,
     or click the link of Empty Shopping Cart to remove the tickets from your cart and select another performance or package to buy tickets.'
    
    Clicks 'Empty Shopping Cart' link to clear the cart and proceed to the site.
    """
    try:
        empty_cart_union = (
            "a:has-text('Empty Shopping Cart'), "
            "a:has-text('Empty shopping cart'), "
            "button:has-text('Empty Shopping Cart'), "
            "a[href*='emptyShoppingCart'], "
            "a[href*='emptyCart']"
        )
        empty_cart_link = page.locator(empty_cart_union).first
        is_link_visible = False
        try:
            is_link_visible = await empty_cart_link.is_visible(timeout=timeout_ms)
        except Exception:
            pass

        tax_conflict_visible = False
        if not is_link_visible:
            try:
                tax_text = page.locator(
                    "text=/different tax scheme/i, text=/tax scheme with the venue in cart/i"
                ).first
                tax_conflict_visible = await tax_text.is_visible(timeout=300)
            except Exception:
                pass

        if not is_link_visible and not tax_conflict_visible:
            return False

        LOGGER.warning(
            "Detected Etix venue tax scheme / cart conflict ('different tax scheme with the venue in cart'). "
            "Clicking 'Empty Shopping Cart' to clear cart and enter site..."
        )

        # Auto-accept JavaScript confirmation dialogs if triggered by click
        def _handle_dialog(dialog):
            asyncio.create_task(dialog.accept())

        page.once("dialog", _handle_dialog)

        clicked = False
        if is_link_visible:
            try:
                await empty_cart_link.click(timeout=3000)
                clicked = True
            except Exception as click_err:
                LOGGER.debug(f"Direct click on 'Empty Shopping Cart' link failed: {click_err}")

        if not clicked:
            try:
                fallback_loc = page.locator("text='Empty Shopping Cart'").first
                if await fallback_loc.is_visible(timeout=1000):
                    await fallback_loc.click(timeout=3000)
                    clicked = True
            except Exception:
                pass

        if not clicked:
            try:
                href_loc = page.locator("a[href*='empty']").first
                if await href_loc.is_visible(timeout=1000):
                    await href_loc.click(timeout=3000)
                    clicked = True
            except Exception:
                pass

        if not clicked:
            LOGGER.error("Failed to click 'Empty Shopping Cart' link on tax scheme conflict page.")
            return False

        # Wait for page navigation and DOM hydration
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=7000)
        except Exception:
            pass
        await asyncio.sleep(1.0)

        # Edge-case safety: ensure page lands on target show URL
        if target_url:
            curr_url = page.url.lower()
            perf_id = _extract_perf_id(target_url)
            on_target = False
            if perf_id and (f"/p/{perf_id}" in curr_url or f"/{perf_id}" in curr_url or perf_id in curr_url):
                on_target = True
            elif target_url.lower() in curr_url:
                on_target = True

            if not on_target:
                try:
                    body_lower = (await page.inner_text("body", timeout=1000)).lower()
                    if "tax scheme" in body_lower or "cart" in curr_url or "empty" in curr_url:
                        LOGGER.info(f"Navigating to target event URL after emptying cart: {target_url}...")
                        await page.goto(target_url, wait_until="domcontentloaded", timeout=15000)
                        await asyncio.sleep(0.5)
                except Exception:
                    pass

        LOGGER.info("Cleared cart and entered site successfully via 'Empty Shopping Cart'.")
        return True
    except Exception as exc:
        LOGGER.warning(f"Exception while handling tax scheme cart conflict: {exc}")
        return False


async def handle_captcha_required_back(page: Page, target_url: Optional[str] = None) -> bool:
    """
    Handle Etix captcha error pages:
    - SYS-BS-004: 'Response to CAPTCHA is required. Please go back and try again. Status Code: SYS-BS-004'
    - SYS-BS-003: 'The CAPTCHA has expired. Please click the button and try a new CAPTCHA. Status Code: SYS-BS-003'
    1. Check if error is present on page.
    2. Click the 'Back' button (green or orange) to return to the performance selection form.
    3. Fallback to page.go_back() or direct navigation to target_url if button click fails.
    4. Wait for page hydration and return True once back on event page.
    """
    try:
        has_error = False
        detected_code = "SYS-BS"
        try:
            err_loc = page.locator(
                "text=/Response to CAPTCHA is required/i, "
                "text=/The CAPTCHA has expired/i, "
                "text=/try a new CAPTCHA/i, "
                "text=/SYS-BS-004/i, "
                "text=/SYS-BS-003/i, "
                "text=/Status Code:\\s*SYS-BS-(003|004)/i"
            ).first
            if await err_loc.is_visible(timeout=300):
                has_error = True
        except Exception:
            pass

        if not has_error:
            try:
                body_lower = (await page.inner_text("body", timeout=300)).lower()
                if any(k in body_lower for k in [
                    "sys-bs-004", "sys-bs-003",
                    "response to captcha is required",
                    "the captcha has expired",
                    "try a new captcha",
                ]):
                    has_error = True
                    if "sys-bs-003" in body_lower or "the captcha has expired" in body_lower:
                        detected_code = "SYS-BS-003"
                    elif "sys-bs-004" in body_lower:
                        detected_code = "SYS-BS-004"
            except Exception:
                pass

        if not has_error:
            return False

        LOGGER.warning(f"Detected {detected_code} error page. Attempting to click 'Back' button...")

        back_selectors = [
            "button:has-text('Back')",
            "input[value='Back' i]",
            "a:has-text('Back')",
            "button.btn:has-text('Back')",
            "a.btn:has-text('Back')",
            ".btn:has-text('Back')",
            "[role='button']:has-text('Back')",
            "button[value='Back' i]",
            "input[type='button'][value*='Back' i]",
            "input[type='submit'][value*='Back' i]",
            "text=/^Back$/i",
        ]

        clicked = False
        for sel in back_selectors:
            try:
                btn = page.locator(sel).first
                if await btn.is_visible(timeout=400):
                    await btn.scroll_into_view_if_needed(timeout=1000)
                    try:
                        await btn.click(timeout=2500)
                    except Exception:
                        await btn.evaluate("el => el.click()")
                    clicked = True
                    LOGGER.info(f"Clicked 'Back' button via {sel}.")
                    break
            except Exception:
                continue

        if not clicked:
            LOGGER.warning("Could not find/click 'Back' button directly. Calling page.go_back()...")
            try:
                await page.go_back(wait_until="domcontentloaded", timeout=7000)
                clicked = True
            except Exception as gb_exc:
                LOGGER.debug(f"page.go_back() failed: {gb_exc}")

        try:
            await page.wait_for_load_state("domcontentloaded", timeout=7000)
        except Exception:
            pass
        await asyncio.sleep(1.0)

        still_on_error = False
        try:
            body_now = (await page.inner_text("body", timeout=400)).lower()
            if any(k in body_now for k in [
                "sys-bs-004", "sys-bs-003",
                "response to captcha is required",
                "the captcha has expired",
            ]):
                still_on_error = True
        except Exception:
            pass

        if still_on_error and target_url:
            LOGGER.info(f"Still on error page after Back. Navigating directly to target URL: {target_url}...")
            try:
                await page.goto(target_url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(0.5)
            except Exception:
                pass

        LOGGER.info(f"Successfully recovered from {detected_code} error page via 'Back'.")
        return True

    except Exception as exc:
        LOGGER.warning(f"Exception in handle_captcha_required_back: {exc}")
        return False



async def _human_mouse_approach(page: Page, target_x: float, target_y: float) -> None:
    """
    Move the mouse cursor smoothly from a natural screen position to the slider handle.
    Simulates genuine user eye-tracking and hand movement approaching the challenge.
    """
    try:
        vp = page.viewport_size or {"width": 1280, "height": 800}
        # Start from a realistic position in viewport (e.g. upper-middle area where user was reading)
        start_px = random.uniform(vp["width"] * 0.30, vp["width"] * 0.65)
        start_py = random.uniform(vp["height"] * 0.20, vp["height"] * 0.50)

        # Ensure start point is at least 120px away from target handle to produce an authentic approach arc
        if abs(start_px - target_x) < 100:
            start_px = target_x - random.uniform(140.0, 260.0)

        steps = random.randint(12, 16)
        approach_pts = _generate_bezier_points(start_px, start_py, target_x, target_y, steps=steps)
        for ax, ay in approach_pts:
            await page.mouse.move(ax, ay)
            await asyncio.sleep(random.uniform(0.012, 0.022))
    except Exception as exc:
        LOGGER.debug(f"Mouse approach notice: {exc}")


def _generate_bezier_points(
    start_x: float,
    start_y: float,
    end_x: float,
    end_y: float,
    steps: int = 42,
) -> List[Tuple[float, float]]:
    """
    Generate humanized drag points using a cubic Bezier curve with 3-phase kinematics:
    - Ease-In acceleration phase
    - Cruise phase with realistic dual-axis micro-jitter (X and Y axes)
    - Ease-Out deceleration phase near the target edge
    """
    points = []
    dx = end_x - start_x
    dy = end_y - start_y

    # Control points with natural human curvature
    ctrl1_x = start_x + dx * random.uniform(0.20, 0.35)
    ctrl1_y = start_y + random.uniform(-4.0, 4.0)
    ctrl2_x = start_x + dx * random.uniform(0.65, 0.82)
    ctrl2_y = end_y + random.uniform(-3.0, 3.0)

    for i in range(1, steps + 1):
        raw_t = i / steps
        # Smoothstep / cubic easing for natural human acceleration and deceleration
        eased_t = (3 * (raw_t ** 2) - 2 * (raw_t ** 3)) if i < steps else 1.0

        inv = 1.0 - eased_t
        x = (inv ** 3) * start_x + 3 * (inv ** 2) * eased_t * ctrl1_x + 3 * inv * (eased_t ** 2) * ctrl2_x + (eased_t ** 3) * end_x
        y = (inv ** 3) * start_y + 3 * (inv ** 2) * eased_t * ctrl1_y + 3 * inv * (eased_t ** 2) * ctrl2_y + (eased_t ** 3) * end_y

        # Dual-axis micro-tremor (X and Y): higher during cruise phase, dampened at edges
        if 0.15 <= raw_t <= 0.88:
            jitter_y = random.uniform(-2.0, 2.0)
            jitter_x = random.uniform(-0.8, 0.8)
        elif raw_t < 0.15:
            jitter_y = random.uniform(-0.6, 0.6)
            jitter_x = random.uniform(-0.3, 0.3)
        else:
            jitter_y = random.uniform(-0.3, 0.3) if i < steps else 0.0
            jitter_x = 0.0

        points.append((x + jitter_x, y + jitter_y))

    return points


async def _find_active_slider_handle(page: Page, targets: List[str], timeout_ms: int = 1500) -> Tuple[Optional[Locator], Optional[Frame]]:
    """Scan main page and all nested frames to locate an active, visible DataDome slider handle."""
    frames_to_check: List[Optional[Frame]] = []
    for frame in page.frames:
        f_url = (frame.url or "").lower()
        if "captcha" in f_url or "datadome" in f_url:
            frames_to_check.insert(0, frame)
        else:
            frames_to_check.append(frame)

    scopes = frames_to_check + [None]
    for scope in scopes:
        context = scope if scope is not None else page
        for sel in targets:
            try:
                loc = context.locator(sel).first
                if await loc.is_visible(timeout=timeout_ms):
                    return loc, scope
            except Exception:
                continue

    # Fallback to explicit iframe locator
    try:
        iframe_loc = page.locator("iframe[src*='captcha-delivery'], iframe[src*='datadome']").first
        if await iframe_loc.is_visible(timeout=min(timeout_ms, 600)):
            c_frame = await iframe_loc.content_frame()
            if c_frame:
                for sel in targets:
                    try:
                        loc = c_frame.locator(sel).first
                        if await loc.is_visible(timeout=min(timeout_ms, 600)):
                            return loc, c_frame
                    except Exception:
                        continue
    except Exception:
        pass

    return None, None


async def deep_storage_wipe(
    page: Page,
    origins: Optional[List[str]] = None,
) -> bool:
    """
    Perform a complete deep wipe of browser storage, caches, and cookies via Chrome DevTools Protocol (CDP).
    Emulates selecting 'Delete browsing data: All time' with all checkboxes enabled:
    - Clears cookies, localStorage, sessionStorage, IndexedDB, ServiceWorkers, CacheStorage for target origins.
    - Purges the browser network disk and memory cache.
    Targets 'https://www.etix.com' and 'https://geo.captcha-delivery.com' by default.
    """
    if not origins:
        origins = [
            "https://www.etix.com",
            "https://geo.captcha-delivery.com",
            "https://ct.captcha-delivery.com",
            "https://datadome.co",
        ]

    try:
        cdp = await page.context.new_cdp_session(page)
    except Exception as cdp_init_err:
        LOGGER.debug(f"Could not open CDP session for deep_storage_wipe: {cdp_init_err}")
        try:
            await page.context.clear_cookies()
            await page.evaluate("""() => {
                try { localStorage.clear(); } catch(e) {}
                try { sessionStorage.clear(); } catch(e) {}
            }""")
        except Exception:
            pass
        return False

    wiped_origins = 0
    try:
        for origin in origins:
            try:
                await cdp.send("Storage.clearDataForOrigin", {
                    "origin": origin,
                    "storageTypes": "all",
                })
                wiped_origins += 1
            except Exception as st_err:
                LOGGER.debug(f"Storage.clearDataForOrigin notice for {origin}: {st_err}")

        try:
            await cdp.send("Network.clearBrowserCache")
        except Exception:
            pass
        try:
            await cdp.send("Network.clearBrowserCookies")
        except Exception:
            pass

        LOGGER.info(
            f"Deep storage wipe executed via CDP across {wiped_origins} origins "
            f"(cleared cookies, localStorage, IndexedDB, ServiceWorkers, and network cache)."
        )
        return True
    except Exception as wipe_err:
        LOGGER.warning(f"Error during CDP deep storage wipe: {wipe_err}")
        return False
    finally:
        try:
            await cdp.detach()
        except Exception:
            pass


async def _extract_datadome_verdict(page: Page) -> Tuple[Optional[str], Optional[str]]:
    """
    Extract DataDome verdict ('t': 'fe' vs 'bv') and challenge type ('rt': 'c' vs 'i').
    - 'fe' = Front-End challenge (solvable slider or interstitial)
    - 'bv' = Bad Verdict / Hard Blocked IP (solving slider will have no effect, IP is banned)
    Returns: (verdict, challenge_type), e.g. ('bv', 'c') or ('fe', 'c') or (None, None).
    """
    verdict: Optional[str] = None
    challenge_type: Optional[str] = None

    # 1. Check frame URLs for ?t= or &t=
    for f in page.frames:
        f_url = (f.url or "")
        if "captcha-delivery" in f_url or "datadome" in f_url:
            m_t = re.search(r"[?&]t=([a-z]+)", f_url, re.I)
            if m_t:
                verdict = m_t.group(1).lower()
            m_rt = re.search(r"[?&]rt=([a-z]+)", f_url, re.I)
            if m_rt:
                challenge_type = m_rt.group(1).lower()
            if verdict:
                return verdict, challenge_type

    # 2. Evaluate window.dd inside all frames
    for f in page.frames:
        try:
            res = await f.evaluate("""() => {
                try {
                    if (window.dd && typeof window.dd === 'object') {
                        return { t: window.dd.t || null, rt: window.dd.rt || null };
                    }
                } catch(e) {}
                return null;
            }""")
            if res and isinstance(res, dict) and res.get("t"):
                return str(res.get("t")).lower(), str(res.get("rt", "")).lower()
        except Exception:
            continue

    # 3. Check page content for var dd = {...}
    try:
        content = await page.content()
        m_dd = re.search(r"var\s+dd\s*=\s*\{([^}]+)\}", content)
        if m_dd:
            dd_body = m_dd.group(1)
            m_t = re.search(r"['\"]?t['\"]?\s*:\s*['\"]([^'\"]+)['\"]", dd_body)
            if m_t:
                verdict = m_t.group(1).lower()
            m_rt = re.search(r"['\"]?rt['\"]?\s*:\s*['\"]([^'\"]+)['\"]", dd_body)
            if m_rt:
                challenge_type = m_rt.group(1).lower()
            if verdict:
                return verdict, challenge_type
    except Exception:
        pass

    return verdict, challenge_type


async def solve_datadome_slider(
    page: Page,
    timeout_ms: int = 5000,
    reload_first: bool = True,
) -> bool:
    """
    Detects and smoothly solves the DataDome slider challenge across all frames (main and iframes)
    using bio-kinematic Bezier mouse motion with approach trajectory, dual-axis tremor, and overshoot.
    If reload_first=True, executes up to 2 soft reloads first with auto-confirm of resubmission dialogs.
    Returns True if solved and verified, False otherwise.
    """
    LOGGER.info("Attempting humanized Drag & Drop on DataDome slider across all frames (up to 2 attempts)...")

    slider_targets = [
        ".slider",
        "div.slider",
        ".sliderContainer .slider",
        ".sliderContainer > .slider",
        ".slider-button",
        "#sec-slider",
        ".sec-slider-btn",
        "#sec-slider-button",
        "[role='slider']",
        ".slider-handle",
        ".slider-thumb",
        ".geetest_slider_button",
        "#sec-slider-btn",
        ".captcha-slider-btn",
        "div.sliderBtn",
        "#slider",
        ".tc-slider-normal",
        "div[class*='slider']",
        "div[class*='handle']",
        "div[class*='thumb']",
        "button[class*='slider']",
        "button[role='slider']",
        ".sec-cpt-slider",
        ".slider_btn",
    ]

    track_targets = [
        ".sliderContainer",
        ".sliderbg",
        "#sec-slider-track",
        "#ddv1-captcha-container",
        "#captcha-container",
        ".slider-track",
        ".track",
        ".sliderWrapper",
        "div[class*='track']",
        "#track",
        ".slider-bg",
        "#sec-cpt-content",
        ".slider-bar",
        "div[class*='slider-container']",
        "div[class*='slider_track']",
    ]

    # 0. Fast-path: Check if already solved (.slider-success/.captcha-success)
    try:
        for f in page.frames:
            try:
                if await f.locator(".slider-success, .captcha-success").first.is_visible(timeout=100):
                    LOGGER.info("DataDome slider already solved (detected .slider-success/.captcha-success in frame)!")
                    return True
            except Exception:
                continue
        if await page.locator(".slider-success, .captcha-success").first.is_visible(timeout=100):
            LOGGER.info("DataDome slider already solved (detected .slider-success/.captcha-success in page)!")
            return True
    except Exception:
        pass

    # 0.1 Check DataDome verdict before attempting solve
    early_verdict, early_rt = await _extract_datadome_verdict(page)
    if early_verdict == "bv":
        LOGGER.warning(
            f"DataDome challenge has HARD-BLOCKED verdict (t='bv', rt='{early_rt}'). "
            f"Proxy/IP is blacklisted by DataDome. Solving or reloading will have no effect."
        )
        return False
    elif early_verdict == "fe":
        LOGGER.info(f"DataDome challenge verdict is solvable (t='fe', rt='{early_rt}').")

    # 0.5. User Policy: Exactly 2 soft reloads before attempting to drag
    if reload_first:
        initial_handle, _ = await _find_active_slider_handle(page, slider_targets, timeout_ms=150)
        if initial_handle:
            # Set up auto-confirm dialog handler to catch 'Confirm Form Resubmission' on POST pages
            async def _auto_confirm_dialog(dialog):
                LOGGER.info(
                    f"Auto-confirming browser dialog during reload: type='{dialog.type}', "
                    f"message='{dialog.message}' (Continue/Confirm)"
                )
                try:
                    await dialog.accept()
                except Exception as d_err:
                    LOGGER.debug(f"Dialog accept error: {d_err}")

            page.on("dialog", _auto_confirm_dialog)
            try:
                for reload_attempt in range(1, 3):
                    # Check if verdict became hard-blocked before reloading
                    v_check, _ = await _extract_datadome_verdict(page)
                    if v_check == "bv":
                        LOGGER.warning(
                            f"DataDome challenge has HARD-BLOCKED verdict (t='bv') on reload {reload_attempt}/2. "
                            f"Aborting slider solve to trigger immediate Hot-Swap."
                        )
                        return False

                    LOGGER.info(f"DataDome slider challenge encountered. Executing soft reload {reload_attempt}/2 per policy...")
                    try:
                        await page.reload(wait_until="domcontentloaded", timeout=12000)
                        await asyncio.sleep(random.uniform(1.2, 1.8))
                        await accept_cookies_if_present(page, timeout_ms=300)
                        await close_blocking_popups(page, timeout_ms=300)
                    except Exception as re_err:
                        LOGGER.debug(f"Pre-solve reload #{reload_attempt} notice: {re_err}")

                    # Check if slider cleared upon reload
                    recheck_handle, _ = await _find_active_slider_handle(page, slider_targets, timeout_ms=250)
                    if not recheck_handle:
                        LOGGER.info(
                            f"DataDome slider challenge cleared after soft reload #{reload_attempt}! "
                            f"Proceeding without dragging."
                        )
                        return True

                    v_post, _ = await _extract_datadome_verdict(page)
                    if v_post == "bv":
                        LOGGER.warning(
                            f"DataDome challenge verdict became HARD-BLOCKED (t='bv') after reload #{reload_attempt}. "
                            f"Aborting slider solve to trigger immediate Hot-Swap."
                        )
                        return False

                LOGGER.info("DataDome slider still present after 2 soft reloads. Proceeding with bio-kinematic solve...")
            finally:
                try:
                    page.remove_listener("dialog", _auto_confirm_dialog)
                except Exception:
                    pass

    for attempt in range(1, 3):
        LOGGER.info(f"Executing DataDome slider solve attempt {attempt}/2...")
        try:
            await page.bring_to_front()
        except Exception:
            pass

        w_timeout = 2000 if attempt == 1 else 1000
        target_handle, target_frame = await _find_active_slider_handle(page, slider_targets, timeout_ms=w_timeout)

        if not target_handle:
            # Check if during wait the slider was solved or controls became active!
            try:
                for f in page.frames:
                    if await f.locator(".slider-success, .captcha-success").first.is_visible(timeout=100):
                        LOGGER.info("DataDome slider solved successfully (found .slider-success/.captcha-success)!")
                        return True
                if await page.locator(".slider-success, .captcha-success").first.is_visible(timeout=100):
                    LOGGER.info("DataDome slider solved successfully (found .slider-success/.captcha-success)!")
                    return True
            except Exception:
                pass

            LOGGER.warning(f"Could not find DataDome slider handle in any page/frames (attempt {attempt}/2).")
            if attempt < 2:
                await asyncio.sleep(0.8)
                continue
            return False

        try:
            try:
                await target_handle.scroll_into_view_if_needed(timeout=1000)
            except Exception:
                pass

            box_handle = await target_handle.bounding_box()
            if not box_handle or box_handle.get("width", 0) <= 0:
                LOGGER.warning("Found slider handle but bounding box is invalid.")
                if attempt < 2:
                    await asyncio.sleep(0.6)
                    continue
                return False

            # Find target or track
            search_context = target_frame if target_frame is not None else page

            # Priority 1: Check for explicit .sliderTarget (DataDome native target element)
            box_target = None
            for target_sel in [".sliderTarget", "div.sliderTarget", "i.sliderTargetIcon"]:
                try:
                    tgt_loc = search_context.locator(target_sel).first
                    if await tgt_loc.is_visible(timeout=200):
                        candidate_tgt = await tgt_loc.bounding_box()
                        if candidate_tgt and candidate_tgt.get("width", 0) > 0:
                            box_target = candidate_tgt
                            break
                except Exception:
                    continue

            # Priority 2: Find track container
            box_track = None
            for t_sel in track_targets:
                try:
                    track_loc = search_context.locator(t_sel).first
                    if await track_loc.is_visible(timeout=200):
                        candidate_box = await track_loc.bounding_box()
                        if candidate_box and candidate_box.get("width", 0) > box_handle["width"]:
                            box_track = candidate_box
                            break
                except Exception:
                    continue

            start_x = box_handle["x"] + box_handle["width"] / 2.0
            start_y = box_handle["y"] + box_handle["height"] / 2.0

            if box_target:
                push = random.uniform(1.5, 3.5) if attempt == 2 else random.uniform(0.5, 2.0)
                end_x = box_target["x"] + (box_target["width"] / 2.0) + push
                LOGGER.info(f"Targeting DataDome native .sliderTarget at x={end_x:.1f}")
            elif box_track:
                track_right = box_track["x"] + box_track["width"]
                pad_x = max(0.0, box_handle["x"] - box_track["x"])
                push = random.uniform(2.5, 4.5) if attempt == 2 else random.uniform(1.0, 3.0)
                end_x = (track_right - pad_x) - (box_handle["width"] / 2.0) + push
            else:
                try:
                    p_width = await target_handle.evaluate(
                        "el => el.parentElement ? el.parentElement.getBoundingClientRect().width : 0"
                    )
                    if p_width and p_width > box_handle["width"] * 1.5:
                        push = random.uniform(3.0, 5.0) if attempt == 2 else random.uniform(2.0, 4.0)
                        end_x = box_handle["x"] + p_width - (box_handle["width"] / 2.0) + push
                    else:
                        distance = random.uniform(315.0, 340.0)
                        end_x = start_x + distance
                except Exception:
                    distance = random.uniform(315.0, 340.0)
                    end_x = start_x + distance

            vp = page.viewport_size or {"width": 1280, "height": 800}
            end_x = min(end_x, vp["width"] - 6)
            end_y = start_y + random.uniform(-1.0, 1.0)

            LOGGER.info(
                f"[Attempt {attempt}/2] Slider drag plan: start=({start_x:.1f}, {start_y:.1f}) -> end=({end_x:.1f}, {end_y:.1f}) "
                f"[Distance: {end_x - start_x:.1f}px]"
            )

            # Ensure page is in front and focused
            try:
                await page.bring_to_front()
            except Exception:
                pass

            try:
                await target_handle.focus()
            except Exception:
                pass

            # Phase 1: Natural approach from realistic screen position
            await _human_mouse_approach(page, start_x, start_y)

            # Phase 2: Natural visual pause over handle before pressing down
            await asyncio.sleep(random.uniform(0.12, 0.22))
            await page.mouse.down()
            # Phase 3: Grip hold before motion starts
            await asyncio.sleep(random.uniform(0.06, 0.12))

            # Phase 4: Human-speed drag trajectory (38-48 steps, ~750-950ms total)
            steps = random.randint(38, 48) if attempt == 1 else random.randint(32, 40)
            points = _generate_bezier_points(start_x, start_y, end_x, end_y, steps=steps)
            pause_milestone = random.randint(int(steps * 0.45), int(steps * 0.65))

            for idx, (px, py) in enumerate(points):
                await page.mouse.move(px, py)
                if idx == pause_milestone and attempt == 1:
                    # Realistic mid-drag micro-hesitation (eye tracking)
                    await asyncio.sleep(random.uniform(0.025, 0.045))
                else:
                    phase_ratio = idx / steps
                    if phase_ratio < 0.20 or phase_ratio > 0.80:
                        await asyncio.sleep(random.uniform(0.018, 0.026))
                    else:
                        await asyncio.sleep(random.uniform(0.012, 0.018))

            # Phase 5: Natural overshoot & elastic settle
            # Real hands push slightly past the target, then bounce back
            overshoot_x = end_x + random.uniform(2.0, 4.0)
            await page.mouse.move(overshoot_x, end_y)
            await asyncio.sleep(random.uniform(0.05, 0.09))

            # Bounce back to target
            settle_x = end_x + random.uniform(0.4, 1.2)
            await page.mouse.move(settle_x, end_y)
            await asyncio.sleep(random.uniform(0.04, 0.08))

            # Phase 6: Final lock-in hold before release
            await asyncio.sleep(random.uniform(0.14, 0.22))
            await page.mouse.up()
            LOGGER.info(f"[Attempt {attempt}/2] Completed slider drag motion. Checking validation...")

            # Verification loop (up to 7.0s with 300ms polling for network response over proxy)
            for _ in range(23):
                await asyncio.sleep(0.30)
                # 0. Fast-path check: DataDome success classes
                try:
                    s_ctx = target_frame if target_frame is not None else page
                    if await s_ctx.locator(".slider-success, .captcha-success").first.is_visible(timeout=150):
                        LOGGER.info("DataDome slider solved successfully (found .slider-success/.captcha-success)!")
                        return True
                except Exception:
                    pass

                # 1. Primary check: handle became hidden/detached
                try:
                    if not await target_handle.is_visible(timeout=200):
                        LOGGER.info("DataDome slider cleared successfully (handle hidden)!")
                        return True
                except Exception:
                    LOGGER.info("DataDome slider handle detached / solved!")
                    return True

                # 2. Check if iframe containing captcha closed or detached
                if target_frame is not None:
                    try:
                        if target_frame.is_detached():
                            LOGGER.info("DataDome captcha frame detached / solved!")
                            return True
                    except Exception:
                        pass

            # If not solved and attempt == 1, pause before retry
            if attempt < 2:
                LOGGER.info("Slider not cleared after first attempt. Retrying with alternate curve in 0.5s...")
                await asyncio.sleep(0.5)

        except Exception as exc:
            LOGGER.warning(f"Failed to execute slider drag on attempt {attempt}: {exc}")
            if attempt < 2:
                await asyncio.sleep(0.6)

    # Final check after all attempts
    try:
        for f in page.frames:
            try:
                if await f.locator(".slider-success, .captcha-success").first.is_visible(timeout=150):
                    LOGGER.info("DataDome slider solved successfully (.slider-success visible on final check)!")
                    return True
            except Exception:
                continue
        if await page.locator(".slider-success, .captcha-success").first.is_visible(timeout=150):
            LOGGER.info("DataDome slider solved successfully (.slider-success visible on final check)!")
            return True


        if target_handle and not await target_handle.is_visible(timeout=400):
            LOGGER.info("DataDome slider solved on final check!")
            return True
    except Exception:
        return True

    return False


async def find_recaptcha_challenge_frame(page: Page) -> Optional[Frame]:
    """Find the active Google reCAPTCHA v2 / Enterprise challenge bframe across page frames."""
    # 1. Primary check: scan all frames for visible challenge UI elements
    for frame in page.frames:
        try:
            f_url = (frame.url or "").lower()
            if "recaptcha" in f_url:
                chal_loc = frame.locator(
                    "#rc-imageselect, #recaptcha-reload-button, .rc-button-reload, "
                    "#recaptcha-verify-button, .help-button-holder, #solver-button, "
                    "#recaptcha-liveness-button, .rc-button-liveness, #recaptcha-audio-button"
                ).first
                if await chal_loc.is_visible(timeout=150):
                    return frame
        except Exception:
            continue

    # 2. Check by URL containing bframe or challenge
    for frame in page.frames:
        f_url = (frame.url or "").lower()
        if "recaptcha" in f_url and ("bframe" in f_url or "challenge" in f_url):
            return frame

    # 3. Check by parent iframe locator in DOM (including enterprise and recaptcha.net)
    try:
        iframe_loc = page.locator(
            "iframe[src*='recaptcha/api2/bframe'], "
            "iframe[src*='recaptcha/enterprise/bframe'], "
            "iframe[src*='recaptcha.net/recaptcha/api2/bframe'], "
            "iframe[src*='recaptcha.net/recaptcha/enterprise/bframe'], "
            "iframe[title*='recaptcha' i], "
            "iframe[title*='challenge' i]"
        ).first
        if await iframe_loc.is_visible(timeout=300):
            c_frame = await iframe_loc.content_frame()
            if c_frame:
                return c_frame
    except Exception:
        pass
    return None


async def is_recaptcha_solved(page: Page) -> bool:
    """Check if the reCAPTCHA checkbox has been successfully verified (green checkmark)."""
    for frame in page.frames:
        if "recaptcha" in (frame.url or "").lower() and "anchor" in (frame.url or "").lower():
            try:
                anchor = frame.locator("#recaptcha-anchor, .recaptcha-checkbox").first
                if await anchor.is_visible(timeout=200):
                    val = await anchor.get_attribute("aria-checked")
                    if val == "true":
                        return True
                    classes = (await anchor.get_attribute("class") or "").split()
                    if "recaptcha-checkbox-checked" in classes:
                        return True
            except Exception:
                pass
    return False


async def is_recaptcha_challenge_visible(page: Page) -> bool:
    """Check whether a Google reCAPTCHA image challenge popup is currently visible."""
    if await is_recaptcha_solved(page):
        return False

    chal_selectors = [
        "#rc-imageselect",
        ".rc-imageselect-desc-wrapper",
        "#rc-imageselect-target",
        ".rc-imageselect-payload",
        "#recaptcha-reload-button",
        ".rc-button-reload",
        "#recaptcha-verify-button",
        ".help-button-holder",
        "#solver-button",
        "#recaptcha-liveness-button",
        ".rc-button-liveness",
        "#recaptcha-audio-button",
        ".rc-doscaptcha-body",
        ".rc-doscaptcha-header",
    ]
    chal_union = ", ".join(chal_selectors)

    frame = await find_recaptcha_challenge_frame(page)
    if frame:
        try:
            chal_loc = frame.locator(chal_union).first
            if await chal_loc.is_visible(timeout=300):
                return True
        except Exception:
            pass

    # Direct fallback: scan all frames across the page
    for f in page.frames:
        try:
            f_url = (f.url or "").lower()
            if "recaptcha" in f_url:
                chal_loc = f.locator(
                    "#rc-imageselect, #recaptcha-reload-button, #recaptcha-verify-button, "
                    ".help-button-holder, #solver-button, #recaptcha-liveness-button"
                ).first
                if await chal_loc.is_visible(timeout=150):
                    return True
        except Exception:
            continue

    return False


async def _is_recaptcha_doscaptcha(frame: Frame) -> bool:
    """
    Check if Google has blocked automated audio requests with doscaptcha
    ('Try again later. Your computer or network may be sending automated queries...').
    """
    try:
        dos_loc = frame.locator(".rc-doscaptcha-body, .rc-doscaptcha-header, .rc-doscaptcha-footer").first
        if await dos_loc.is_visible(timeout=150):
            return True
    except Exception:
        pass
    try:
        body_text = (await frame.inner_text("body", timeout=250)).lower()
        if "try again later" in body_text and "automated queries" in body_text:
            return True
    except Exception:
        pass
    return False


async def _click_recaptcha_reload(frame: Frame) -> bool:
    """Click reCAPTCHA Reload button ('↺') to request a fresh challenge."""
    reload_selectors = [
        "#recaptcha-reload-button",
        "button#recaptcha-reload-button",
        ".rc-button-reload",
        "button[title*='new challenge' i]",
        "button[title*='challenge' i]",
        "button[id*='reload']",
    ]
    for sel in reload_selectors:
        try:
            r_btn = frame.locator(sel).first
            if await r_btn.is_visible(timeout=400):
                try:
                    cls_attr = await r_btn.get_attribute("class") or ""
                    if "rc-button-disabled" in cls_attr:
                        continue
                except Exception:
                    pass
                await r_btn.scroll_into_view_if_needed(timeout=1000)
                try:
                    await r_btn.click(timeout=1500)
                except Exception:
                    await r_btn.evaluate("el => el.click()")
                LOGGER.info(f"Clicked reCAPTCHA reload button ('↺') via {sel}.")
                return True
        except Exception:
            continue
    return False


async def _click_recaptcha_solver(frame: Frame) -> bool:
    """Click 'человечек' solver button (Buster extension or native liveness button)."""
    solver_selectors = [
        # Buster extension button ('человечек' - orange person silhouette with green checkmark)
        "#solver-button",
        "button#solver-button",
        ".help-button-holder button",
        ".button-holder.help-button-holder button",
        "button.rc-button-default#solver-button",
        ".help-button-holder",
        "div.help-button-holder",
        ".button-holder.help-button-holder",
        "button[title*='Solve' i]",
        "button[title*='Buster' i]",
        "button[title*='human' i]",
        "button[aria-label*='human' i]",
        # Google reCAPTCHA native liveness challenge button (alternative person/gesture challenge)
        "#recaptcha-liveness-button",
        "button#recaptcha-liveness-button",
        ".rc-button-liveness",
        "button.rc-button-liveness",
        ".liveness-button-holder button",
        "button[title*='liveness' i]",
        "button[id*='liveness']",
        "button[aria-label*='liveness' i]",
    ]
    for sel in solver_selectors:
        try:
            s_btn = frame.locator(sel).first
            if await s_btn.is_visible(timeout=500):
                box = None
                try:
                    box = await s_btn.bounding_box()
                except Exception:
                    pass
                if box is None or (isinstance(box, dict) and box.get("width", 0) > 5) or not isinstance(box, dict):
                    try:
                        await s_btn.scroll_into_view_if_needed(timeout=1000)
                        await s_btn.click(timeout=1500)
                    except Exception:
                        await s_btn.evaluate("el => el.click()")
                    LOGGER.info(f"Clicked 'человечек' solver button via {sel}.")
                    return True
        except Exception:
            continue

    # Dynamic fallback: find any visible button in the toolbar that isn't reload/audio/verify
    try:
        all_buttons = await frame.locator(
            ".rc-buttons button, .rc-controls button, .button-holder button, .rc-footer button"
        ).all()
        for btn in all_buttons:
            if await btn.is_visible():
                b_id = (await btn.get_attribute("id") or "").lower()
                b_cls = (await btn.get_attribute("class") or "").lower()
                if any(skip in b_id for skip in ["reload", "audio", "image", "undo", "verify"]):
                    continue
                if any(skip in b_cls for skip in ["rc-button-reload", "rc-button-audio", "rc-button-image", "rc-button-undo", "rc-button-default"]):
                    continue
                b_text = (await btn.inner_text()).strip().lower()
                if b_text in ["verify", "skip", "подтвердить", "пропустить", "далее", "next"]:
                    continue

                LOGGER.info(f"Clicked 'человечек' via dynamic toolbar button fallback (id='{b_id}', class='{b_cls}').")
                try:
                    await btn.scroll_into_view_if_needed(timeout=1000)
                    await btn.click(timeout=1500)
                except Exception:
                    await btn.evaluate("el => el.click()")
                return True
    except Exception as exc:
        LOGGER.debug(f"Dynamic footer solver button search error: {exc}")

    return False


async def solve_recaptcha_challenge(page: Page, max_attempts: int = 3) -> Tuple[bool, str]:
    """
    Automated solver for Google reCAPTCHA v2 with robust in-dialog retry loop:
    Loop up to max_attempts:
      1. Check if challenge resolved or rate-limited (doscaptcha).
      2. Click Reload ('↺') button inside challenge frame to get fresh challenge.
      3. Wait 1.8s to check if challenge resolves or disappears.
      4. If still visible: click 'человечек' solver button (Buster or native liveness).
      5. Wait up to 10 seconds for resolution (polling is_recaptcha_solved).
      6. If speech-to-text failed or challenge persisted: loop to next attempt (↺ + человечек).
    Returns: (is_solved, detail_message)
    """
    if await is_recaptcha_solved(page):
        return True, "already_solved"

    for attempt in range(1, max_attempts + 1):
        if attempt > 1:
            if not await is_recaptcha_challenge_visible(page):
                return True, "cleared_via_solver"

        frame = await find_recaptcha_challenge_frame(page)
        if not frame:
            if not await is_recaptcha_challenge_visible(page):
                return True, "no_recaptcha_present" if attempt == 1 else "cleared_via_solver"
            await asyncio.sleep(0.5)
            frame = await find_recaptcha_challenge_frame(page)
            if not frame:
                return False, "challenge_frame_unreachable"

        # Check for Google rate-limiting (rc-doscaptcha: automated queries / Try again later)
        if await _is_recaptcha_doscaptcha(frame):
            LOGGER.warning(
                f"reCAPTCHA IP rate-limited by Google (rc-doscaptcha: automated queries) on attempt {attempt}."
            )
            return False, "ip_rate_limited_doscaptcha"

        LOGGER.info(
            f"Solving reCAPTCHA (in-dialog attempt {attempt}/{max_attempts}): "
            f"Step 1: Clicking Reload button ('↺')..."
        )
        reload_clicked = await _click_recaptcha_reload(frame)
        if not reload_clicked:
            LOGGER.warning(f"Could not click reCAPTCHA reload button on attempt {attempt}.")

        # Wait 1.8s to check if challenge closed or resolved
        await asyncio.sleep(1.8)
        if not await is_recaptcha_challenge_visible(page):
            LOGGER.info(f"reCAPTCHA challenge cleared successfully after Reload (attempt {attempt})!")
            return True, "cleared_via_reload"

        # Re-acquire active frame (reload might refresh iframe DOM)
        active_frame = await find_recaptcha_challenge_frame(page) or frame

        if await _is_recaptcha_doscaptcha(active_frame):
            LOGGER.warning("reCAPTCHA rate-limited by Google after Reload (doscaptcha).")
            return False, "ip_rate_limited_doscaptcha"

        # Step 2: Click 'человечек' (Liveness / Buster solver button)
        LOGGER.info(
            f"Solving reCAPTCHA (in-dialog attempt {attempt}/{max_attempts}): "
            f"Step 2: Clicking 'человечек' solver button..."
        )
        solver_clicked = await _click_recaptcha_solver(active_frame)
        if not solver_clicked:
            LOGGER.warning(f"Could not locate 'человечек' button on attempt {attempt}.")

        # Wait up to 10 seconds for resolution
        LOGGER.info(
            f"Awaiting reCAPTCHA resolution after clicking 'человечек' (attempt {attempt}/{max_attempts}, up to 10s)..."
        )
        for _ in range(20):  # 20 * 0.5s = 10.0s
            await asyncio.sleep(0.5)
            if await is_recaptcha_solved(page):
                LOGGER.info(f"reCAPTCHA solved successfully (anchor verified) on attempt {attempt}!")
                return True, "cleared_via_solver"
            if not await is_recaptcha_challenge_visible(page):
                LOGGER.info(f"reCAPTCHA challenge cleared successfully on attempt {attempt}!")
                return True, "cleared_via_solver"
            if await _is_recaptcha_doscaptcha(active_frame):
                LOGGER.warning("Google switched to doscaptcha (IP rate-limit) during solving.")
                return False, "ip_rate_limited_doscaptcha"

        LOGGER.warning(
            f"reCAPTCHA challenge was not cleared after attempt {attempt}/{max_attempts}."
        )
        if attempt < max_attempts:
            LOGGER.info(
                f"Retrying in-dialog solve cycle: Reload ('↺') + 'человечек' (attempt {attempt + 1}/{max_attempts})..."
            )
            await asyncio.sleep(1.0)

    LOGGER.warning(f"reCAPTCHA challenge remained active after {max_attempts} in-dialog attempts.")
    return False, "not_cleared_after_solver"

