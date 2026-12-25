"""Multi-movie read-only seat sweep engine with shared budgets and block backoff.

Hard invariants:
- Strictly read-only: never selects a seat, clicks Proceed, books, pays, or bypasses CAPTCHAs.
- Uses a separate Firefox profile folder (``ff_profile_multi``) from the single-movie bot.
- Enforces hard shared rolling 1-hour caps persisted in ``catalog.db`` BEFORE every load:
  ``MAX_SEAT_READS_PER_HOUR = 36`` and ``MAX_TOTAL_PAGE_LOADS_PER_HOUR = 60``.
- On ANY CAPTCHA / 403 / 429 block: alerts once, marks the run ``BLOCKED`` (never archives),
  persists escalating global backoff (30m -> 2h -> 6h) in ``catalog.db``, and runs at half
  speed for 24h after the pause expires.
- Never opens archived run databases during scanning and never mixes two runs' data.
- Leaves existing Palazzo-only ``filter_and_prioritize_palazzo_shows`` and
  ``run_palazzo_seat_sweep`` completely untouched.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
import logging
from pathlib import Path
import random
import re
import time
from typing import Any
from urllib.parse import urljoin

from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError, async_playwright

from src.config import BotConfig, NotificationConfig, is_district_https_url
from src.district_bot import (
    MAX_BROWSER_RELAUNCH_ATTEMPTS,
    _EXTRACT_DATES_JS,
    _EXTRACT_SESSIONS_JS,
    _get_primary_page,
    _launch_firefox_context,
    _save_screenshot,
    compute_backoff_delay_seconds,
    is_browser_closed_error,
)
from src.matcher import normalize_text, parse_time_to_minutes
from src.notifier import (
    NtfyPayload,
    build_captcha_payload,
    build_status_payload,
    send_all_notifications,
    send_ntfy,
)
from src.pattern_tracker import (
    IST,
    _CaptchaBlockError,
    _activate_date_pill,
    _check_page_block_or_transient,
    _dedupe_format_label,
    extract_iso_date_from_text_or_href,
)
from src.run_catalog import (
    BLOCK_BACKOFF_SEQUENCE_MS,
    DEFAULT_CATALOG_PATH,
    DEFAULT_HEARTBEAT_TIMEOUT_MS,
    HALF_SPEED_DURATION_MS,
    HEALTH_INTERRUPTED,
    HEALTH_SCANNING,
    USER_CHOICE_ACTIVE,
    GlobalBlockState,
    RunCatalog,
    RunRecord,
)
from src.scan_planner import (
    HOUR_MS,
    MAX_SEAT_READS_PER_HOUR,
    MAX_TOTAL_PAGE_LOADS_PER_HOUR,
    MOVIE_PAGE_LOADS_PER_HOUR_EACH,
    PlannedShow,
    ScanModeSpec,
    plan_scans,
    resolve_scan_mode,
)
from src.seat_timeline import (
    PRIME_REOPEN_COOLDOWN_MS,
    RELAY_DEFAULT_INTERVAL_SECONDS,
    STATE_OPEN,
    SeatTimelineStore,
    _parse_show_start_ms,
    _read_seat_map_by_click_readonly,
    _read_seat_map_readonly,
    build_show_key,
    is_show_past,
    send_timeline_relay_if_eligible,
)
from src.watchlist import FORMAT_NOT_SHOWN, FollowRule, WatchlistEntry, WatchlistWatcher


logger = logging.getLogger("ticket_bot.multi_sweep")

MULTI_FIREFOX_PROFILE_DIR = "ff_profile_multi"
CRASH_ALERT_COOLDOWN_MS = 30 * 60_000
DEFAULT_MOVIE_REFRESH_INTERVAL_MS = int(round(HOUR_MS / MOVIE_PAGE_LOADS_PER_HOUR_EACH))  # 20 min
_WEEKDAY_ABBR = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_DATE_PILL_SELECTOR = (
    'button[aria-selected], [role="tab"], [role="button"][aria-label*="date" i], '
    'a[href*="date="], div[class*="date" i]'
)
_SEAT_ID_TAIL_RE = re.compile(r"(\d+)$")

_STYLE_PRIORITY: dict[str, str] = {
    "silent": "default",
    "ring": "high",
}

MovieLoaderFn = Callable[[WatchlistEntry, int], Awaitable[tuple[str, list[dict[str, Any]]]]]
SeatReaderFn = Callable[[WatchlistEntry, Mapping[str, Any], str, int], Awaitable[tuple[list[dict[str, Any]], str]]]
ClickReaderFn = Callable[[WatchlistEntry, Mapping[str, Any], int], Awaitable[tuple[list[dict[str, Any]], str, str]]]
AlertSenderFn = Callable[[NtfyPayload], Awaitable[bool]]
BlockAlertFn = Callable[[str, str, int], Awaitable[bool]]
CrashAlertFn = Callable[[str, int], Awaitable[bool]]
RelaySenderFn = Callable[..., Awaitable[bool]]


@dataclass(frozen=True)
class MultiStepResult:
    """Result returned by one scheduling step of :class:`MultiSweepRunner`."""

    status: str  # "OK" | "IDLE" | "BACKOFF" | "BUDGET_CAP" | "BLOCKED_PAUSE" | "BLOCKED" | "CRASH" | "ERROR"
    reason: str = ""
    movie_pages_loaded: int = 0
    seat_reads_attempted: int = 0
    snapshots_written: int = 0
    alerts_sent: int = 0
    relays_sent: int = 0
    half_speed: bool = False
    next_wake_ms: int | None = None
    archive_suggestions: tuple[str, ...] = field(default_factory=tuple)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _clean_space(value: Any) -> str:
    return " ".join(str(value or "").split()).strip()


def _normalize_format(fmt: str) -> str:
    return normalize_text(_dedupe_format_label(fmt) or fmt)


def _normalize_theatre(name: str) -> str:
    return normalize_text(name)


def _hhmm_to_minutes(hhmm: str) -> int:
    hh, mm = hhmm.split(":", 1)
    return int(hh) * 60 + int(mm)


def _session_format_label(session: Mapping[str, Any]) -> str:
    return _dedupe_format_label(str(session.get("format_text") or "")) or FORMAT_NOT_SHOWN


def _follow_matches(show: Mapping[str, Any], rule: FollowRule) -> bool:
    """True when every filled field of ``rule`` matches; empty fields mean "any"."""
    if rule.theatres:
        theatre_norm = _normalize_theatre(str(show.get("theatre_name") or ""))
        if not theatre_norm or theatre_norm not in {_normalize_theatre(t) for t in rule.theatres}:
            return False

    if rule.formats:
        fmt_raw = str(show.get("format_label") or show.get("format_text") or "") or FORMAT_NOT_SHOWN
        if _normalize_format(fmt_raw) not in {_normalize_format(f) for f in rule.formats}:
            return False

    if rule.dates or rule.weekdays:
        show_date_str = _clean_space(show.get("show_date"))
        try:
            parsed_date = date.fromisoformat(show_date_str)
        except ValueError:
            return False
        if not (show_date_str in rule.dates or _WEEKDAY_ABBR[parsed_date.weekday()] in rule.weekdays):
            return False

    if rule.time_range:
        show_min = parse_time_to_minutes(_clean_space(show.get("show_time") or show.get("time_text")))
        if show_min is None:
            return False
        if not (_hhmm_to_minutes(rule.time_range["start"]) <= show_min <= _hhmm_to_minutes(rule.time_range["end"])):
            return False

    return True


def matches_watchlist_entry(
    show: Mapping[str, Any],
    entry: WatchlistEntry,
) -> bool:
    """The one shared rule for "is this show tracked?".

    Not in ``skips`` AND (in ``picks`` OR any follow rule matches). Matching is exact
    (normalized, never substring).
    """
    show_key = str(show.get("show_key") or "")
    if show_key and show_key in entry.skips:
        return False
    if show_key and show_key in entry.picks:
        return True
    return any(_follow_matches(show, rule) for rule in entry.follows)


@dataclass
class MovieListing:
    """Every show read from one movie page, before any watchlist filtering."""

    title: str
    shows: list[dict[str, Any]] = field(default_factory=list)
    read_dates: set[str] = field(default_factory=set)
    unread_dates: set[str] = field(default_factory=set)
    all_visible_known: bool = True  # False when no date pills or no shows could be seen


class DatesUnreadableError(RuntimeError):
    """No visible date could be read."""

    def __init__(self, listing: MovieListing) -> None:
        super().__init__("Could not read any date on the movie page.")
        self.partial_listing = listing


class DateLoadUnavailable(RuntimeError):
    """The hourly budget has no room for a date's fallback page load."""


