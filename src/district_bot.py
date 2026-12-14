"""Low-latency Playwright Firefox persistent-context engine for District.in."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import logging
from pathlib import Path
import random
import re
import time
from typing import Any

from playwright.async_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, async_playwright

from src.config import BotConfig
from src.matcher import (
    MatchedShowtime,
    ShowtimeCandidate,
    match_and_rank_showtimes,
    match_date_label,
    match_movie_title,
)
from src.notifier import build_captcha_payload, build_seat_locked_payload, send_ntfy
from src.seat_scorer import (
    SINGLE_PASS_SEAT_EXTRACT_JS,
    RawSeat,
    ScreenBounds,
    SeatSelectionResult,
    select_best_seat,
)


logger = logging.getLogger("ticket_bot.engine")


_CAPTCHA_DETECT_JS = r"""
() => {
  const title = (document.title || '').toLowerCase();
  const bodyText = (document.body?.innerText || '').slice(0, 4000).toLowerCase();
  const url = (window.location.href || '').toLowerCase();

  if (title.includes('access denied') || bodyText.includes('errors.edgesuite.net') || bodyText.includes('reference #')) {
    return 'EdgeSuite / Akamai Access Denied page detected';
  }
  if (
    title.includes('just a moment') ||
    bodyText.includes('verify you are human') ||
    bodyText.includes('checking your browser') ||
    document.querySelector('#cf-challenge-running, [class*="cf-turnstile"], iframe[src*="challenges.cloudflare.com"]')
  ) {
    return 'Cloudflare / Turnstile verification detected';
  }
  if (document.querySelector('.g-recaptcha, .h-captcha, iframe[src*="recaptcha"], iframe[src*="hcaptcha"]')) {
    return 'reCAPTCHA / hCaptcha challenge detected';
  }
  if (/unusual traffic|bot verification|complete the security check|enter captcha/.test(bodyText)) {
    return 'Anti-bot verification text detected on page';
  }
  if (url.includes('/cdn-cgi/challenge')) {
    return 'Cloudflare challenge URL detected';
  }
  return null;
}
"""


_EXTRACT_DATES_JS = r"""
() => {
  const items = [];
  const seen = new Set();
  const nodes = document.querySelectorAll(
    'a[class*="cinemaDates" i], a[href*="fromdate="], [class*="movieDateText" i], [role="button"][data-date]'
  );
  nodes.forEach((el, idx) => {
    const r = el.getBoundingClientRect();
    if (r.width < 10 || r.height < 10) return;
    const text = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    const href = el.getAttribute('href') || '';
    const cls = typeof el.className === 'string' ? el.className : '';
    const key = `${text}::${href}`;
    if (seen.has(key)) return;
    seen.add(key);
    el.setAttribute('data-bot-date-idx', String(idx));
    items.push({
      dom_idx: idx,
      text,
      href,
      is_active: /active/i.test(cls) || el.getAttribute('aria-selected') === 'true',
    });
  });
  return items;
}
"""


_EXTRACT_SESSIONS_JS = r"""
() => {
  document.querySelectorAll('[data-bot-show-idx]').forEach(el => el.removeAttribute('data-bot-show-idx'));
  const candidates = [];
  let showIdx = 0;

  // Primary District structure: li[class*="movieSessions"]
  let rows = Array.from(document.querySelectorAll('li[class*="movieSessions" i]'));
  if (rows.length === 0) {
    rows = Array.from(document.querySelectorAll('li, section, div')).filter(el => {
      const txt = el.innerText || '';
      return txt.length > 15 && txt.length < 1500 && /\d{1,2}:\d{2}\s*(AM|PM)/i.test(txt) && /pvr|inox|cinepolis|ags|palazzo|mall/i.test(txt);
    });
  }

  for (const row of rows) {
    const theatreLinks = Array.from(row.querySelectorAll('a[href*="-CD"], [class*="titleFlex" i] a, [class*="details" i] a, h2, h3'));
    const namedEl = theatreLinks.find(el => (el.innerText || '').replace(/\s+/g, ' ').trim().length > 0);
    const imgAlt = row.querySelector('img[alt]')?.getAttribute('alt') || '';
    const theatreName = ((namedEl ? namedEl.innerText : '') || imgAlt || (row.innerText || '').split('\n')[0] || '')
      .replace(/\s+/g, ' ')
      .trim();

    let timeBlocks = Array.from(row.querySelectorAll('li[data-time-selection], li[class*="timeblock" i]'));
    if (timeBlocks.length === 0) {
      timeBlocks = Array.from(row.querySelectorAll('[role="button"], button, a')).filter(el =>
        /^\s*\d{1,2}:\d{2}\s*(AM|PM)/i.test((el.innerText || '').trim())
      );
    }

    for (const block of timeBlocks) {
      const rawText = (block.innerText || '').replace(/\s+/g, ' ').trim();
      const timeMatch = rawText.match(/\b(\d{1,2}:\d{2}\s*(?:AM|PM))\b/i);
      if (!timeMatch) continue;

      const timeText = timeMatch[1].toUpperCase();
      const formatText = rawText.replace(timeMatch[0], '').replace(/\s+/g, ' ').trim();
      const cls = typeof block.className === 'string' ? block.className : '';
      const style = window.getComputedStyle(block);
      const disabled =
        block.hasAttribute('disabled') ||
        block.getAttribute('aria-disabled') === 'true' ||
        /disable|sold|unavailable|housefull/i.test(cls) ||
        style.pointerEvents === 'none' ||
        style.cursor === 'not-allowed';

      block.setAttribute('data-bot-show-idx', String(showIdx));
      candidates.push({
        dom_index: showIdx,
        theatre_name: theatreName,
        time_text: timeText,
        format_text: formatText,
        status_text: rawText,
        is_available: !disabled,
        href: block.getAttribute('href') || null,
      });
      showIdx++;
    }
  }
  return candidates;
}
"""


_DETECT_LOGIN_STATE_JS = r"""
() => {
  const loginButtons = Array.from(document.querySelectorAll('button, a')).filter(el => {
    const txt = (el.innerText || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const r = el.getBoundingClientRect();
    return (txt === 'login' || txt === 'log in' || txt === 'sign in') && r.width > 20 && r.height > 15;
  });
  const hasLoginBtn = loginButtons.length > 0;
  const hasLoginModal = /log\s*in\s*or\s*sign\s*up/i.test(document.body?.innerText || '');
  const lsKeys = Object.keys(localStorage || {});
  const hasAuthStorage = lsKeys.some(k => /token|auth|user|session|profile|phone|zomato/i.test(k) && (localStorage.getItem(k) || '').length > 4);
  return {
    logged_in: !hasLoginBtn && !hasLoginModal,
    has_login_button: hasLoginBtn,
    has_login_modal: hasLoginModal,
    has_auth_storage: hasAuthStorage,
  };
}
"""


@dataclass(slots=True)
class BookingLockResult:
    """Outcome summary returned when a seat is locked or the bot stops."""

    success: bool
    reason: str
    movie: str = ""
    theatre: str = ""
    date_label: str = ""
    showtime: str = ""
    format_label: str = ""
    seat_label: str = ""
    tier_label: str = ""
    checkout_url: str = ""
    screenshot_path: str | None = None
    dry_run: bool = False


async def _launch_firefox_context(playwright: Any, cfg: BotConfig, *, headless_override: bool | None = None) -> BrowserContext:
    profile_path = cfg.resolve_path(cfg.browser.profile_dir)
    profile_path.mkdir(parents=True, exist_ok=True)
    headless = cfg.browser.headless if headless_override is None else headless_override

    logger.info("Launching Firefox persistent context (profile=%s, headless=%s)", profile_path, headless)
    context = await playwright.firefox.launch_persistent_context(
        user_data_dir=str(profile_path),
        headless=headless,
        slow_mo=cfg.browser.slow_mo_ms,
        viewport={"width": cfg.browser.viewport_width, "height": cfg.browser.viewport_height},
        locale="en-IN",
        timezone_id="Asia/Kolkata",
    )
    return context


async def _get_primary_page(context: BrowserContext, cfg: BotConfig) -> Page:
    page = context.pages[0] if context.pages else await context.new_page()
    page.set_default_navigation_timeout(cfg.polling.navigation_timeout_ms)
    page.set_default_timeout(cfg.polling.action_timeout_ms)
    return page


async def _save_screenshot(page: Page, cfg: BotConfig, tag: str) -> str | None:
    if not cfg.safety.save_screenshots:
        return None
    shot_dir = cfg.resolve_path(cfg.safety.screenshot_dir)
    shot_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = shot_dir / f"{cfg.mode}_{tag}_{ts}.png"
    try:
        await page.screenshot(path=str(path), full_page=False)
        logger.info("Saved screenshot: %s", path)
        return str(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to capture screenshot %s: %s", path, exc)
        return None


async def detect_captcha_or_block(page: Page) -> str | None:
    """Return challenge description if a CAPTCHA/anti-bot page is active, else None."""
    try:
        return await page.evaluate(_CAPTCHA_DETECT_JS)
    except Exception:  # noqa: BLE001
        return None


async def _handle_captcha_if_present(page: Page, cfg: BotConfig) -> bool:
    """Detect CAPTCHA/anti-bot block, notify via ntfy, and pause for manual resolution.

    Never attempts to solve, click through, or bypass any challenge.
    """
    reason = await detect_captcha_or_block(page)
    if not reason:
        return False

    logger.warning("CAPTCHA / anti-bot pause triggered: %s (url=%s)", reason, page.url)
    await _save_screenshot(page, cfg, "captcha")
    if cfg.notifications.notify_on_captcha:
        await send_ntfy(
            build_captcha_payload(
                cfg.notifications,
                reason=reason,
                page_url=page.url,
                mode=cfg.mode,
            )
        )

    if cfg.browser.headless:
        raise RuntimeError(
            f"CAPTCHA / verification detected in headless mode ({reason}). "
            "Re-run without --headless to resolve manually in Firefox."
        )

    logger.info("Waiting for manual resolution in Firefox window...")
    while True:
        await asyncio.sleep(3.0)
        still_blocked = await detect_captcha_or_block(page)
        if not still_blocked:
            logger.info("Verification cleared; resuming monitoring.")
            return True


async def check_login_status(page: Page) -> dict[str, Any]:
    """Inspect current page DOM/storage for active District authentication."""
    try:
        return await page.evaluate(_DETECT_LOGIN_STATE_JS)
    except Exception:  # noqa: BLE001
        return {"logged_in": False, "has_login_button": True, "has_login_modal": False, "has_auth_storage": False}


async def run_login_flow(cfg: BotConfig) -> bool:
    """Open District.in in persistent Firefox profile, wait for manual OTP login, and verify persistence."""
    profile_path = cfg.resolve_path(cfg.browser.profile_dir)
    async with async_playwright() as p:
        context = await _launch_firefox_context(p, cfg, headless_override=False)
        try:
            page = await _get_primary_page(context, cfg)
            await page.goto(f"{cfg.browser.base_url.rstrip('/')}/movies/", wait_until="domcontentloaded")
            await page.wait_for_timeout(1500)
            await _handle_captcha_if_present(page, cfg)

            initial_state = await check_login_status(page)
            if initial_state.get("logged_in"):
                print("\n[OK] Active District session already present in persistent profile:", profile_path)
            else:
                print(
                    "\nFirefox has opened District.in using isolated profile:\n"
                    f"  {profile_path}\n\n"
                    "1. Click 'Login' in Firefox and sign in with your phone number + OTP.\n"
                    "2. Confirm your profile icon / logged-in state appears in the top bar.\n"
                )

            await asyncio.to_thread(input, "Press ENTER here once logged in to verify session persistence... ")

            await page.reload(wait_until="domcontentloaded")
            await page.wait_for_timeout(1500)
            state_after_reload = await check_login_status(page)
            cookies = await context.cookies()
            logger.info("Reload login state=%s (cookies=%d)", state_after_reload, len(cookies))
        finally:
            await context.close()

        # Re-open context briefly to verify session truly persisted on disk in ./ff_profile
        verify_context = await _launch_firefox_context(p, cfg, headless_override=True)
        try:
            verify_page = await _get_primary_page(verify_context, cfg)
            await verify_page.goto(f"{cfg.browser.base_url.rstrip('/')}/movies/", wait_until="domcontentloaded")
            await verify_page.wait_for_timeout(2000)
            persisted_state = await check_login_status(verify_page)
            cookies_after = await verify_context.cookies()
        finally:
            await verify_context.close()

    if persisted_state.get("logged_in"):
        print(f"\n[VERIFIED] Session persisted cleanly in {profile_path} ({len(cookies_after)} cookies).")
        return True

    print(
        "\n[WARNING] 'Login' button still visible after restarting Firefox profile.\n"
        "If you did not complete OTP login yet, run '--login' again."
    )
    return False


async def _discover_movie_url(page: Page, cfg: BotConfig) -> str | None:
    """Resolve the Chennai movie URL from direct config or District's movies homepage."""
    city_slug = re.sub(r"[^a-z0-9]+", "-", cfg.target.city.lower()).strip("-")
    if cfg.target.direct_movie_url:
        return cfg.target.direct_movie_url

    movies_home = f"{cfg.browser.base_url.rstrip('/')}/movies/"
    await page.goto(movies_home, wait_until="domcontentloaded")
    await page.wait_for_timeout(1200)
    await _handle_captcha_if_present(page, cfg)

    links: list[dict[str, str]] = await page.evaluate(
        """() => Array.from(document.querySelectorAll('a[href*="/movies/"]')).map(a => ({
            text: (a.innerText || '').replace(/\\s+/g, ' ').trim(),
            href: a.getAttribute('href') || ''
        }))"""
    )
    for item in links:
        href = item["href"]
        if "-MV" not in href:
            continue
        if match_movie_title(item["text"], cfg.target) or match_movie_title(href.replace("-", " "), cfg.target):
            full = href if href.startswith("http") else f"{cfg.browser.base_url.rstrip('/')}{href}"
            # Rewrite generic movie URL to city-scoped Chennai URL when needed
            if f"-in-{city_slug}-" not in full and "-movie-tickets-MV" in full:
                full = full.replace("-movie-tickets-MV", f"-movie-tickets-in-{city_slug}-MV")
            elif f"-in-{city_slug}-" not in full and "-movie-tickets-in-" in full:
                full = re.sub(r"-movie-tickets-in-[^/]+-MV", f"-movie-tickets-in-{city_slug}-MV", full)
            logger.info("Discovered movie URL: %s", full)
            return full
    return None


async def _ensure_target_date_selected(page: Page, cfg: BotConfig) -> tuple[bool, str]:
    """Verify target date pill exists and select it with zero artificial delay.

    Returns ``(date_open, matched_label)``.
    """
    try:
        await page.wait_for_selector(
            'a[class*="cinemaDates" i], a[href*="fromdate="], [class*="movieDateText" i]',
            timeout=8000,
        )
    except PlaywrightTimeoutError:
        return False, ""

    date_pills: list[dict[str, Any]] = await page.evaluate(_EXTRACT_DATES_JS)
    matched: dict[str, Any] | None = None
    for pill in date_pills:
        if match_date_label(pill["text"], cfg.target.target_date, cfg.target.target_month_hint) or (
            pill["href"] and match_date_label(pill["href"], cfg.target.target_date, cfg.target.target_month_hint)
        ):
            matched = pill
            break

    if matched is None:
        available_labels = [p["text"] for p in date_pills]
        logger.info("Target date %r not open yet. Currently visible dates: %s", cfg.target.target_date, available_labels)
        return False, ""

    if not matched["is_active"]:
        href = matched.get("href") or ""
        if href and "fromdate=" in href and href not in page.url:
            target_url = href if href.startswith("http") else f"{cfg.browser.base_url.rstrip('/')}{href}"
            logger.info("Switching immediately to target date %r -> %s", matched["text"], target_url)
            await page.goto(target_url, wait_until="domcontentloaded")
        else:
            logger.info("Clicking target date pill %r", matched["text"])
            await page.locator(f'[data-bot-date-idx="{matched["dom_idx"]}"]').first.click()
        await page.wait_for_selector('li[class*="movieSessions" i], [data-time-selection]', timeout=10000)

    return True, matched["text"]


async def _find_matching_showtimes(page: Page, cfg: BotConfig) -> list[MatchedShowtime]:
    """Extract all showtimes in one DOM pass and run strict theatre/format/window ranking."""
    try:
        await page.wait_for_selector('li[class*="movieSessions" i], [data-time-selection]', timeout=8000)
    except PlaywrightTimeoutError:
        return []

    raw_list: list[dict[str, Any]] = await page.evaluate(_EXTRACT_SESSIONS_JS)
    candidates = [
        ShowtimeCandidate(
            time_text=item["time_text"],
            format_text=item["format_text"],
            theatre_name=item["theatre_name"],
            status_text=item["status_text"],
            is_available=bool(item["is_available"]),
            dom_index=int(item["dom_index"]),
            href=item.get("href"),
        )
        for item in raw_list
    ]
    return match_and_rank_showtimes(candidates, cfg.target)


async def _handle_optional_seat_count_prompt(page: Page, seat_count: int) -> None:
    """Handle optional seat-quantity modal if District prompts before showing the seat grid."""
    try:
        has_modal = await page.evaluate(
            """() => /how many seats|select seats/i.test(document.body?.innerText || '') && !document.querySelector('span.available[role="button"], [aria-label*="seat" i]')"""
        )
        if not has_modal:
            return
        num_btn = page.locator(f'button:text-is("{seat_count}"), [role="button"]:text-is("{seat_count}")').first
        if await num_btn.count() > 0:
            await num_btn.click()
        proceed = page.locator('button:has-text("Select Seats"), button:has-text("Proceed"), button:has-text("Continue")').first
        if await proceed.count() > 0:
            await proceed.click()
    except Exception:  # noqa: BLE001
        return


async def _extract_and_score_seats(page: Page, cfg: BotConfig) -> SeatSelectionResult:
    """Run one single page.evaluate() DOM pass and score seats in Python."""
    await page.wait_for_function(
        """() => Boolean(
            document.querySelector('span.available[role="button"], span[id="available-seat"], [aria-label*="seat" i]') ||
            /how many seats/i.test(document.body?.innerText || '')
        )""",
        timeout=15000,
    )
    await _handle_optional_seat_count_prompt(page, cfg.target.seat_count)
    await page.wait_for_selector(
        'span.available[role="button"], span[id="available-seat"], [aria-label*="seat" i]',
        timeout=15000,
    )

    t0 = time.perf_counter()
    snapshot: dict[str, Any] = await page.evaluate(SINGLE_PASS_SEAT_EXTRACT_JS)
    dom_ms = (time.perf_counter() - t0) * 1000.0

    raw_seats = [
        RawSeat(
            dom_id=s["dom_id"],
            label=s["label"],
            x=float(s["x"]),
            y=float(s["y"]),
            width=float(s["width"]),
            height=float(s["height"]),
            is_available=bool(s["is_available"]),
            row_label=str(s.get("row_label") or ""),
            tier_label=str(s.get("tier_label") or ""),
            semantic_attrs=str(s.get("semantic_attrs") or ""),
        )
        for s in snapshot.get("seats", [])
    ]

    raw_screen = snapshot.get("screen")
    screen = (
        ScreenBounds(
            x=float(raw_screen["x"]),
            y=float(raw_screen["y"]),
            width=float(raw_screen["width"]),
            height=float(raw_screen["height"]),
            position=str(raw_screen.get("position") or "top"),
        )
        if raw_screen
        else None
    )

    t1 = time.perf_counter()
    result = select_best_seat(raw_seats, cfg.seat_selection, screen=screen)
    score_ms = (time.perf_counter() - t1) * 1000.0
    logger.info(
        "Single-pass seat scan complete in %.2fms (DOM %.2fms + score %.2fms) | "
        "total=%d avail=%d excluded_tier=%d excluded_wall=%d screen=%s",
        dom_ms + score_ms,
        dom_ms,
        score_ms,
        result.total_seats_seen,
        result.available_seats_seen,
        result.excluded_tier_count,
        result.excluded_wall_count,
        result.screen_position,
    )
    return result


async def _proceed_to_checkout_stop(page: Page, cfg: BotConfig) -> tuple[bool, str]:
    """Click Proceed and advance past non-payment modals until Checkout/Payment loads.

    HARD SAFETY RULE: Never click any payment/UPI/card submit button.
    Returns ``(reached_checkout, status_note)``.
    """
    if not cfg.safety.stop_at_checkout:
        raise RuntimeError("Safety invariant violated: stop_at_checkout must be True.")

    proceed_loc = page.locator('button:has-text("Proceed"), button:has-text("Book"), button:has-text("Continue")').first
    await proceed_loc.wait_for(state="visible", timeout=5000)
    await proceed_loc.click()

    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        await _handle_captcha_if_present(page, cfg)
        state: dict[str, Any] = await page.evaluate(
            """() => {
                const url = window.location.href || '';
                const text = (document.body?.innerText || '').toLowerCase();
                const hasLoginModal = /log\\s*in\\s*or\\s*sign\\s*up|send otp via/i.test(text);
                const isCheckoutUrl = /checkout|payment|order|summary|review/i.test(url);
                const hasCheckoutUi = /order summary|payment options|upi|debit|credit card|pay ₹|complete booking|time left|minutes? remaining/i.test(text);
                const acceptOrSkip = Array.from(document.querySelectorAll('button')).find(b => {
                    const t = (b.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                    if (/pay|upi|card|wallet|netbanking|confirm payment|place order/.test(t)) return false;
                    return /^(accept|i agree|agree|skip|no thanks|skip & continue|proceed to pay)$/.test(t);
                });
                if (acceptOrSkip) {
                    acceptOrSkip.setAttribute('data-bot-safe-next', '1');
                }
                return {
                    url,
                    hasLoginModal,
                    isCheckout: isCheckoutUrl || hasCheckoutUi,
                    hasSafeNext: Boolean(acceptOrSkip),
                    safeNextText: acceptOrSkip ? (acceptOrSkip.innerText || '').trim() : ''
                };
            }"""
        )
        if state["hasLoginModal"]:
            return False, "District requested OTP login at Proceed (run --login to refresh ./ff_profile)."
        if state["isCheckout"] and not state["hasSafeNext"]:
            return True, "Seat locked at checkout/payment screen."
        if state["hasSafeNext"]:
            btn_text = state["safeNextText"]
            # Notice: only advance past Terms/F&B upsell if NOT already on final payment page
            if not re.search(r"pay|upi|card|wallet|netbanking", btn_text, re.IGNORECASE):
                logger.info("Advancing past intermediate modal button: %r", btn_text)
                await page.locator('[data-bot-safe-next="1"]').first.click()
                await asyncio.sleep(0.25)
                continue
        if state["isCheckout"]:
            return True, "Seat locked at checkout/payment screen."
        await asyncio.sleep(0.15)

    return False, f"Timed out waiting for checkout confirmation (current url={page.url})."


async def run_booking_loop(
    cfg: BotConfig,
    *,
    dry_run: bool = False,
    once: bool = False,
    wait_on_lock: bool = True,
) -> BookingLockResult:
    """Monitor District.in and lock the best single seat with zero post-detection delay."""
    async with async_playwright() as p:
        context = await _launch_firefox_context(p, cfg)
        try:
            page = await _get_primary_page(context, cfg)
            movie_url = await _discover_movie_url(page, cfg)
            if not movie_url:
                return BookingLockResult(success=False, reason="Could not resolve target movie URL on District.in.")

            attempt = 0
            max_attempts = 1 if once else cfg.polling.max_attempts

            while True:
                attempt += 1
                cycle_t0 = time.perf_counter()
                logger.info("[%s] Poll attempt #%d -> %s", cfg.mode.upper(), attempt, movie_url)

                resp = await page.goto(movie_url, wait_until="domcontentloaded")
                if resp and resp.status == 404 and cfg.target.direct_movie_url:
                    logger.warning("Direct movie URL returned 404; attempting dynamic discovery...")
                    cfg_copy_url = await _discover_movie_url(page, cfg)
                    if cfg_copy_url and cfg_copy_url != movie_url:
                        movie_url = cfg_copy_url
                        await page.goto(movie_url, wait_until="domcontentloaded")

                await _handle_captcha_if_present(page, cfg)

                page_title = await page.title()
                h1_text = await page.evaluate(
                    "() => (document.querySelector('h1')?.innerText || document.title || '').trim()"
                )
                if h1_text and not match_movie_title(h1_text, cfg.target) and "district" not in h1_text.lower():
                    logger.warning("Movie heading %r did not match target %s", h1_text, cfg.target.movie_names)

                date_open, date_label = await _ensure_target_date_selected(page, cfg)
                if date_open:
                    ranked_shows = await _find_matching_showtimes(page, cfg)
                    if ranked_shows:
                        best_show = ranked_shows[0]
                        cand = best_show.candidate
                        detect_ms = (time.perf_counter() - cycle_t0) * 1000.0
                        logger.info(
                            "MATCH FOUND in %.1fms! Theatre=%r | Date=%r | Time=%r (delta=%dm) | Format=%r",
                            detect_ms,
                            cand.theatre_name,
                            date_label,
                            cand.time_text,
                            best_show.delta_minutes,
                            cand.format_text,
                        )
                        # ZERO artificial sleep once showtime is detected!
                        await page.locator(f'[data-bot-show-idx="{cand.dom_index}"]').first.click()
                        await _handle_captcha_if_present(page, cfg)

                        seat_res = await _extract_and_score_seats(page, cfg)
                        if seat_res.winner is None:
                            reason = (
                                f"Showtime {cand.time_text} matched, but no acceptable seats remain "
                                f"(avail={seat_res.available_seats_seen}, excluded_tier={seat_res.excluded_tier_count}, "
                                f"excluded_wall={seat_res.excluded_wall_count})."
                            )
                            logger.warning(reason)
                            shot = await _save_screenshot(page, cfg, "no_acceptable_seat")
                            return BookingLockResult(
                                success=False,
                                reason=reason,
                                movie=h1_text or cfg.target.movie_names[0],
                                theatre=cand.theatre_name,
                                date_label=date_label,
                                showtime=cand.time_text,
                                format_label=cand.format_text or (cfg.target.format_strict or ""),
                                screenshot_path=shot,
                                dry_run=dry_run,
                            )

                        winner = seat_res.winner
                        logger.info(
                            "WINNING SEAT: %s | Tier=%s | Zone=%s (tier %d) | row_ratio=%.3f | col_ratio=%.3f | score=%.2f",
                            winner.seat.label,
                            winner.seat.tier_label or "STANDARD",
                            winner.zone_name,
                            winner.priority_tier,
                            winner.row_ratio,
                            winner.col_ratio,
                            winner.score,
                        )

                        seat_loc = page.locator(f'[data-bot-seat-id="{winner.seat.dom_id}"]').first
                        await seat_loc.scroll_into_view_if_needed()
                        await seat_loc.click()

                        if dry_run:
                            shot = await _save_screenshot(page, cfg, "dry_run_seat")
                            logger.info("DRY RUN complete: seat %s selected; stopping before Proceed/checkout.", winner.seat.label)
                            return BookingLockResult(
                                success=True,
                                reason="Dry run selected best seat without holding at checkout.",
                                movie=h1_text or cfg.target.movie_names[0],
                                theatre=cand.theatre_name,
                                date_label=date_label,
                                showtime=cand.time_text,
                                format_label=cand.format_text or (cfg.target.format_strict or ""),
                                seat_label=winner.seat.label,
                                tier_label=winner.seat.tier_label,
                                checkout_url=page.url,
                                screenshot_path=shot,
                                dry_run=True,
                            )

                        locked, checkout_note = await _proceed_to_checkout_stop(page, cfg)
                        shot = await _save_screenshot(page, cfg, "checkout_locked" if locked else "checkout_issue")
                        checkout_url = page.url

                        if locked:
                            payload = build_seat_locked_payload(
                                cfg.notifications,
                                movie=h1_text or cfg.target.movie_names[0],
                                theatre=cand.theatre_name,
                                showtime=cand.time_text,
                                seat_label=winner.seat.label,
                                tier_label=winner.seat.tier_label,
                                date_label=date_label,
                                format_label=cand.format_text or (cfg.target.format_strict or ""),
                                checkout_url=checkout_url,
                            )
                            await send_ntfy(payload)
                            logger.info("HARD STOP AT CHECKOUT (payment NOT submitted). %s", checkout_note)
                            if wait_on_lock and not cfg.browser.headless:
                                print(
                                    "\n" + "=" * 72 + "\n"
                                    f"SEAT LOCKED AT CHECKOUT: {winner.seat.label} ({cand.time_text})\n"
                                    f"Theatre: {cand.theatre_name}\n"
                                    f"Checkout URL: {checkout_url}\n"
                                    "Complete payment manually in Firefox or District app on your phone.\n"
                                    + "=" * 72
                                )
                                try:
                                    await asyncio.to_thread(input, "Press ENTER when finished to close Firefox... ")
                                except EOFError:
                                    pass

                            return BookingLockResult(
                                success=True,
                                reason=checkout_note,
                                movie=h1_text or cfg.target.movie_names[0],
                                theatre=cand.theatre_name,
                                date_label=date_label,
                                showtime=cand.time_text,
                                format_label=cand.format_text or (cfg.target.format_strict or ""),
                                seat_label=winner.seat.label,
                                tier_label=winner.seat.tier_label,
                                checkout_url=checkout_url,
                                screenshot_path=shot,
                                dry_run=False,
                            )

                        # Proceed triggered login modal or unexpected prompt
                        await send_ntfy(
                            build_captcha_payload(
                                cfg.notifications,
                                reason=checkout_note,
                                page_url=checkout_url,
                                mode=cfg.mode,
                            )
                        )
                        return BookingLockResult(
                            success=False,
                            reason=checkout_note,
                            movie=h1_text or cfg.target.movie_names[0],
                            theatre=cand.theatre_name,
                            date_label=date_label,
                            showtime=cand.time_text,
                            format_label=cand.format_text or (cfg.target.format_strict or ""),
                            seat_label=winner.seat.label,
                            tier_label=winner.seat.tier_label,
                            checkout_url=checkout_url,
                            screenshot_path=shot,
                            dry_run=False,
                        )

                    logger.info(
                        "Date %r open, but no available %s show at PVR Palazzo within window around %s.",
                        date_label,
                        cfg.target.format_strict or "ANY",
                        cfg.target.preferred_time,
                    )

                if max_attempts is not None and attempt >= max_attempts:
                    return BookingLockResult(
                        success=False,
                        reason=f"Stopped after {attempt} polling attempt(s) without matching showtime.",
                    )

                sleep_s = random.uniform(cfg.polling.min_interval_seconds, cfg.polling.max_interval_seconds)
                logger.info("Sleeping %.2fs (jitter %.1f-%.1fs) before next poll...", sleep_s, cfg.polling.min_interval_seconds, cfg.polling.max_interval_seconds)
                await asyncio.sleep(sleep_s)
        finally:
            await context.close()