class DateGotoGate:
    """Pace, reserve and record the ``page.goto`` fallback of a date change."""

    def __init__(
        self,
        catalog: RunCatalog,
        *,
        note: str,
        pace: Callable[[], Awaitable[int]],
        done: Callable[[], None] | None = None,
    ) -> None:
        self._catalog = catalog
        self._note = note
        self._pace = pace
        self._done = done
        self._load_id: int | None = None

    async def __call__(self) -> None:
        load_ms = await self._pace()
        seat_cap, total_cap, _scale, _half = _effective_caps(self._catalog.get_global_block_state(), load_ms)
        self._load_id = self._catalog.reserve_page_load(
            None,
            kind="movie_page",
            now_ms=load_ms,
            max_seat_reads_per_hour=seat_cap,
            max_total_loads_per_hour=total_cap,
            note=self._note,
        )
        if self._load_id is None:
            raise DateLoadUnavailable("Hourly page-load budget reached before a date page load.")

    def finish(self, outcome: str, status_code: int | None = None, note: str | None = None) -> None:
        if self._load_id is None:
            return
        self._catalog.update_page_load_outcome(
            self._load_id, outcome=outcome, status_code=status_code, note=note
        )
        self._load_id = None
        if self._done is not None:
            self._done()


async def _date_pill_is_active(page: Page, pill: Mapping[str, Any]) -> bool:
    text, href = str(pill.get("text") or ""), str(pill.get("href") or "")
    fresh: list[dict[str, Any]] = await page.evaluate(_EXTRACT_DATES_JS)
    match = next(
        (d for d in fresh if (href and d.get("href") == href) or (text and d.get("text") == text)),
        None,
    )
    return bool(match and match.get("is_active"))


async def _open_date(
    page: Page,
    cfg: BotConfig,
    pill: Mapping[str, Any],
    date_gate: DateGotoGate | None,
) -> None:
    """Activate a date pill and record the outcome of any fallback page load."""
    try:
        await _activate_date_pill(page, cfg, pill, before_goto=date_gate)
    except _CaptchaBlockError as exc:
        if date_gate is not None:
            date_gate.finish("blocked", exc.http_status, exc.reason)
        raise
    except BaseException as exc:
        if date_gate is not None:
            date_gate.finish("failed", note=type(exc).__name__)
        raise
    if date_gate is not None:
        date_gate.finish("ok", 200)


def _session_links(sessions: Sequence[Mapping[str, Any]]) -> list[str]:
    return sorted(_clean_space(s.get("href")) for s in sessions if _clean_space(s.get("href")))


async def read_all_show_listings(
    page: Page,
    cfg: BotConfig,
    movie_url: str,
    fallback_title: str,
    *,
    date_gate: DateGotoGate | None = None,
) -> MovieListing:
    """Read-only: ALL shows on ALL visible dates, unfiltered.

    A date that cannot be confirmed lands in ``unread_dates``. Blocks and closed-browser
    errors propagate, carrying what was read so far as ``exc.partial_listing``.
    """
    if not is_district_https_url(movie_url):
        raise ValueError(f"Refusing non-District or insecure movie URL: {movie_url!r}")

    resp = await page.goto(movie_url, wait_until="domcontentloaded")
    await page.wait_for_timeout(1200)
    await _check_page_block_or_transient(page, resp.status if resp else None)

    try:
        await page.wait_for_selector(_DATE_PILL_SELECTOR, timeout=8000)
    except PlaywrightTimeoutError:
        await _check_page_block_or_transient(page)
        return MovieListing(fallback_title, all_visible_known=False)

    movie_title = _clean_space(
        await page.evaluate("() => (document.querySelector('h1')?.innerText || document.title || '').trim()")
    ) or fallback_title
    date_pills: list[dict[str, Any]] = await page.evaluate(_EXTRACT_DATES_JS)
    if not date_pills:
        return MovieListing(movie_title, all_visible_known=False)

    ref_date = datetime.now(IST).date()
    base = cfg.browser.base_url.rstrip("/")
    dated_pills = []
    for pill in date_pills:
        date_label = _clean_space(pill.get("text"))
        iso_date = extract_iso_date_from_text_or_href(
            date_label,
            _clean_space(pill.get("href")),
            reference_date=ref_date,
        ) or (date_label or ref_date.isoformat())
        dated_pills.append((iso_date, pill))

    listing = MovieListing(movie_title, unread_dates={d for d, _ in dated_pills})
    seen_keys: set[str] = set()
    previous_links: list[str] = []
    any_failed = False  # a date that could not be confirmed (not merely empty)

    for iso_date, pill in dated_pills:
        try:
            await _open_date(page, cfg, pill, date_gate)
            if not await _date_pill_is_active(page, pill):
                logger.warning("[MULTI] Date %s did not become active; keeping its old list.", iso_date)
                any_failed = True
                continue
            raw_sessions: list[dict[str, Any]] = await page.evaluate(_EXTRACT_SESSIONS_JS)
            links = _session_links(raw_sessions)
            for _poll in range(6):  # about 3s for the page to swap in this date
                if not links or links != previous_links:
                    break
                await page.wait_for_timeout(500)
                raw_sessions = await page.evaluate(_EXTRACT_SESSIONS_JS)
                links = _session_links(raw_sessions)
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, _CaptchaBlockError) or is_browser_closed_error(exc):
                exc.partial_listing = listing  # type: ignore[attr-defined]
                raise
            logger.warning("[MULTI] Could not read date %s: %s", iso_date, exc)
            any_failed = True
            continue
        if links and links == previous_links:
            logger.warning("[MULTI] Date %s still shows the previous date's shows.", iso_date)
            any_failed = True
            continue
        if not raw_sessions:
            continue
        previous_links = links

        date_label = _clean_space(pill.get("text"))
        date_href = _clean_space(pill.get("href"))
        for sess in raw_sessions:
            theatre_name = _clean_space(sess.get("theatre_name"))
            time_text = _clean_space(sess.get("time_text"))
            fmt_label = _session_format_label(sess)

            href = _clean_space(sess.get("href"))
            seat_url = ""
            if href:
                anchor_base = page.url if (page.url or "").startswith(("http://", "https://")) else f"{base}/"
                candidate_url = urljoin(anchor_base, href)
                if not is_district_https_url(candidate_url):
                    logger.warning(
                        "[MULTI] Skipping showtime %r (%s %s) with untrusted href %r.",
                        theatre_name,
                        iso_date,
                        time_text,
                        href,
                    )
                    continue
                seat_url = candidate_url

            show_key = build_show_key(movie_title, theatre_name, iso_date, time_text, fmt_label)
            if show_key in seen_keys:
                continue
            seen_keys.add(show_key)
            raw_dom_index = sess.get("dom_index")
            dom_index = "" if raw_dom_index is None else _clean_space(raw_dom_index)
            listing.shows.append(
                {
                    "show_key": show_key,
                    "theatre_name": theatre_name,
                    "movie_name": movie_title,
                    "format_label": fmt_label,
                    "show_date": iso_date,
                    "show_time": time_text,
                    "seat_url": seat_url,
                    "date_label": date_label,
                    "date_href": date_href,
                    "dom_index": dom_index,
                    "is_available": "1" if sess.get("is_available", True) else "0",
                }
            )
        listing.read_dates.add(iso_date)

    listing.unread_dates -= listing.read_dates
    if not listing.read_dates:
        if any_failed:
            raise DatesUnreadableError(listing)
        listing.all_visible_known = False  # every date opened and was empty: an empty scan
    return listing


def _coerce_listing(result: MovieListing | tuple[str, list[dict[str, Any]]], entry: WatchlistEntry) -> MovieListing:
    """Normalize a loader result; a plain ``(title, shows)`` pair is a complete listing."""
    if isinstance(result, MovieListing):
        title, raw_shows = result.title, result.shows
    else:
        title, raw_shows = result
    shows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_show in raw_shows:
        show = dict(raw_show)
        if title and not show.get("movie_name"):
            show["movie_name"] = title
        if not show.get("show_key"):
            show["format_label"] = show.get("format_label") or FORMAT_NOT_SHOWN
            show["show_key"] = build_show_key(
                str(show.get("movie_name") or entry.title),
                str(show.get("theatre_name") or ""),
                str(show.get("show_date") or ""),
                str(show.get("show_time") or ""),
                str(show["format_label"]),
            )
        if show["show_key"] not in seen:
            seen.add(show["show_key"])
            shows.append(show)
    if isinstance(result, MovieListing):
        return MovieListing(title, shows, set(result.read_dates), set(result.unread_dates), result.all_visible_known)
    return MovieListing(title, shows, {str(s.get("show_date") or "") for s in shows})


def _extract_seat_id(seat: Mapping[str, Any]) -> str:
    return _clean_space(seat.get("id") or seat.get("seat_id"))


def _extract_seat_col(seat: Mapping[str, Any], seat_id: str) -> int | None:
    raw_c = seat.get("c")
    if isinstance(raw_c, int) and not isinstance(raw_c, bool):
        return raw_c
    if isinstance(raw_c, str) and raw_c.strip().isdigit():
        return int(raw_c.strip())
    m = _SEAT_ID_TAIL_RE.search(seat_id)
    return int(m.group(1)) if m else None


def find_matching_seat_groups(
    layout_seats: Sequence[Mapping[str, Any]],
    states: Sequence[int],
    entry: WatchlistEntry,
) -> list[tuple[str, ...]]:
    """Return every adjacent open seat group matching ``entry``'s row, range, and group size."""
    wanted_rows = {r.upper() for r in entry.wanted_rows}
    min_num = int(entry.seat_number_range["min"])
    max_num = int(entry.seat_number_range["max"])
    need = int(entry.seats_together)

    open_by_row: dict[str, dict[int, str]] = {}
    for seat, state in zip(layout_seats, states):
        if int(state) != STATE_OPEN:
            continue
        seat_id = _extract_seat_id(seat)
        row_label = _clean_space(seat.get("r")).upper()
        if not seat_id or row_label not in wanted_rows:
            continue
        col_num = _extract_seat_col(seat, seat_id)
        if col_num is None or not (min_num <= col_num <= max_num):
            continue
        row_map = open_by_row.setdefault(row_label, {})
        existing = row_map.get(col_num)
        # Prefer canonical non-suffixed seat IDs if duplicates appear.
        if existing is None or ("#" in existing and "#" not in seat_id):
            row_map[col_num] = seat_id

    groups: list[tuple[str, ...]] = []
    for row_label in sorted(open_by_row):
        row_map = open_by_row[row_label]
        sorted_cols = sorted(row_map)
        for col in sorted_cols:
            if all((col + offset) in row_map for offset in range(need)):
                groups.append(tuple(row_map[col + offset] for offset in range(need)))
    return groups


def build_entry_seat_alert_payload(
    cfg: NotificationConfig,
    entry: WatchlistEntry,
    *,
    movie_name: str,
    theatre_name: str,
    show_date: str,
    show_time: str,
    format_label: str,
    seat_ids: Sequence[str],
    seat_url: str = "",
) -> NtfyPayload | None:
    """Build an entry-aware encrypted ntfy alert honoring ``entry.alert_style``.

    - ``"off"``: returns ``None`` (no alert).
    - ``"silent"``: priority ``"default"``.
    - ``"ring"``: priority ``"high"``.
    """
    priority = _STYLE_PRIORITY.get(entry.alert_style)
    if priority is None:
        return None
    unique_seats = list(dict.fromkeys(str(s) for s in seat_ids if str(s).strip()))
    if not unique_seats:
        return None
    seats_preview = ", ".join(unique_seats[:12]) + (
        f" (+{len(unique_seats) - 12} more)" if len(unique_seats) > 12 else ""
    )
    movie_label = _clean_space(movie_name) or entry.title
    fmt_text = f" ({format_label})" if _clean_space(format_label) else ""
    tags = "rotating_light,ticket" if entry.alert_style == "ring" else "eyes,ticket"
    title = f"Seats open: {movie_label} ({show_date} {show_time})"
    lines = [
        f"Movie: {movie_label}",
        f"Theatre: {theatre_name}{fmt_text}",
        f"Date: {show_date}",
        f"Time: {show_time}",
        f"Seats ({entry.seats_together} together): {seats_preview}",
    ]
    if seat_url and is_district_https_url(seat_url):
        lines.append(f"Link: {seat_url}")
    return build_status_payload(
        cfg,
        title=title,
        message="\n".join(lines),
        priority=priority,
        tags=tags,
    )


async def send_entry_seat_alert_if_eligible(
    store: SeatTimelineStore,
    cfg: NotificationConfig,
    entry: WatchlistEntry,
    *,
    show_key: str,
    movie_name: str,
    theatre_name: str,
    show_date: str,
    show_time: str,
    format_label: str,
    newly_opened_groups: Sequence[tuple[str, ...]],
    current_groups: Sequence[tuple[str, ...]],
    now_ms: int,
    seat_url: str = "",
    cooldown_ms: int = PRIME_REOPEN_COOLDOWN_MS,
    sender: AlertSenderFn | None = None,
) -> bool:
    """Send an entry-aware seat group alert on transition only, with 30m cooldown & retry."""
    if entry.alert_style == "off":
        return False

    show_start_ms = _parse_show_start_ms(show_date, show_time)
    if show_start_ms is not None and now_ms > show_start_ms:
        store.clear_pending_prime_alert(show_key)
        return False

    current_group_seat_ids: set[str] = {sid for grp in current_groups for sid in grp}
    pending_seats = store.get_pending_prime_alert(show_key)
    pending_still_matching = (
        [sid for sid in pending_seats if sid in current_group_seat_ids] if pending_seats else []
    )
    fresh_seats = [sid for grp in newly_opened_groups for sid in grp]
    candidate_seats = list(dict.fromkeys([*pending_still_matching, *fresh_seats]))

    if not candidate_seats:
        if pending_seats:
            store.clear_pending_prime_alert(show_key)
        return False

    if not store.can_send_prime_alert(show_key, now_ms, cooldown_ms=cooldown_ms):
        store.queue_pending_prime_alert(show_key, candidate_seats, now_ms)
        return False

    payload = build_entry_seat_alert_payload(
        cfg,
        entry,
        movie_name=movie_name,
        theatre_name=theatre_name,
        show_date=show_date,
        show_time=show_time,
        format_label=format_label,
        seat_ids=candidate_seats,
        seat_url=seat_url,
    )
    if payload is None:
        return False

    send_fn = sender or send_ntfy
    try:
        ok = bool(await send_fn(payload))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[MULTI] Seat alert send failed for %s: %s", show_key, exc)
        ok = False

    if ok:
        store.mark_prime_alert_sent(show_key, now_ms)
        store.clear_pending_prime_alert(show_key)
    else:
        store.queue_pending_prime_alert(show_key, candidate_seats, now_ms)
    return ok


# Random pause between any two page loads (seconds).
LOAD_GAP_MIN_SECONDS = 10.0
LOAD_GAP_MAX_SECONDS = 18.0
_default_sleep = asyncio.sleep


def page_load_wait_ms(last_load_ms: int | None, now_ms: int, rng: random.Random) -> int:
    """Milliseconds still to wait so page loads stay a random 10-18s apart."""
    if last_load_ms is None:
        return 0
    gap_ms = int(rng.uniform(LOAD_GAP_MIN_SECONDS, LOAD_GAP_MAX_SECONDS) * 1000)
    return max(0, min(gap_ms, last_load_ms + gap_ms - now_ms))


def _effective_caps(block_state: GlobalBlockState, now_ms: int) -> tuple[int, int, float, bool]:
    """Return ``(seat_cap_per_hr, total_cap_per_hr, interval_scale, half_speed)``."""
    if block_state.is_half_speed(now_ms):
        return (
            MAX_SEAT_READS_PER_HOUR // 2,
            MAX_TOTAL_PAGE_LOADS_PER_HOUR // 2,
            2.0,
            True,
        )
    return (MAX_SEAT_READS_PER_HOUR, MAX_TOTAL_PAGE_LOADS_PER_HOUR, 1.0, False)


def _match_entry_session_for_click(
    raw_sessions: Sequence[Mapping[str, Any]],
    show: Mapping[str, Any],
    entry: WatchlistEntry,
) -> Mapping[str, Any] | None:
    """Locate the on-page session of a tracked ``show`` for the click fallback."""
    if not matches_watchlist_entry(show, entry):
        return None
    target_theatre = _normalize_theatre(str(show.get("theatre_name") or ""))
    target_time = parse_time_to_minutes(str(show.get("show_time") or ""))
    target_fmt = _normalize_format(str(show.get("format_label") or FORMAT_NOT_SHOWN))
    unknown_fmt = _normalize_format(FORMAT_NOT_SHOWN)

    same_slot = [
        sess for sess in raw_sessions
        if _normalize_theatre(str(sess.get("theatre_name") or "")) == target_theatre
        and parse_time_to_minutes(str(sess.get("time_text") or "")) == target_time
    ]
    for sess in same_slot:
        if _normalize_format(_session_format_label(sess)) == target_fmt:
            return sess
    # A differently labelled session is only safe when no other screen starts then.
    if len(same_slot) == 1 and unknown_fmt not in (_normalize_format(_session_format_label(same_slot[0])), target_fmt):
        return same_slot[0]
    return None


class MultiSweepRunner:
    """Stateful scheduler executing one multi-movie sweep step at a time.

    Using a single step engine for both production Playwright loops and fake-clock
    simulations ensures rate limits, block backoff, rotation, and DB isolation
    behave identically everywhere.
    """

    def __init__(
        self,
        catalog: RunCatalog,
        entries: Sequence[WatchlistEntry],
        cfg: BotConfig,
        *,
        mode: str | ScanModeSpec = "Balanced",
        movie_loader: MovieLoaderFn,
        seat_reader: SeatReaderFn,
        click_reader: ClickReaderFn | None = None,
        alert_sender: AlertSenderFn | None = None,
        block_alert_sender: BlockAlertFn | None = None,
        crash_alert_sender: CrashAlertFn | None = None,
        relay_sender: RelaySenderFn | None = None,
        phone_relay: bool = False,
        relay_enabled_runs: Collection[str] | None = None,
        relay_interval_seconds: float = RELAY_DEFAULT_INTERVAL_SECONDS,
        clock_ms: Callable[[], int] | None = None,
        heartbeat_timeout_ms: int = DEFAULT_HEARTBEAT_TIMEOUT_MS,
        max_movie_refreshes_per_step: int = 1,
        max_seat_reads_per_step: int = 1,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        rng: random.Random | None = None,
        watchlist_watcher: WatchlistWatcher | None = None,
    ) -> None:
        self.watchlist_watcher = watchlist_watcher
        self.catalog = catalog
        self.mode = resolve_scan_mode(mode)
        self.cfg = cfg
        self.entries_by_run: dict[str, WatchlistEntry] = {e.run_id: e for e in entries}
        self._movie_loader = movie_loader
        self._seat_reader = seat_reader
        self._click_reader = click_reader
        self._alert_sender = alert_sender or send_ntfy
        self._block_alert_sender = block_alert_sender
        self._crash_alert_sender = crash_alert_sender
        self._relay_sender = relay_sender
        self.phone_relay = bool(phone_relay)
        self.relay_enabled_runs = (
            frozenset(relay_enabled_runs) if relay_enabled_runs is not None else None
        )
        self.relay_interval_seconds = float(relay_interval_seconds)
        self._clock_ms = clock_ms or _now_ms
        self.heartbeat_timeout_ms = int(heartbeat_timeout_ms)
        self.max_movie_refreshes_per_step = max(1, int(max_movie_refreshes_per_step))
        self.max_seat_reads_per_step = max(1, int(max_seat_reads_per_step))

        # Per-run state (newest discovered show list ONLY — old lists are replaced).
        self.discovered_shows_by_run: dict[str, tuple[int, list[dict[str, Any]]]] = {}
        # (first_listed_ms, exempt_from_new), mirrored from catalog.db.
        self._listed_shows: dict[tuple[str, str], tuple[int, bool]] = {}
        self._show_last_read_ms: dict[tuple[str, str], int] = {}
        self._show_failures: dict[tuple[str, str], int] = {}
        self._show_backoff_until_ms: dict[tuple[str, str], int] = {}
        self._movie_rotation_cursor: int = 0
        self._last_movie_refresh_mem_ms: dict[str, int] = {}

        # Page-load pacing.
        self._sleep = sleep_fn or _default_sleep
        self._rng = rng or random.Random()
        self._clock_offset_ms = 0
        self._last_load_ms: int | None = None
        self._fallback_seat_load_id: int | None = None

        # Crash-loop state (reset ONLY after a full successful sweep).
        self.consecutive_browser_crashes: int = 0
        self.crash_alert_sent_in_episode: bool = False

    def _active_runs_and_entries(self) -> list[tuple[RunRecord, WatchlistEntry]]:
        active_pairs: list[tuple[RunRecord, WatchlistEntry]] = []
        for run in self.catalog.list_live_runs():
            if run.user_choice != USER_CHOICE_ACTIVE:
                continue
            entry = self.entries_by_run.get(run.run_id)
            if entry is None:
                continue
            active_pairs.append((run, entry))
        active_pairs.sort(key=lambda pair: pair[0].run_id)
        return active_pairs

    def _last_movie_refresh_ms(self, run_id: str) -> int | None:
        db_last = self.catalog.get_last_movie_page_load_ms(run_id)
        mem_last = self._last_movie_refresh_mem_ms.get(run_id)
        if db_last is None:
            return mem_last
        if mem_last is None:
            return db_last
        return max(db_last, mem_last)

    def _now(self) -> int:
        return int(self._clock_ms()) + self._clock_offset_ms

    def _keep_heartbeat(self) -> None:
        """Refresh the heartbeat of runs still SCANNING (never closes an outage gap)."""
        now = self._now()
        for run, _entry in self._active_runs_and_entries():
            if run.health == HEALTH_SCANNING:
                self.catalog.record_heartbeat(run.run_id, now_ms=now)

    def set_entries(self, entries: Sequence[WatchlistEntry]) -> None:
        """Apply a new watchlist; removed movies stop being read, history stays."""
        self.entries_by_run = {e.run_id: e for e in entries}

    def date_goto_gate(self, note: str) -> DateGotoGate:
        """Gate for a date change that needs its own page load.

        Recorded without a run, so it never counts as that run's movie refresh.
        """

        async def _paced_load_ms() -> int:
            await self._pace()
            self._last_load_ms = self._now()
            return self._last_load_ms

        def _loaded() -> None:
            self._last_load_ms = self._now()

        return DateGotoGate(self.catalog, note=note, pace=_paced_load_ms, done=_loaded)

    async def _pace(self) -> None:
        """Wait a random 10-18s since the previous page load."""
        stored = self.catalog.get_last_page_load_ms()
        known = [t for t in (stored, self._last_load_ms) if t is not None]
        wait_ms = page_load_wait_ms(max(known, default=None), self._now(), self._rng)
        if wait_ms > 0:
            self._keep_heartbeat()
            await self._sleep(wait_ms / 1000.0)
        self._keep_heartbeat()

    async def wait_between_loads(self) -> None:
        """Pace the next load.

        Also called by the click reader between its movie page and seat page loads.
        """
        await self._pace()
        if self._fallback_seat_load_id is not None:
            # Second load of a click fallback: record when it really happens.
            self._last_load_ms = self._now()
            self.catalog.set_page_load_time(self._fallback_seat_load_id, self._last_load_ms)
            self._fallback_seat_load_id = None

    def _note_load_failure(self) -> int | None:
        """Count a failed load; returns the pause end once all loads must stop."""
        now = self._now()
        until = self.catalog.record_load_failure(now)
        if until is not None:
            for run, _entry in self._active_runs_and_entries():
                if run.health == HEALTH_SCANNING:
                    self.catalog.mark_interrupted(run.run_id, reason="repeated_load_failures", now_ms=now)
        return until

    async def _send_block_alert(self, reason: str, page_url: str, now_ms: int) -> bool:
        if self._block_alert_sender is not None:
            return bool(await self._block_alert_sender(reason, page_url, now_ms))
        if not self.cfg.notifications.notify_on_captcha:
            return False
        payload = build_captcha_payload(
            self.cfg.notifications,
            reason=reason,
            page_url=page_url,
            mode="multi-sweep",
        )
        await send_all_notifications(self.cfg.notifications, payload, ntfy_sender=self._alert_sender)
        return True

    async def _send_crash_alert(self, error_text: str, now_ms: int) -> bool:
        if self._crash_alert_sender is not None:
            return bool(await self._crash_alert_sender(error_text, now_ms))
        payload = build_status_payload(
            self.cfg.notifications,
            title="Browser crashed (multi-sweep)",
            message=f"Browser/page closed unexpectedly; attempting relaunch.\nError: {error_text}",
            priority="high",
            tags="warning,arrows_counterclockwise",
        )
        await send_all_notifications(self.cfg.notifications, payload, ntfy_sender=self._alert_sender)
        return True

    async def _handle_global_block(
        self,
        *,
        run_id: str,
        exc: _CaptchaBlockError,
        now_ms: int,
    ) -> MultiStepResult:
        state = self.catalog.record_global_block(
            exc.reason,
            now_ms=now_ms,
            run_id=run_id,
            alert_sent_ms=now_ms,
        )
        logger.warning(
            "[MULTI] Block #%d on %s (%s); pausing ALL runs until %d (+24h half-speed).",
            state.block_count,
            run_id,
            exc.reason,
            state.block_until_ms,
        )
        alerts_sent = 0
        try:
            if await self._send_block_alert(exc.reason, exc.page_url, now_ms):
                alerts_sent = 1
        except Exception as alert_exc:  # noqa: BLE001
            logger.warning("[MULTI] Block alert delivery failed: %s", alert_exc)
        return MultiStepResult(
            status="BLOCKED",
            reason=exc.reason,
            alerts_sent=alerts_sent,
            half_speed=False,
            next_wake_ms=state.block_until_ms,
        )

    async def _handle_browser_crash(self, exc: BaseException, now_ms: int) -> MultiStepResult:
        self.consecutive_browser_crashes += 1
        alerts_sent = 0
        last_alert_ms = self.catalog.get_crash_alert_last_ms()
        cooldown_ok = last_alert_ms <= 0 or (now_ms - last_alert_ms) >= CRASH_ALERT_COOLDOWN_MS
        if not self.crash_alert_sent_in_episode and cooldown_ok:
            try:
                sent = await self._send_crash_alert(str(exc), now_ms)
                if sent:
                    alerts_sent = 1
                self.catalog.record_crash_alert_sent(now_ms)
            except Exception as alert_exc:  # noqa: BLE001
                logger.warning("[MULTI] Crash alert delivery failed: %s", alert_exc)
            self.crash_alert_sent_in_episode = True

        if self.consecutive_browser_crashes >= MAX_BROWSER_RELAUNCH_ATTEMPTS:
            raise SystemExit(1)

        return MultiStepResult(
            status="CRASH",
            reason=f"Browser crash {self.consecutive_browser_crashes}/{MAX_BROWSER_RELAUNCH_ATTEMPTS}: {exc}",
            alerts_sent=alerts_sent,
        )

    def _seed_show_times_from_store(self, run_id: str, store: SeatTimelineStore, shows: Sequence[Mapping[str, Any]]) -> None:
        for show in shows:
            sk = str(show.get("show_key") or "")
            key = (run_id, sk)
            meta = store.get_show_meta(sk)
            if meta:
                last_kf = store.get_latest_keyframe_time(sk)
                last_seen = int(meta["last_seen_ms"]) if meta.get("last_seen_ms") is not None else 0
                best_last = max(last_kf or 0, last_seen)
                if best_last > 0:
                    prev = self._show_last_read_ms.get(key, 0)
                    self._show_last_read_ms[key] = max(prev, best_last)

    def _flag_gap_if_interrupted(self, run: RunRecord, now_ms: int) -> None:
        if run.health == HEALTH_INTERRUPTED and run.last_heartbeat_ms is not None:
            gap_span = now_ms - run.last_heartbeat_ms
            if gap_span >= self.heartbeat_timeout_ms:
                try:
                    self.catalog.flag_shows_ended_during_gap(
                        run.run_id,
                        run.last_heartbeat_ms,
                        now_ms,
                        reason=run.health_reason or "interrupted",
                        now_ms=now_ms,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[MULTI] Could not flag gap shows for %s: %s", run.run_id, exc)

    def _record_listing(
        self,
        run: RunRecord,
        entry: WatchlistEntry,
        listing: MovieListing,
        load_ms: int,
        *,
        baseline: bool,
    ) -> None:
        """Save the full list and when each show (chosen or not) was first listed."""
        prior = self.catalog.get_listing_dates(entry.key)
        first_full = not self.catalog.has_full_listing(run.run_id)
        # A short outage must not hide new shows: only long-unread dates are exempt.
        oldest_fresh_ms = load_ms - 2 * DEFAULT_MOVIE_REFRESH_INTERVAL_MS
        unread_before = {
            d for d, info in prior.items()
            if info["stale"] and (info["last_read_ms"] is None or info["last_read_ms"] < oldest_fresh_ms)
        }
        self.catalog.save_listing(
            entry.key,
            listing.shows,
            read_dates=listing.read_dates,
            unread_dates=listing.unread_dates,
            all_visible_known=listing.all_visible_known,
            now_ms=load_ms,
        )
        if not listing.all_visible_known:
            self.catalog.mark_listing_stale(entry.key)
        if not listing.shows:
            return
        with self.catalog.open_run_store(run.run_id) as store:
            known_first_seen = {
                str(s["show_key"]): (store.get_show_meta(str(s["show_key"])) or {}).get("first_seen_ms")
                for s in listing.shows
            }
        self.catalog.record_listed_shows(
            run.run_id,
            known_first_seen,
            now_ms=load_ms,
            baseline=baseline or first_full,
            exempt={str(s["show_key"]) for s in listing.shows if str(s.get("show_date") or "") in unread_before},
        )
        self.catalog.set_full_listing_done(run.run_id)

    def _record_failed_listing(
        self, run: RunRecord, entry: WatchlistEntry, exc: BaseException, load_ms: int
    ) -> None:
        """Keep the old list (stale), saving any dates read before the failure."""
        partial = getattr(exc, "partial_listing", None)
        if partial is None:
            self.catalog.mark_listing_stale(entry.key)
        else:
            self._record_listing(run, entry, partial, load_ms, baseline=True)
        self._load_listing_into_memory(run, entry, load_ms)

    def _load_listing_into_memory(self, run: RunRecord, entry: WatchlistEntry, now_ms: int) -> None:
        """Hold the full saved list; the watchlist filter is applied at planning time."""
        if not self.catalog.get_listing_dates(entry.key):
            return
        shows = [s for s in self.catalog.get_listing(entry.key) if s["listed_now"]]
        self.discovered_shows_by_run[run.run_id] = (now_ms, shows)
        for sk, record in self.catalog.get_listed_shows(run.run_id).items():
            self._listed_shows[(run.run_id, sk)] = record
        upcoming = [
            s for s in shows
            if not is_show_past(str(s.get("show_date") or ""), str(s.get("show_time") or ""), now_ms)
        ]
        # Seed per-show read timestamps from THIS run's isolated DB.
        with self.catalog.open_run_store(run.run_id) as store:
            self._seed_show_times_from_store(run.run_id, store, upcoming)

    def _should_relay_run(self, run_id: str) -> bool:
        if not self.phone_relay:
            return False
        if self.relay_enabled_runs is None:
            return True
        return run_id in self.relay_enabled_runs

    async def step(self, now_ms: int | None = None) -> MultiStepResult:
        """Execute one fair, budgeted step across ACTIVE runs."""
        ts_ms = self._clock_ms() if now_ms is None else int(now_ms)
        self._clock_offset_ms = 0 if now_ms is None else ts_ms - int(self._clock_ms())

        if self.watchlist_watcher is not None and self.watchlist_watcher.poll():
            self.set_entries(self.watchlist_watcher.entries)

        # 1) Check persisted global block pause and clean 24h recovery reset.
        block_state = self.catalog.get_global_block_state()
        if block_state.recovery_completed(ts_ms):
            block_state = self.catalog.reset_global_block_state()
        if block_state.is_blocked(ts_ms):
            return MultiStepResult(
                status="BLOCKED_PAUSE",
                reason=f"Global block pause active ({block_state.last_block_reason}); waiting until {block_state.block_until_ms}.",
                next_wake_ms=block_state.block_until_ms,
            )

        pause_until = self.catalog.get_failure_pause_until_ms()
        if ts_ms < pause_until:
            return MultiStepResult(
                status="BACKOFF",
                reason=f"Repeated page-load failures; waiting until {pause_until}.",
                next_wake_ms=pause_until,
            )

        seat_cap, total_cap, interval_scale, half_speed = _effective_caps(block_state, ts_ms)

        # 2) Detect stale active runs (records gap + marks INTERRUPTED; never archives).
        self.catalog.detect_stale_runs(
            now_ms=ts_ms,
            heartbeat_timeout_ms=self.heartbeat_timeout_ms,
            reason="heartbeat_timeout",
        )

        # Refresh requests from the picker; a paused or archived movie can never serve one.
        queued = self.catalog.get_queued_refreshes()
        for run_id, movie_key in list(queued.items()):
            queued_run = self.catalog.get_run(run_id)
            if queued_run is None or queued_run.user_choice != USER_CHOICE_ACTIVE:
                self.catalog.set_refresh_status(
                    movie_key, "failed", now_ms=ts_ms, message="The movie is paused or archived."
                )
                del queued[run_id]

        # 3) Gather ACTIVE runs only (PAUSED and ARCHIVED are excluded).
        active_pairs = self._active_runs_and_entries()
        if not active_pairs:
            return MultiStepResult(status="IDLE", reason="No active runs matching watchlist.", half_speed=half_speed)

        # Respect mode's max_movie_pages fairly via rotation window when configured above limit.
        if len(active_pairs) > self.mode.max_movie_pages:
            start = self._movie_rotation_cursor % len(active_pairs)
            rotated = active_pairs[start:] + active_pairs[:start]
            window_pairs = rotated[: self.mode.max_movie_pages]
        else:
            window_pairs = active_pairs

        # 4) Enforce shared rolling 1h budget before attempting any page load.
        if self.catalog.count_recent_page_loads(ts_ms) >= total_cap:
            self._keep_heartbeat()
            return MultiStepResult(
                status="BUDGET_CAP",
                reason=f"Shared hourly page-load budget reached ({total_cap}/hr).",
                half_speed=half_speed,
            )

        movie_loads_done = 0
        seat_reads_done = 0
        snapshots_written = 0
        alerts_sent = 0
        relays_sent = 0
        archive_suggestions: list[str] = []
        had_partial_failure = False
        pause_until_ms: int | None = None

        # 5) Movie-page refresh phase: stalest-first across ACTIVE runs in mode window.
        movie_refresh_interval_ms = int(DEFAULT_MOVIE_REFRESH_INTERVAL_MS * interval_scale)
        movie_candidates: list[tuple[int, int, RunRecord, WatchlistEntry]] = []
        # A requested refresh is served even outside the rotation window, and first.
        window_ids = {run.run_id for run, _entry in window_pairs}
        requested = [p for p in active_pairs if p[0].run_id in queued and p[0].run_id not in window_ids]
        for idx, (run, entry) in enumerate([*window_pairs, *requested]):
            if ts_ms < self.catalog.get_movie_retry_after_ms(run.run_id):
                continue
            if run.run_id in queued:
                movie_candidates.append((-1, idx, run, entry))
                continue
            last_ref = self._last_movie_refresh_ms(run.run_id)
            if last_ref is None:
                movie_candidates.append((0, idx, run, entry))
            elif (ts_ms - last_ref) >= movie_refresh_interval_ms:
                movie_candidates.append((1, last_ref, run, entry))
        movie_candidates.sort(key=lambda item: (item[0], item[1], item[2].run_id))

        for _tier, _sort_ts, run, entry in movie_candidates[: self.max_movie_refreshes_per_step]:
            await self.wait_between_loads()
            load_ms = self._now()
            load_id = self.catalog.reserve_page_load(
                run.run_id,
                kind="movie_page",
                now_ms=load_ms,
                max_seat_reads_per_hour=seat_cap,
                max_total_loads_per_hour=total_cap,
                note=entry.key,
            )
            if load_id is None:
                return MultiStepResult(
                    status="BUDGET_CAP",
                    reason="Shared hourly total page-load budget reached before movie refresh.",
                    movie_pages_loaded=movie_loads_done,
                    seat_reads_attempted=seat_reads_done,
                    snapshots_written=snapshots_written,
                    alerts_sent=alerts_sent,
                    relays_sent=relays_sent,
                    half_speed=half_speed,
                    archive_suggestions=tuple(archive_suggestions),
                )

            movie_loads_done += 1
            self._last_load_ms = load_ms
            run = self.catalog.get_run(run.run_id) or run
            try:
                self._flag_gap_if_interrupted(run, load_ms)
                listing = _coerce_listing(await self._movie_loader(entry, load_ms), entry)
                self._last_load_ms = self._now()
                self.catalog.update_page_load_outcome(load_id, outcome="ok", status_code=200)
                self._last_movie_refresh_mem_ms[run.run_id] = load_ms
                self.catalog.record_load_success()
                self.catalog.record_movie_load_result(run.run_id, ok=True, now_ms=load_ms)
            except _CaptchaBlockError as exc:
                self.catalog.update_page_load_outcome(
                    load_id, outcome="blocked", status_code=exc.http_status, note=exc.reason
                )
                self._record_failed_listing(run, entry, exc, load_ms)
                if run.run_id in queued:
                    self.catalog.set_refresh_status(
                        entry.key, "failed", now_ms=self._now(), message="District blocked the page."
                    )
                return await self._handle_global_block(run_id=run.run_id, exc=exc, now_ms=self._now())
            except (asyncio.CancelledError, KeyboardInterrupt):
                self.catalog.update_page_load_outcome(load_id, outcome="cancelled")
                raise
            except Exception as exc:  # noqa: BLE001
                self._last_load_ms = self._now()
                self.catalog.update_page_load_outcome(load_id, outcome="failed", note=type(exc).__name__)
                self._record_failed_listing(run, entry, exc, load_ms)
                if run.run_id in queued:
                    self.catalog.set_refresh_status(
                        entry.key, "failed", now_ms=self._now(), message="The page load failed."
                    )
                if is_browser_closed_error(exc):
                    return await self._handle_browser_crash(exc, self._now())
                had_partial_failure = True
                self.catalog.record_scan_outcome(
                    run.run_id, status="failed", reason=str(exc), now_ms=self._now()
                )
                self.catalog.record_movie_load_result(run.run_id, ok=False, now_ms=self._now())
                logger.warning("[MULTI] Movie refresh failed for %s: %s", run.run_id, exc)
                pause_until_ms = self._note_load_failure()
                if pause_until_ms is not None:
                    break
                continue

            # Judge "first scan / first after a gap" BEFORE this scan is recorded.
            baseline = self.catalog.is_new_show_baseline(run, load_ms, self.heartbeat_timeout_ms)
            self._record_listing(run, entry, listing, load_ms, baseline=baseline)
            self._load_listing_into_memory(run, entry, load_ms)
            if run.run_id in queued:
                self.catalog.set_refresh_status(entry.key, "done", now_ms=self._now())

            saved = self.discovered_shows_by_run.get(run.run_id, (load_ms, []))[1]
            tracked = [s for s in saved if matches_watchlist_entry(s, entry)]
            if not entry.picks and not entry.follows:
                tracked = saved  # nothing chosen yet: a movie with upcoming shows is not empty
            if not listing.all_visible_known and not listing.shows:
                tracked = []  # no dates on the page: still counts as an empty scan
            upcoming_shows = [
                s for s in tracked
                if not is_show_past(str(s.get("show_date") or ""), str(s.get("show_time") or ""), ts_ms)
            ]
            last_show_date = max(
                (str(s.get("show_date") or "") for s in tracked if s.get("show_date")),
                default=None,
            )
            self.catalog.record_scan_outcome(
                run.run_id,
                status="ok",
                upcoming_shows_count=len(upcoming_shows),
                last_show_date=last_show_date,
                now_ms=load_ms,
            )
            if self.catalog.should_suggest_archive(run.run_id):
                archive_suggestions.append(run.run_id)

        # Advance rotation cursor when we refreshed a movie page.
        if movie_loads_done > 0 and len(active_pairs) > self.mode.max_movie_pages:
            self._movie_rotation_cursor = (self._movie_rotation_cursor + 1) % len(active_pairs)

        # 6) Plan seat reads across active shows using ONLY each run's newest discovered list.
        planned_shows: list[PlannedShow] = []
        show_lookup: dict[tuple[str, str], tuple[RunRecord, WatchlistEntry, dict[str, Any]]] = {}
        active_entries: list[WatchlistEntry] = []

        plan_ms = self._now()
        for run, entry in window_pairs:
            if pause_until_ms is not None:
                break
            active_entries.append(entry)
            if run.run_id not in self.discovered_shows_by_run:
                self._load_listing_into_memory(run, entry, plan_ms)
            cached = self.discovered_shows_by_run.get(run.run_id)
            if not cached:
                continue
            _discovered_at_ms, show_list = cached
            for show in show_list:
                show_date = str(show.get("show_date") or "")
                show_time = str(show.get("show_time") or "")
                if is_show_past(show_date, show_time, plan_ms) or not matches_watchlist_entry(show, entry):
                    continue
                start_ms = _parse_show_start_ms(show_date, show_time)
                if start_ms is None:
                    continue
                sk = str(show["show_key"])
                key = (run.run_id, sk)
                first_listed_ms, exempt_new = self._listed_shows.get(key, (None, True))
                planned_shows.append(
                    PlannedShow(
                        show_key=sk,
                        run_id=run.run_id,
                        title=str(show.get("movie_name") or entry.title),
                        theatre_name=str(show.get("theatre_name") or ""),
                        start_ms=start_ms,
                        first_seen_ms=first_listed_ms,
                        is_must_have=(entry.must_have_show == sk),
                        seen_on_first_scan=exempt_new,
                        date_label=show_date,
                        show_time_label=show_time,
                        format_label=str(show.get("format_label") or ""),
                    )
                )
                show_lookup[key] = (run, entry, show)

        # 7) Rank due shows with anti-starvation overdue ratio.
        due_candidates: list[tuple[int, float, int, str, tuple[RunRecord, WatchlistEntry, dict[str, Any]]]] = []
        if planned_shows:
            plan = plan_scans(
                active_entries,
                planned_shows,
                self.mode,
                now_ms=plan_ms,
            )
            planned_by_key = {(ps.run_id, ps.show_key): ps for ps in planned_shows}
            for sp in plan.show_plans:
                if sp.tier == "started":
                    continue
                key = (sp.run_id, sp.show_key)
                bundle = show_lookup.get(key)
                if bundle is None:
                    continue
                bo_until = self._show_backoff_until_ms.get(key)
                if bo_until is not None and plan_ms < bo_until:
                    continue
                base_gap_min = sp.expected_gap_min if sp.expected_gap_min is not None else 60.0
                eff_gap_ms = max(60_000, int(round(base_gap_min * 60_000 * interval_scale)))
                last_read = self._show_last_read_ms.get(key)
                ps = planned_by_key[key]
                if last_read is None:
                    # Unscanned shows go first, soonest starred one first.
                    tier_pri = 0 if sp.tier == "must_have_last_24h" or sp.is_starred else 1
                    due_candidates.append((0, -float(10 - tier_pri), ps.start_ms, f"{sp.run_id}|{sp.show_key}", bundle))
                else:
                    elapsed = plan_ms - last_read
                    if elapsed >= eff_gap_ms:
                        overdue_ratio = elapsed / float(eff_gap_ms)
                        due_candidates.append((1, -overdue_ratio, ps.start_ms, f"{sp.run_id}|{sp.show_key}", bundle))

            due_candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

        # 8) Execute seat reads within BOTH persistent shared hourly limits.
        def _budget_cap(reason: str) -> MultiStepResult:
            self._keep_heartbeat()
            return MultiStepResult(
                status="BUDGET_CAP",
                reason=reason,
                movie_pages_loaded=movie_loads_done,
                seat_reads_attempted=seat_reads_done,
                snapshots_written=snapshots_written,
                alerts_sent=alerts_sent,
                relays_sent=relays_sent,
                half_speed=half_speed,
                archive_suggestions=tuple(archive_suggestions),
            )

        for _grp, _neg_score, _start_ms, _tie, (run, entry, show) in due_candidates[: self.max_seat_reads_per_step]:
            if pause_until_ms is not None:
                break
            sk = str(show["show_key"])
            key = (run.run_id, sk)

            raw_seats: list[dict[str, Any]] = []
            screen_pos = "top"
            resolved_seat_url = ""
            candidate_url = _clean_space(show.get("seat_url"))
            if candidate_url and not is_district_https_url(candidate_url):
                candidate_url = ""
            if not candidate_url:
                with self.catalog.open_run_store(run.run_id) as store:
                    meta = store.get_show_meta(sk)
                    cached_url = _clean_space(meta.get("seat_url")) if meta else ""
                    if cached_url and is_district_https_url(cached_url):
                        candidate_url = cached_url

            attempted = False
            if candidate_url:
                await self.wait_between_loads()
                load_ms = self._now()
                load_id = self.catalog.reserve_page_load(
                    run.run_id,
                    kind="seat_read",
                    now_ms=load_ms,
                    max_seat_reads_per_hour=seat_cap,
                    max_total_loads_per_hour=total_cap,
                    note=sk,
                )
                if load_id is None:
                    return _budget_cap("Shared hourly seat-read or total page-load budget reached.")
                attempted = True
                seat_reads_done += 1
                self._last_load_ms = load_ms
                try:
                    raw_seats, screen_pos = await self._seat_reader(entry, show, candidate_url, load_ms)
                    self._last_load_ms = self._now()
                    resolved_seat_url = candidate_url if raw_seats else ""
                    self.catalog.update_page_load_outcome(
                        load_id, outcome="ok" if raw_seats else "empty", status_code=200
                    )
                    if raw_seats:
                        self.catalog.record_load_success()
                except _CaptchaBlockError as exc:
                    self.catalog.update_page_load_outcome(
                        load_id, outcome="blocked", status_code=exc.http_status, note=exc.reason
                    )
                    return await self._handle_global_block(run_id=run.run_id, exc=exc, now_ms=self._now())
                except (asyncio.CancelledError, KeyboardInterrupt):
                    self.catalog.update_page_load_outcome(load_id, outcome="cancelled")
                    raise
                except Exception as exc:  # noqa: BLE001
                    self._last_load_ms = self._now()
                    self.catalog.update_page_load_outcome(load_id, outcome="failed", note=type(exc).__name__)
                    if is_browser_closed_error(exc):
                        return await self._handle_browser_crash(exc, self._now())
                    raw_seats = []
                    logger.warning("[MULTI] Direct seat read failed for %s/%s: %s", run.run_id, sk, exc)
                    pause_until_ms = self._note_load_failure()

            # Click fallback loads the movie page AND the seat page: reserve both up front.
            if not raw_seats and self._click_reader is not None and pause_until_ms is None:
                await self.wait_between_loads()
                load_ms = self._now()
                fallback_ids = self.catalog.reserve_page_loads(
                    run.run_id,
                    kinds=("click_fallback", "seat_read"),
                    now_ms=load_ms,
                    max_seat_reads_per_hour=seat_cap,
                    max_total_loads_per_hour=total_cap,
                    note=sk,
                )
                if fallback_ids is not None:
                    movie_load_id, seat_load_id = fallback_ids
                    attempted = True
                    seat_reads_done += 0 if candidate_url else 1
                    self._last_load_ms = load_ms
                    self._fallback_seat_load_id = seat_load_id
                    outcome, status_code, note = "cancelled", None, None
                    try:
                        raw_seats, screen_pos, click_url = await self._click_reader(entry, show, load_ms)
                        outcome, status_code = ("ok" if raw_seats else "empty"), 200
                        if raw_seats:
                            self.catalog.record_load_success()
                        if click_url and is_district_https_url(click_url):
                            resolved_seat_url = click_url
                    except _CaptchaBlockError as exc:
                        outcome, status_code, note = "blocked", exc.http_status, exc.reason
                        return await self._handle_global_block(run_id=run.run_id, exc=exc, now_ms=self._now())
                    except (asyncio.CancelledError, KeyboardInterrupt):
                        raise
                    except Exception as exc:  # noqa: BLE001
                        outcome, note = "failed", type(exc).__name__
                        if is_browser_closed_error(exc):
                            return await self._handle_browser_crash(exc, self._now())
                        had_partial_failure = True
                        pause_until_ms = self._note_load_failure()
                        fails = self._show_failures.get(key, 0) + 1
                        self._show_failures[key] = fails
                        self._show_backoff_until_ms[key] = load_ms + int(
                            min(3600.0, 120.0 * (2 ** min(fails - 1, 5))) * 1000
                        )
                        self._show_last_read_ms[key] = load_ms
                        continue
                    finally:
                        self._last_load_ms = self._now()
                        self._fallback_seat_load_id = None
                        for fallback_id in fallback_ids:
                            self.catalog.update_page_load_outcome(
                                fallback_id, outcome=outcome, status_code=status_code, note=note
                            )

            if not attempted:
                continue

            read_ms = self._now()
            self._show_last_read_ms[key] = read_ms
            if not raw_seats:
                fails = self._show_failures.get(key, 0) + 1
                self._show_failures[key] = fails
                self._show_backoff_until_ms[key] = read_ms + int(
                    min(3600.0, 120.0 * (2 ** min(fails - 1, 5))) * 1000
                )
                continue

            self._show_failures.pop(key, None)
            self._show_backoff_until_ms.pop(key, None)

            # Write snapshot strictly to THIS run's isolated DB via SeatTimelineStore.
            with self.catalog.open_run_store(run.run_id) as store:
                prev_kf, prev_seats, _prev_rows, prev_states = store.get_frame_layout_and_states(sk)
                prev_groups_set: set[tuple[str, ...]] | None = None
                if prev_kf is not None and prev_seats and prev_states:
                    prev_groups_set = set(find_matching_seat_groups(prev_seats, prev_states, entry))

                ingest = store.record_snapshot(
                    show_key=sk,
                    theatre_name=str(show.get("theatre_name") or ""),
                    movie_name=str(show.get("movie_name") or entry.title),
                    format_label=str(show.get("format_label") or ""),
                    show_date=str(show.get("show_date") or ""),
                    show_time=str(show.get("show_time") or ""),
                    raw_seats=raw_seats,
                    captured_at_ms=read_ms,
                    seat_url=resolved_seat_url or None,
                    excluded_tiers=self.cfg.seat_selection.excluded_tiers,
                    screen_position=screen_pos,
                )
                snapshots_written += 1

                # Compute matching adjacent open groups and alert only on transition.
                _curr_kf, curr_seats, _curr_rows, curr_states = store.get_frame_layout_and_states(
                    sk, keyframe_id=ingest.keyframe_id
                )
                curr_groups = find_matching_seat_groups(curr_seats, curr_states, entry)
                if prev_groups_set is None or ingest.deduplicated:
                    newly_opened_groups: list[tuple[str, ...]] = []
                else:
                    newly_opened_groups = [g for g in curr_groups if g not in prev_groups_set]

                if entry.alert_style != "off" and (
                    newly_opened_groups or store.get_pending_prime_alert(sk)
                ):
                    sent = await send_entry_seat_alert_if_eligible(
                        store,
                        self.cfg.notifications,
                        entry,
                        show_key=sk,
                        movie_name=str(show.get("movie_name") or entry.title),
                        theatre_name=str(show.get("theatre_name") or ""),
                        show_date=str(show.get("show_date") or ""),
                        show_time=str(show.get("show_time") or ""),
                        format_label=str(show.get("format_label") or ""),
                        newly_opened_groups=newly_opened_groups,
                        current_groups=curr_groups,
                        now_ms=read_ms,
                        seat_url=resolved_seat_url,
                        sender=self._alert_sender,
                    )
                    if sent:
                        alerts_sent += 1

                # Phone relay stays OFF by default unless explicitly opted in.
                if self._should_relay_run(run.run_id) and (
                    not ingest.deduplicated or store.get_last_relay_time(sk) is None
                ):
                    relay_fn = self._relay_sender or send_timeline_relay_if_eligible
                    relayed = await relay_fn(
                        store,
                        self.cfg.notifications,
                        ingest,
                        interval_seconds=self.relay_interval_seconds,
                    )
                    if relayed:
                        relays_sent += 1

            self.catalog.record_heartbeat(run.run_id, now_ms=read_ms)

        # Keep heartbeat fresh for alive SCANNING runs waiting between scheduled refreshes.
        # Re-read health: a run interrupted during this step keeps its single open gap.
        self._keep_heartbeat()

        # Reset crash counter ONLY after a full successful sweep with actual work completed.
        if not had_partial_failure and (movie_loads_done > 0 or seat_reads_done > 0):
            self.consecutive_browser_crashes = 0
            self.crash_alert_sent_in_episode = False

        return MultiStepResult(
            status="OK" if not had_partial_failure else "ERROR",
            movie_pages_loaded=movie_loads_done,
            seat_reads_attempted=seat_reads_done,
            snapshots_written=snapshots_written,
            alerts_sent=alerts_sent,
            relays_sent=relays_sent,
            half_speed=half_speed,
            next_wake_ms=pause_until_ms,
            archive_suggestions=tuple(archive_suggestions),
        )


async def run_multi_movie_sweep(
    cfg: BotConfig,
    entries: Sequence[WatchlistEntry],
    *,
    catalog_path: str | Path = DEFAULT_CATALOG_PATH,
    mode: str | ScanModeSpec = "Balanced",
    once: bool = True,
    phone_relay: bool = False,
    relay_enabled_runs: Collection[str] | None = None,
    relay_interval_seconds: float = RELAY_DEFAULT_INTERVAL_SECONDS,
    profile_dir_override: str | None = None,
    sleep_seconds: float = 60.0,
) -> MultiStepResult:
    """Run the read-only multi-movie sweep using a separate Firefox profile folder."""
    cfg.browser.profile_dir = profile_dir_override or MULTI_FIREFOX_PROFILE_DIR

    with RunCatalog(catalog_path) as catalog:
        async with async_playwright() as p:
            context = await _launch_firefox_context(p, cfg)
            try:
                page = await _get_primary_page(context, cfg)

                async def _movie_loader(entry: WatchlistEntry, _ts: int) -> tuple[str, list[dict[str, Any]]]:
                    return await read_all_show_listings(
                        page, cfg, entry.link, entry.title,
                        date_gate=runner.date_goto_gate(entry.key),
                    )

                async def _seat_reader(
                    _entry: WatchlistEntry,
                    _show: Mapping[str, Any],
                    seat_url: str,
                    _ts: int,
                ) -> tuple[list[dict[str, Any]], str]:
                    return await _read_seat_map_readonly(page, seat_url)

                async def _click_reader(
                    entry: WatchlistEntry,
                    show: Mapping[str, Any],
                    _ts: int,
                ) -> tuple[list[dict[str, Any]], str, str]:
                    return await _read_seat_map_by_click_readonly_entry(
                        page, cfg, entry, show, pause=runner.wait_between_loads,
                        date_gate=runner.date_goto_gate(entry.key),
                    )

                async def _block_alert(reason: str, page_url: str, _ts: int) -> bool:
                    await _save_screenshot(page, cfg, "multi_sweep_captcha")
                    if not cfg.notifications.notify_on_captcha:
                        return False
                    payload = build_captcha_payload(
                        cfg.notifications,
                        reason=reason,
                        page_url=page_url or page.url,
                        mode="multi-sweep",
                    )
                    await send_all_notifications(cfg.notifications, payload, ntfy_sender=send_ntfy)
                    return True

                runner = MultiSweepRunner(
                    catalog,
                    entries,
                    cfg,
                    mode=mode,
                    movie_loader=_movie_loader,
                    seat_reader=_seat_reader,
                    click_reader=_click_reader,
                    block_alert_sender=_block_alert,
                    phone_relay=phone_relay,
                    relay_enabled_runs=relay_enabled_runs,
                    relay_interval_seconds=relay_interval_seconds,
                    max_movie_refreshes_per_step=max(1, resolve_scan_mode(mode).max_movie_pages),
                    max_seat_reads_per_step=6,
                )

                while True:
                    result = await runner.step()
                    if once:
                        return result
                    if result.status == "CRASH":
                        backoff_s = compute_backoff_delay_seconds(
                            5.0, runner.consecutive_browser_crashes, cap_seconds=120.0
                        )
                        await asyncio.sleep(backoff_s)
                        context = await _launch_firefox_context(p, cfg)
                        page = await _get_primary_page(context, cfg)
                        continue
                    if result.status in {"BLOCKED", "BLOCKED_PAUSE"} and result.next_wake_ms:
                        wait_s = max(1.0, (result.next_wake_ms - _now_ms()) / 1000.0)
                        await asyncio.sleep(wait_s)
                        continue
                    await asyncio.sleep(max(1.0, float(sleep_seconds)))
            finally:
                try:
                    await context.close()
                except Exception:  # noqa: BLE001
                    pass


async def _read_seat_map_by_click_readonly_entry(
    page: Page,
    cfg: BotConfig,
    entry: WatchlistEntry,
    show: Mapping[str, Any],
    *,
    pause: Callable[[], Awaitable[None]] | None = None,
    date_gate: DateGotoGate | None = None,
) -> tuple[list[dict[str, Any]], str, str]:
    """Read-only click-to-seat-map fallback matching ``entry``'s exact theatre filter."""
    from src.district_bot import _handle_optional_seat_count_prompt
    from src.seat_scorer import SINGLE_PASS_SEAT_EXTRACT_JS

    movie_url = entry.link
    if not is_district_https_url(movie_url):
        raise ValueError(f"Refusing non-District or insecure movie URL: {movie_url!r}")

    resp = await page.goto(movie_url, wait_until="domcontentloaded")
    await page.wait_for_timeout(1200)
    await _check_page_block_or_transient(page, resp.status if resp else None)

    try:
        await page.wait_for_selector(_DATE_PILL_SELECTOR, timeout=8000)
    except PlaywrightTimeoutError:
        await _check_page_block_or_transient(page)
        return [], "top", ""

    date_label = _clean_space(show.get("date_label"))
    date_href = _clean_space(show.get("date_href"))
    show_date = _clean_space(show.get("show_date"))
    ref_date = datetime.now(IST).date()
    date_pills: list[dict[str, Any]] = await page.evaluate(_EXTRACT_DATES_JS)
    matched_pill = (
        next((p for p in date_pills if date_href and _clean_space(p.get("href")) == date_href), None)
        or next((p for p in date_pills if date_label and _clean_space(p.get("text")) == date_label), None)
        or next(
            (
                p
                for p in date_pills
                if show_date
                and extract_iso_date_from_text_or_href(
                    str(p.get("text") or ""),
                    str(p.get("href") or ""),
                    reference_date=ref_date,
                ) == show_date
            ),
            None,
        )
    )
    if matched_pill is not None:
        try:
            await _open_date(page, cfg, dict(matched_pill), date_gate)
        except DateLoadUnavailable:
            return [], "top", ""
        if not await _date_pill_is_active(page, matched_pill):
            return [], "top", ""  # never click another date's show

    raw_sessions: list[dict[str, Any]] = await page.evaluate(_EXTRACT_SESSIONS_JS)
    matched = _match_entry_session_for_click(raw_sessions, show, entry)
    if matched is None:
        return [], "top", ""
    raw_idx = matched.get("dom_index")
    dom_idx_str = "" if raw_idx is None else str(raw_idx).strip()
    if isinstance(raw_idx, bool) or not re.fullmatch(r"\d+", dom_idx_str):
        return [], "top", ""

    if pause is not None:
        await pause()
    await page.locator(f'[data-bot-show-idx="{dom_idx_str}"]').first.click()
    await page.wait_for_timeout(900)
    await _check_page_block_or_transient(page)

    await _handle_optional_seat_count_prompt(page, 1)
    snapshot: dict[str, Any] = await page.evaluate(SINGLE_PASS_SEAT_EXTRACT_JS)
    raw_seats = list((snapshot or {}).get("seats") or [])
    screen = (snapshot or {}).get("screen") or {}
    screen_pos = str(screen.get("position") or "top")
    page_url = _clean_space(getattr(page, "url", ""))
    resolved_url = page_url if (is_district_https_url(page_url) and "/seat-layout/" in page_url.lower()) else ""
    return raw_seats, screen_pos, resolved_url
