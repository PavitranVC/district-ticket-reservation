"""IMAX release pattern logger, analyzer, and Dec 27 drop-window predictor."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import random
import re
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urljoin

from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError, async_playwright

from src.config import PROJECT_ROOT, BotConfig, NotificationConfig, TargetConfig, is_district_https_url
from src.district_bot import (
    BACKOFF_MAX_SECONDS,
    MAX_BROWSER_RELAUNCH_ATTEMPTS,
    _EXTRACT_DATES_JS,
    _EXTRACT_SESSIONS_JS,
    _PROBE_TRANSIENT_PAGE_JS,
    _TransientPollError,
    _discover_movie_url,
    _get_primary_page,
    _launch_firefox_context,
    _save_screenshot,
    compute_backoff_delay_seconds,
    compute_triangular_jitter_seconds,
    detect_captcha_or_block,
    is_browser_closed_error,
)
from src.matcher import (
    ShowtimeCandidate,
    is_showtime_available,
    match_date_label,
    match_format,
    match_theatre,
    normalize_text,
    parse_time_to_minutes,
)
from src.notifier import (
    NtfyPayload,
    build_captcha_payload,
    build_status_payload,
    close_shared_http_client,
    send_all_notifications,
    send_ntfy,
)


logger = logging.getLogger("ticket_bot.pattern_tracker")

IST = timezone(timedelta(hours=5, minutes=30), name="IST")

DEFAULT_PATTERN_LOG = "./logs/release_pattern.jsonl"
DEFAULT_EVENTS_LOG = "./logs/release_events.jsonl"
DEFAULT_SUMMARY_MD = "./logs/release_pattern_summary.md"
DEFAULT_TARGET_DATE = "2026-12-27"

_MONTH_ABBR_TO_NUM = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_FROMDATE_RE = re.compile(r"fromdate=(\d{4}-\d{2}-\d{2})", re.IGNORECASE)
_ISO_FULL_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_DAY_NUM_RE = re.compile(r"\b(\d{1,2})\b")
_TIME_HHMM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")


class _CaptchaBlockError(Exception):
    """Raised when District.in presents a CAPTCHA, Cloudflare, EdgeSuite, or 403/429 block."""

    def __init__(self, reason: str, page_url: str = "", http_status: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.page_url = page_url
        self.http_status = http_status


@dataclass(frozen=True, slots=True)
class ReleaseEvent:
    """Structured record of a newly observed date or PVR Palazzo IMAX 2D opening."""

    event_type: str  # "NEW_DATE" or "PALAZZO_IMAX_OPENED"
    date_label: str
    observed_at_iso: str
    local_time_hhmm: str
    lead_days: int | None
    date_iso: str | None = None
    palazzo_showtimes: tuple[str, ...] = ()
    imax_theatres: tuple[str, ...] = ()
    total_theatres: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Convert the event into a JSON-serializable dictionary."""
        return {
            "event_type": self.event_type,
            "date_label": self.date_label,
            "date_iso": self.date_iso,
            "observed_at_iso": self.observed_at_iso,
            "local_time_hhmm": self.local_time_hhmm,
            "lead_days": self.lead_days,
            "palazzo_showtimes": list(self.palazzo_showtimes),
            "imax_theatres": list(self.imax_theatres),
            "total_theatres": self.total_theatres,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReleaseEvent:
        """Reconstruct a ``ReleaseEvent`` from a JSON dictionary."""
        raw_lead = data.get("lead_days")
        lead_days = int(raw_lead) if raw_lead is not None else None
        return cls(
            event_type=str(data.get("event_type") or ""),
            date_label=str(data.get("date_label") or ""),
            observed_at_iso=str(data.get("observed_at_iso") or ""),
            local_time_hhmm=str(data.get("local_time_hhmm") or ""),
            lead_days=lead_days,
            date_iso=str(data["date_iso"]) if data.get("date_iso") else None,
            palazzo_showtimes=tuple(str(t) for t in (data.get("palazzo_showtimes") or ())),
            imax_theatres=tuple(str(t) for t in (data.get("imax_theatres") or ())),
            total_theatres=int(data.get("total_theatres") or 0),
        )


@dataclass(slots=True)
class PatternTrackerResult:
    """Outcome summary returned by ``run_pattern_tracker``."""

    success: bool
    reason: str
    polls_completed: int = 0
    events_detected: int = 0
    latest_snapshot: dict[str, Any] | None = None
    prediction: dict[str, Any] | None = None
    velocity_stats: dict[str, Any] | None = None
    recommendations: dict[str, Any] | None = None
    summary_path: str | None = None


def _clean_space(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _default_palazzo_target() -> TargetConfig:
    return TargetConfig(
        movie_names=["Dune: Part Three", "Dune 3", "Dune Messiah", "Dune"],
        format_strict="IMAX 2D",
    )


def parse_iso_to_ist(observed_at_iso: str) -> datetime:
    """Parse an ISO-8601 timestamp string and normalize it to IST (UTC+05:30)."""
    cleaned = str(observed_at_iso or "").strip()
    if cleaned.endswith("Z"):
        cleaned = f"{cleaned[:-1]}+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _format_minutes_hhmm(minutes_since_midnight: int) -> str:
    wrapped = int(minutes_since_midnight) % (24 * 60)
    hh, mm = divmod(wrapped, 60)
    return f"{hh:02d}:{mm:02d}"


def _parse_hhmm_to_minutes(hhmm: str) -> int | None:
    m = _TIME_HHMM_RE.match(str(hhmm or ""))
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh * 60 + mm


def extract_iso_date_from_text_or_href(
    date_text: str,
    href: str = "",
    reference_date: date | None = None,
) -> str | None:
    """Extract a canonical ``YYYY-MM-DD`` date from a date label or District ``fromdate=`` URL."""
    for source, pattern in ((href, _FROMDATE_RE), (date_text, _ISO_FULL_RE), (href, _ISO_FULL_RE)):
        match = pattern.search(str(source or ""))
        if match:
            try:
                return date.fromisoformat(match.group(1)).isoformat()
            except ValueError:
                pass

    cleaned = _clean_space(date_text)
    if not cleaned:
        return None

    scrubbed = re.sub(r"\d{1,2}[:.]\d{2}", " ", cleaned)
    day_matches = [int(m.group(1)) for m in _DAY_NUM_RE.finditer(scrubbed)]
    day_candidates = [d for d in day_matches if 1 <= d <= 31]
    if not day_candidates:
        return None
    day_num = day_candidates[0]

    tokens = normalize_text(scrubbed).split()
    month_num: int | None = None
    for tok in tokens:
        for abbr, num in _MONTH_ABBR_TO_NUM.items():
            if tok == abbr or tok.startswith(abbr):
                month_num = num
                break
        if month_num is not None:
            break

    ref = reference_date or datetime.now(IST).date()

    if month_num is not None:
        year = ref.year
        if ref.month >= 11 and month_num <= 2:
            year += 1
        elif ref.month <= 2 and month_num >= 11:
            year -= 1
        try:
            return date(year, month_num, day_num).isoformat()
        except ValueError:
            return None

    # Day-only labels like "21 Mon" infer the active month (rolling forward at month-end).
    year, month = ref.year, ref.month
    if ref.day - day_num >= 10:
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    try:
        return date(year, month, day_num).isoformat()
    except ValueError:
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
        try:
            return date(year, month, day_num).isoformat()
        except ValueError:
            return None


def resolve_target_iso_date(target: TargetConfig, reference_date: date | None = None) -> str:
    """Resolve a ``TargetConfig``'s target date and month hint into ``YYYY-MM-DD``."""
    hint = f"{target.target_date} {target.target_month_hint or ''}".strip()
    parsed = extract_iso_date_from_text_or_href(hint, reference_date=reference_date)
    return parsed or DEFAULT_TARGET_DATE


def _dedupe_format_label(text: str) -> str:
    cleaned = _clean_space(text)
    if not cleaned:
        return ""
    seen: set[str] = set()
    out: list[str] = []
    for token in cleaned.split(" "):
        key = token.lower()
        if key not in seen:
            seen.add(key)
            out.append(token)
    return " ".join(out)


def _to_candidate(raw: ShowtimeCandidate | Mapping[str, Any]) -> ShowtimeCandidate:
    if isinstance(raw, ShowtimeCandidate):
        return raw
    return ShowtimeCandidate(
        time_text=_clean_space(raw.get("time_text", "")),
        format_text=_clean_space(raw.get("format_text", "")),
        theatre_name=_clean_space(raw.get("theatre_name", "")),
        status_text=_clean_space(raw.get("status_text", "")),
        is_available=bool(raw.get("is_available", True)),
        dom_index=int(raw.get("dom_index", -1)),
        href=raw.get("href"),
    )


def _dedupe_preserve_order(items: Sequence[str], *, sort_chronologically: bool = False) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        cleaned = _clean_space(item)
        if not cleaned:
            continue
        key = normalize_text(cleaned) or cleaned.lower()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    if sort_chronologically:
        out.sort(key=lambda t: (parse_time_to_minutes(t) if parse_time_to_minutes(t) is not None else 9999, t))
    return out


def _lookup_sessions_for_date(
    sessions_by_date: Mapping[str, Sequence[ShowtimeCandidate | Mapping[str, Any]]],
    *,
    date_label: str,
    iso_date: str | None,
    href: str,
    ref_date: date,
) -> Sequence[ShowtimeCandidate | Mapping[str, Any]]:
    for key in (date_label, iso_date or "", href):
        if key and key in sessions_by_date:
            return sessions_by_date[key]

    norm_label = normalize_text(date_label)
    for key, val in sessions_by_date.items():
        if iso_date and extract_iso_date_from_text_or_href(key, reference_date=ref_date) == iso_date:
            return val
        if norm_label and normalize_text(key) == norm_label:
            return val
    return ()


def summarize_page_snapshot(
    dates: Sequence[str | Mapping[str, Any]],
    sessions_by_date: Mapping[str, Sequence[ShowtimeCandidate | Mapping[str, Any]]],
    observed_at_iso: str,
    *,
    target: TargetConfig | None = None,
    movie_title: str = "",
    movie_url: str = "",
) -> dict[str, Any]:
    """Summarize open dates, Chennai theatres, IMAX 2D availability, and Palazzo showtimes."""
    effective_target = target or _default_palazzo_target()
    obs_dt = parse_iso_to_ist(observed_at_iso)
    obs_local_date = obs_dt.date()
    local_time_hhmm = obs_dt.strftime("%H:%M")

    normalized_dates: list[tuple[str, str | None, str]] = []
    seen_keys: set[str] = set()

    def _add_date_spec(raw_text: str, raw_href: str) -> None:
        text = _clean_space(raw_text)
        href = _clean_space(raw_href)
        iso = extract_iso_date_from_text_or_href(text, href, reference_date=obs_local_date)
        label = text or iso or ""
        if not label:
            return
        canon = iso or normalize_text(label)
        if canon in seen_keys:
            return
        seen_keys.add(canon)
        normalized_dates.append((label, iso, href))

    for item in dates:
        if isinstance(item, Mapping):
            _add_date_spec(str(item.get("text") or item.get("date_label") or ""), str(item.get("href") or ""))
        else:
            _add_date_spec(str(item), "")

    for key in sessions_by_date:
        iso = extract_iso_date_from_text_or_href(str(key), reference_date=obs_local_date)
        canon = iso or normalize_text(str(key))
        if canon and canon not in seen_keys:
            _add_date_spec(str(key), "")

    date_summaries: list[dict[str, Any]] = []
    all_theatres_map: dict[str, str] = {}
    all_imax_theatres_map: dict[str, str] = {}
    palazzo_showtimes_by_date: dict[str, list[str]] = {}

    for date_label, iso_date, href in normalized_dates:
        raw_sessions = _lookup_sessions_for_date(
            sessions_by_date,
            date_label=date_label,
            iso_date=iso_date,
            href=href,
            ref_date=obs_local_date,
        )
        candidates = [_to_candidate(s) for s in raw_sessions]

        date_theatres_map: dict[str, str] = {}
        date_imax_map: dict[str, str] = {}
        date_other_imax_map: dict[str, str] = {}
        palazzo_imax_times: list[str] = []
        palazzo_formats: list[str] = []
        palazzo_any_open = False
        palazzo_available_count = 0
        palazzo_total_count = 0
        imax_available_count = 0
        imax_total_count = 0

        for cand in candidates:
            theatre_clean = _clean_space(cand.theatre_name)
            theatre_norm = normalize_text(theatre_clean)
            if theatre_norm:
                date_theatres_map.setdefault(theatre_norm, theatre_clean)
                all_theatres_map.setdefault(theatre_norm, theatre_clean)

            avail = is_showtime_available(cand)
            is_imax_2d = match_format(cand.format_text, "IMAX 2D")
            is_palazzo = match_theatre(theatre_clean, effective_target)

            if avail and is_palazzo:
                palazzo_any_open = True
                if cand.format_text:
                    clean_fmt = _dedupe_format_label(cand.format_text)
                    if clean_fmt:
                        palazzo_formats.append(clean_fmt)

            if is_imax_2d:
                imax_total_count += 1
                if is_palazzo:
                    palazzo_total_count += 1
                if avail:
                    imax_available_count += 1
                    if theatre_norm:
                        date_imax_map.setdefault(theatre_norm, theatre_clean)
                        all_imax_theatres_map.setdefault(theatre_norm, theatre_clean)
                    if is_palazzo:
                        palazzo_available_count += 1
                        palazzo_imax_times.append(cand.time_text)
                    elif theatre_norm:
                        date_other_imax_map.setdefault(theatre_norm, theatre_clean)

        ordered_palazzo_times = _dedupe_preserve_order(palazzo_imax_times, sort_chronologically=True)
        palazzo_showtimes_by_date[date_label] = ordered_palazzo_times

        date_summaries.append(
            {
                "date_label": date_label,
                "iso_date": iso_date,
                "href": href,
                "total_theatres": len(date_theatres_map),
                "theatres": sorted(date_theatres_map.values(), key=str.casefold),
                "imax_2d_open": imax_available_count > 0,
                "imax_2d_theatres": sorted(date_imax_map.values(), key=str.casefold),
                "other_imax_theatres": sorted(date_other_imax_map.values(), key=str.casefold),
                "palazzo_open": palazzo_any_open,
                "palazzo_imax_open": len(ordered_palazzo_times) > 0,
                "palazzo_showtimes": ordered_palazzo_times,
                "palazzo_all_formats": _dedupe_preserve_order(palazzo_formats),
                "palazzo_available_count": palazzo_available_count,
                "palazzo_total_count": palazzo_total_count,
                "imax_available_count": imax_available_count,
                "imax_total_count": imax_total_count,
                "total_sessions": len(candidates),
                "imax_2d_sessions": imax_available_count,
            }
        )

    return {
        "observed_at_iso": observed_at_iso,
        "local_date": obs_local_date.isoformat(),
        "local_time_hhmm": local_time_hhmm,
        "movie_title": _clean_space(movie_title),
        "movie_url": _clean_space(movie_url),
        "open_dates": [d["date_label"] for d in date_summaries],
        "open_iso_dates": [d["iso_date"] for d in date_summaries if d["iso_date"]],
        "total_theatres": len(all_theatres_map),
        "theatres": sorted(all_theatres_map.values(), key=str.casefold),
        "imax_2d_open": any(d["imax_2d_open"] for d in date_summaries),
        "imax_2d_theatres": sorted(all_imax_theatres_map.values(), key=str.casefold),
        "palazzo_open": any(d["palazzo_open"] for d in date_summaries),
        "palazzo_imax_open": any(d["palazzo_imax_open"] for d in date_summaries),
        "palazzo_available_count": sum(d["palazzo_available_count"] for d in date_summaries),
        "palazzo_total_count": sum(d["palazzo_total_count"] for d in date_summaries),
        "imax_available_count": sum(d["imax_available_count"] for d in date_summaries),
        "imax_total_count": sum(d["imax_total_count"] for d in date_summaries),
        "palazzo_showtimes_by_date": palazzo_showtimes_by_date,
        "dates": date_summaries,
    }


def _extract_date_entries_from_snapshot(
    snapshot: Mapping[str, Any],
    reference_date: date,
) -> list[dict[str, Any]]:
    raw_dates = snapshot.get("dates")
    if isinstance(raw_dates, Sequence) and not isinstance(raw_dates, (str, bytes)):
        entries: list[dict[str, Any]] = []
        for item in raw_dates:
            if not isinstance(item, Mapping):
                continue
            label = _clean_space(item.get("date_label") or item.get("text") or item.get("iso_date") or "")
            iso = item.get("iso_date") or extract_iso_date_from_text_or_href(
                label, str(item.get("href") or ""), reference_date=reference_date
            )
            entries.append(
                {
                    "date_label": label or (iso or ""),
                    "iso_date": iso,
                    "palazzo_imax_open": bool(item.get("palazzo_imax_open")),
                    "palazzo_showtimes": list(item.get("palazzo_showtimes") or ()),
                    "imax_2d_theatres": list(item.get("imax_2d_theatres") or ()),
                    "total_theatres": int(item.get("total_theatres") or 0),
                }
            )
        return entries

    # Minimal fallback if caller built a compact dict with open_dates / palazzo_showtimes_by_date
    showtimes_map = snapshot.get("palazzo_showtimes_by_date") or {}
    entries = []
    for raw_label in snapshot.get("open_dates") or showtimes_map.keys():
        label = _clean_space(raw_label)
        iso = extract_iso_date_from_text_or_href(label, reference_date=reference_date)
        times = list(showtimes_map.get(label) or ())
        entries.append(
            {
                "date_label": label,
                "iso_date": iso,
                "palazzo_imax_open": bool(times),
                "palazzo_showtimes": times,
                "imax_2d_theatres": list(snapshot.get("imax_2d_theatres") or ()),
                "total_theatres": int(snapshot.get("total_theatres") or 0),
            }
        )
    return entries


def _compute_lead_days(date_iso: str | None, obs_local_date: date) -> int | None:
    if not date_iso:
        return None
    try:
        return (date.fromisoformat(date_iso) - obs_local_date).days
    except ValueError:
        return None


def diff_snapshots(
    prev_snapshot: Mapping[str, Any] | None,
    curr_snapshot: Mapping[str, Any],
    observed_at_iso: str,
) -> list[ReleaseEvent]:
    """Detect newly opened dates and newly opened PVR Palazzo IMAX 2D drops between snapshots."""
    if prev_snapshot is None:
        return []

    obs_dt = parse_iso_to_ist(observed_at_iso)
    obs_local_date = obs_dt.date()
    local_time_hhmm = obs_dt.strftime("%H:%M")

    prev_ref_date = obs_local_date
    if prev_snapshot.get("observed_at_iso"):
        try:
            prev_ref_date = parse_iso_to_ist(str(prev_snapshot["observed_at_iso"])).date()
        except ValueError:
            prev_ref_date = obs_local_date

    prev_entries = _extract_date_entries_from_snapshot(prev_snapshot, prev_ref_date)
    curr_entries = _extract_date_entries_from_snapshot(curr_snapshot, obs_local_date)

    prev_by_key: dict[str, dict[str, Any]] = {}
    for entry in prev_entries:
        key = entry["iso_date"] or normalize_text(entry["date_label"])
        if key:
            prev_by_key[key] = entry

    events: list[ReleaseEvent] = []
    for curr in curr_entries:
        key = curr["iso_date"] or normalize_text(curr["date_label"])
        if not key:
            continue
        prev = prev_by_key.get(key)
        lead_days = _compute_lead_days(curr["iso_date"], obs_local_date)
        palazzo_times = tuple(str(t) for t in curr["palazzo_showtimes"])
        imax_theatres = tuple(str(t) for t in curr["imax_2d_theatres"])
        total_theatres = int(curr["total_theatres"])

        if prev is None:
            events.append(
                ReleaseEvent(
                    event_type="NEW_DATE",
                    date_label=curr["date_label"],
                    observed_at_iso=observed_at_iso,
                    local_time_hhmm=local_time_hhmm,
                    lead_days=lead_days,
                    date_iso=curr["iso_date"],
                    palazzo_showtimes=palazzo_times,
                    imax_theatres=imax_theatres,
                    total_theatres=total_theatres,
                )
            )
            if curr["palazzo_imax_open"]:
                events.append(
                    ReleaseEvent(
                        event_type="PALAZZO_IMAX_OPENED",
                        date_label=curr["date_label"],
                        observed_at_iso=observed_at_iso,
                        local_time_hhmm=local_time_hhmm,
                        lead_days=lead_days,
                        date_iso=curr["iso_date"],
                        palazzo_showtimes=palazzo_times,
                        imax_theatres=imax_theatres,
                        total_theatres=total_theatres,
                    )
                )
        elif not prev["palazzo_imax_open"] and curr["palazzo_imax_open"]:
            events.append(
                ReleaseEvent(
                    event_type="PALAZZO_IMAX_OPENED",
                    date_label=curr["date_label"],
                    observed_at_iso=observed_at_iso,
                    local_time_hhmm=local_time_hhmm,
                    lead_days=lead_days,
                    date_iso=curr["iso_date"],
                    palazzo_showtimes=palazzo_times,
                    imax_theatres=imax_theatres,
                    total_theatres=total_theatres,
                )
            )

    return events


def _coerce_event(raw: ReleaseEvent | Mapping[str, Any]) -> ReleaseEvent:
    return raw if isinstance(raw, ReleaseEvent) else ReleaseEvent.from_dict(raw)


def _median_int(values: Sequence[int]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def predict_release_window(
    events: Sequence[ReleaseEvent | Mapping[str, Any]],
    target_date: str = DEFAULT_TARGET_DATE,
) -> dict[str, Any]:
    """Predict when ``target_date`` (Dec 27) will open from observed release events."""
    target_iso = extract_iso_date_from_text_or_href(target_date) or DEFAULT_TARGET_DATE
    target_dt = date.fromisoformat(target_iso)

    coerced = [_coerce_event(ev) for ev in events]
    palazzo_events = [ev for ev in coerced if ev.event_type == "PALAZZO_IMAX_OPENED"]
    new_date_events = [ev for ev in coerced if ev.event_type == "NEW_DATE"]

    if palazzo_events:
        selected = palazzo_events
        source_type: str | None = "PALAZZO_IMAX_OPENED"
    elif new_date_events:
        selected = new_date_events
        source_type = "NEW_DATE"
    else:
        return {
            "has_prediction": False,
            "status": "collecting_baseline",
            "target_date": target_iso,
            "source_event_type": None,
            "sample_count": 0,
            "drop_batch_count": 0,
            "palazzo_event_count": 0,
            "new_date_event_count": 0,
            "earliest_time_hhmm": None,
            "latest_time_hhmm": None,
            "median_time_hhmm": None,
            "time_window_start_hhmm": None,
            "time_window_end_hhmm": None,
            "median_window_start_hhmm": None,
            "median_window_end_hhmm": None,
            "min_lead_days": None,
            "max_lead_days": None,
            "median_lead_days": None,
            "predicted_open_start_date": None,
            "predicted_open_end_date": None,
            "predicted_open_median_date": None,
            "message": "Collecting baseline — no new drop observed yet",
        }

    # Deduplicate same-poll multi-date batch drops for time-of-day distribution.
    drop_minutes_by_batch: dict[tuple[str, str], int] = {}
    fallback_minutes: list[int] = []
    lead_days_list: list[int] = []

    for ev in selected:
        hhmm = ev.local_time_hhmm
        obs_dt: datetime | None = None
        if ev.observed_at_iso:
            try:
                obs_dt = parse_iso_to_ist(ev.observed_at_iso)
                if not hhmm:
                    hhmm = obs_dt.strftime("%H:%M")
            except ValueError:
                obs_dt = None

        mins = _parse_hhmm_to_minutes(hhmm)
        if mins is not None:
            if ev.observed_at_iso:
                drop_minutes_by_batch[(ev.observed_at_iso, hhmm)] = mins
            else:
                fallback_minutes.append(mins)

        lead = ev.lead_days
        if lead is None and obs_dt is not None:
            ev_iso = ev.date_iso or extract_iso_date_from_text_or_href(ev.date_label, reference_date=obs_dt.date())
            lead = _compute_lead_days(ev_iso, obs_dt.date())
        if lead is not None:
            lead_days_list.append(int(lead))

    time_samples = list(drop_minutes_by_batch.values()) + fallback_minutes

    earliest_hhmm: str | None = None
    latest_hhmm: str | None = None
    median_hhmm: str | None = None
    win_start_hhmm: str | None = None
    win_end_hhmm: str | None = None
    med_start_hhmm: str | None = None
    med_end_hhmm: str | None = None

    if time_samples:
        earliest_min = min(time_samples)
        latest_min = max(time_samples)
        median_min = round(_median_int(time_samples))
        earliest_hhmm = _format_minutes_hhmm(earliest_min)
        latest_hhmm = _format_minutes_hhmm(latest_min)
        median_hhmm = _format_minutes_hhmm(median_min)
        win_start_hhmm = _format_minutes_hhmm(earliest_min - 30)
        win_end_hhmm = _format_minutes_hhmm(latest_min + 30)
        med_start_hhmm = _format_minutes_hhmm(median_min - 30)
        med_end_hhmm = _format_minutes_hhmm(median_min + 30)

    min_lead: int | None = None
    max_lead: int | None = None
    median_lead: int | float | None = None
    pred_start_date: str | None = None
    pred_end_date: str | None = None
    pred_med_date: str | None = None

    if lead_days_list:
        min_lead = min(lead_days_list)
        max_lead = max(lead_days_list)
        raw_med_lead = _median_int(lead_days_list)
        median_lead = int(raw_med_lead) if raw_med_lead.is_integer() else raw_med_lead
        pred_start_date = (target_dt - timedelta(days=max_lead)).isoformat()
        pred_end_date = (target_dt - timedelta(days=min_lead)).isoformat()
        pred_med_date = (target_dt - timedelta(days=round(raw_med_lead))).isoformat()

    source_note = (
        f"{len(selected)} PALAZZO_IMAX_OPENED drop(s)"
        if source_type == "PALAZZO_IMAX_OPENED"
        else f"{len(selected)} NEW_DATE drop(s) (fallback — awaiting Palazzo IMAX drop)"
    )
    if pred_start_date and pred_end_date:
        if pred_start_date == pred_end_date:
            date_phrase = f"on {pred_start_date} (lead {min_lead}d)"
        else:
            date_phrase = f"between {pred_start_date} and {pred_end_date} (lead {min_lead}-{max_lead}d)"
    else:
        date_phrase = "date window pending lead-day data"

    if win_start_hhmm and win_end_hhmm:
        time_phrase = f"around {win_start_hhmm}-{win_end_hhmm} IST (median {median_hhmm} IST)"
    else:
        time_phrase = "time window pending"

    message = f"Based on {source_note}: expected {target_iso} opening {date_phrase}, {time_phrase}."

    return {
        "has_prediction": True,
        "status": "predicted",
        "target_date": target_iso,
        "source_event_type": source_type,
        "sample_count": len(selected),
        "drop_batch_count": len(time_samples),
        "palazzo_event_count": len(palazzo_events),
        "new_date_event_count": len(new_date_events),
        "earliest_time_hhmm": earliest_hhmm,
        "latest_time_hhmm": latest_hhmm,
        "median_time_hhmm": median_hhmm,
        "time_window_start_hhmm": win_start_hhmm,
        "time_window_end_hhmm": win_end_hhmm,
        "median_window_start_hhmm": med_start_hhmm,
        "median_window_end_hhmm": med_end_hhmm,
        "min_lead_days": min_lead,
        "max_lead_days": max_lead,
        "median_lead_days": median_lead,
        "predicted_open_start_date": pred_start_date,
        "predicted_open_end_date": pred_end_date,
        "predicted_open_median_date": pred_med_date,
        "message": message,
    }


def _snapshot_has_target_palazzo_imax(snapshot: Mapping[str, Any] | None, target_iso: str) -> bool:
    if not snapshot:
        return False
    for entry in snapshot.get("dates") or ():
        if not isinstance(entry, Mapping):
            continue
        if not entry.get("palazzo_imax_open"):
            continue
        if entry.get("iso_date") == target_iso or match_date_label(
            str(entry.get("date_label") or ""), target_iso
        ):
            return True
    return False


def _extract_movie_id(url: str) -> str | None:
    match = re.search(r"-MV(\d+)", str(url or ""), re.IGNORECASE)
    return match.group(1) if match else None


def _series_velocity(points: Sequence[tuple[datetime, int, int]]) -> tuple[float | None, float | None, float]:
    """Compute (slots_filled_per_hour, minutes_to_50pct_full, peak_fill_ratio) for a date series."""
    valid = [(dt, max(0, int(avail)), max(0, int(total))) for dt, avail, total in points if int(total) > 0]
    if not valid:
        return None, None, 0.0

    first_dt, first_avail, first_total = valid[0]
    last_dt, last_avail, last_total = valid[-1]
    first_filled = max(0, first_total - first_avail)
    last_filled = max(0, last_total - last_avail)
    peak_fill_ratio = max(max(0, tot - av) / tot for _, av, tot in valid)

    elapsed_hours = (last_dt - first_dt).total_seconds() / 3600.0
    rate: float | None = None
    if elapsed_hours > 0:
        filled_delta = max(0, last_filled - first_filled)
        rate = round(filled_delta / elapsed_hours, 2)

    half_minutes: float | None = None
    if first_avail / first_total > 0.5:
        for obs_dt, avail, total in valid[1:]:
            if avail / total <= 0.5:
                half_minutes = round(max(0.0, (obs_dt - first_dt).total_seconds() / 60.0), 1)
                break

    return rate, half_minutes, round(peak_fill_ratio, 4)


def _classify_demand_tier(
    *,
    slots_filled_per_hour: float | None,
    minutes_to_50pct_full: float | None,
    peak_fill_ratio: float,
) -> str:
    if (
        (minutes_to_50pct_full is not None and minutes_to_50pct_full <= 30.0)
        or (slots_filled_per_hour is not None and slots_filled_per_hour >= 4.0)
        or peak_fill_ratio >= 0.80
    ):
        return "HIGH_DEMAND"
    if (
        (minutes_to_50pct_full is not None and minutes_to_50pct_full <= 120.0)
        or (slots_filled_per_hour is not None and slots_filled_per_hour >= 1.5)
        or peak_fill_ratio >= 0.50
    ):
        return "FAST"
    if (
        (minutes_to_50pct_full is not None and minutes_to_50pct_full <= 360.0)
        or (slots_filled_per_hour is not None and slots_filled_per_hour >= 0.25)
        or peak_fill_ratio >= 0.20
    ):
        return "MODERATE"
    return "LOW"


def analyze_booking_velocity(snapshots: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Analyze how quickly Palazzo IMAX 2D and overall Chennai IMAX 2D showtimes fill up."""
    ordered: list[tuple[datetime, Mapping[str, Any]]] = []
    for snap in snapshots:
        raw_iso = str(snap.get("observed_at_iso") or "").strip()
        if not raw_iso:
            continue
        try:
            ordered.append((parse_iso_to_ist(raw_iso), snap))
        except ValueError:
            continue

    ordered.sort(key=lambda item: item[0])
    if not ordered:
        return {
            "snapshot_count": 0,
            "observation_span_minutes": 0.0,
            "demand_tier": "LOW",
            "palazzo_slots_filled_per_hour": None,
            "palazzo_minutes_to_50pct_full": None,
            "imax_slots_filled_per_hour": None,
            "imax_minutes_to_50pct_full": None,
            "slots_filled_per_hour": None,
            "minutes_to_50pct_full": None,
            "latest_palazzo_available": 0,
            "latest_palazzo_total": 0,
            "latest_imax_available": 0,
            "latest_imax_total": 0,
            "peak_fill_ratio": 0.0,
            "per_date": [],
            "summary": "No snapshots recorded yet; demand tier defaults to LOW.",
        }

    span_minutes = round(max(0.0, (ordered[-1][0] - ordered[0][0]).total_seconds() / 60.0), 1)
    by_date_label: dict[str, str] = {}
    by_date_iso: dict[str, str | None] = {}
    palazzo_series: dict[str, list[tuple[datetime, int, int]]] = {}
    imax_series: dict[str, list[tuple[datetime, int, int]]] = {}

    for obs_dt, snap in ordered:
        for entry in snap.get("dates") or ():
            if not isinstance(entry, Mapping):
                continue
            label = _clean_space(entry.get("date_label") or entry.get("iso_date") or "")
            iso = entry.get("iso_date")
            key = str(iso or normalize_text(label))
            if not key:
                continue
            by_date_label[key] = label or str(iso)
            by_date_iso[key] = str(iso) if iso else None

            pal_avail = entry.get("palazzo_available_count")
            if pal_avail is None:
                pal_avail = len(entry.get("palazzo_showtimes") or ())
            pal_total = entry.get("palazzo_total_count")
            if pal_total is None:
                pal_total = pal_avail

            imax_avail = entry.get("imax_available_count")
            if imax_avail is None:
                imax_avail = int(entry.get("imax_2d_sessions") or 0)
            imax_total = entry.get("imax_total_count")
            if imax_total is None:
                imax_total = imax_avail

            palazzo_series.setdefault(key, []).append((obs_dt, int(pal_avail), int(pal_total)))
            imax_series.setdefault(key, []).append((obs_dt, int(imax_avail), int(imax_total)))

    per_date: list[dict[str, Any]] = []
    pal_rates: list[float] = []
    pal_halfs: list[float] = []
    imax_rates: list[float] = []
    imax_halfs: list[float] = []
    peak_ratios: list[float] = []

    for key in by_date_label:
        p_rate, p_half, p_peak = _series_velocity(palazzo_series.get(key, ()))
        i_rate, i_half, i_peak = _series_velocity(imax_series.get(key, ()))
        if p_rate is not None:
            pal_rates.append(p_rate)
        if p_half is not None:
            pal_halfs.append(p_half)
        if i_rate is not None:
            imax_rates.append(i_rate)
        if i_half is not None:
            imax_halfs.append(i_half)
        if palazzo_series.get(key):
            _, latest_pa, latest_pt = palazzo_series[key][-1]
        else:
            latest_pa, latest_pt = 0, 0
        if imax_series.get(key):
            _, latest_ia, latest_it = imax_series[key][-1]
        else:
            latest_ia, latest_it = 0, 0
        if latest_pt > 0:
            peak_ratios.append(p_peak)
        elif latest_it > 0:
            peak_ratios.append(i_peak)

        per_date.append(
            {
                "date_label": by_date_label[key],
                "iso_date": by_date_iso[key],
                "palazzo_available_count": latest_pa,
                "palazzo_total_count": latest_pt,
                "imax_available_count": latest_ia,
                "imax_total_count": latest_it,
                "palazzo_slots_filled_per_hour": p_rate,
                "palazzo_minutes_to_50pct_full": p_half,
                "imax_slots_filled_per_hour": i_rate,
                "imax_minutes_to_50pct_full": i_half,
            }
        )

    palazzo_rate = max(pal_rates) if pal_rates else None
    palazzo_half = min(pal_halfs) if pal_halfs else None
    imax_rate = max(imax_rates) if imax_rates else None
    imax_half = min(imax_halfs) if imax_halfs else None

    primary_rate = palazzo_rate if palazzo_rate is not None else imax_rate
    primary_half = palazzo_half if palazzo_half is not None else imax_half
    peak_fill_ratio = max(peak_ratios) if peak_ratios else 0.0

    demand_tier = _classify_demand_tier(
        slots_filled_per_hour=primary_rate,
        minutes_to_50pct_full=primary_half,
        peak_fill_ratio=peak_fill_ratio,
    )

    latest_snap = ordered[-1][1]
    latest_dates = [d for d in (latest_snap.get("dates") or ()) if isinstance(d, Mapping)]
    latest_pal_avail = sum(
        int(d.get("palazzo_available_count") if d.get("palazzo_available_count") is not None else len(d.get("palazzo_showtimes") or ()))
        for d in latest_dates
    )
    latest_pal_total = sum(
        int(d.get("palazzo_total_count") if d.get("palazzo_total_count") is not None else len(d.get("palazzo_showtimes") or ()))
        for d in latest_dates
    )
    latest_imax_avail = sum(
        int(d.get("imax_available_count") if d.get("imax_available_count") is not None else (d.get("imax_2d_sessions") or 0))
        for d in latest_dates
    )
    latest_imax_total = sum(
        int(d.get("imax_total_count") if d.get("imax_total_count") is not None else (d.get("imax_2d_sessions") or 0))
        for d in latest_dates
    )

    rate_note = f"{primary_rate:.2f} slots/hr" if primary_rate is not None else "n/a (need >=2 polls)"
    half_note = f"{primary_half:.1f} min to 50% full" if primary_half is not None else "not yet >=50% filled after drop"
    summary = (
        f"Demand tier: {demand_tier} | Palazzo IMAX open {latest_pal_avail}/{latest_pal_total}, "
        f"Chennai IMAX open {latest_imax_avail}/{latest_imax_total} | fill rate: {rate_note} | {half_note}."
    )

    return {
        "snapshot_count": len(ordered),
        "observation_span_minutes": span_minutes,
        "demand_tier": demand_tier,
        "palazzo_slots_filled_per_hour": palazzo_rate,
        "palazzo_minutes_to_50pct_full": palazzo_half,
        "imax_slots_filled_per_hour": imax_rate,
        "imax_minutes_to_50pct_full": imax_half,
        "slots_filled_per_hour": primary_rate,
        "minutes_to_50pct_full": primary_half,
        "latest_palazzo_available": latest_pal_avail,
        "latest_palazzo_total": latest_pal_total,
        "latest_imax_available": latest_imax_avail,
        "latest_imax_total": latest_imax_total,
        "peak_fill_ratio": peak_fill_ratio,
        "per_date": per_date,
        "summary": summary,
    }


def recommend_bot_settings(
    prediction: Mapping[str, Any] | None,
    velocity_stats: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Recommend Firefox extension & Python bot polling, window, and auto-rebook settings."""
    pred = prediction or {}
    vel = velocity_stats or {}
    tier = str(vel.get("demand_tier") or "LOW").upper()
    if tier not in {"LOW", "MODERATE", "FAST", "HIGH_DEMAND"}:
        tier = "LOW"

    cadence_by_tier = {
        "HIGH_DEMAND": (45, 60, 15, 25, 30, True),
        "FAST": (60, 90, 20, 35, 20, True),
        "MODERATE": (90, 150, 30, 45, 15, True),
        "LOW": (120, 240, 45, 60, 15, True),
    }
    normal_min, normal_max, burst_min, burst_max, time_window_mins, auto_rebook = cadence_by_tier[tier]

    burst_start: str | None = None
    burst_end: str | None = None
    if pred.get("has_prediction"):
        earliest_min = _parse_hhmm_to_minutes(str(pred.get("earliest_time_hhmm") or ""))
        latest_min = _parse_hhmm_to_minutes(str(pred.get("latest_time_hhmm") or ""))
        if earliest_min is not None and latest_min is not None:
            burst_start = _format_minutes_hhmm(earliest_min - 15)
            burst_end = _format_minutes_hhmm(latest_min + 15)

    drop_window_label = (
        f"{burst_start}-{burst_end} IST" if burst_start and burst_end else "Pending drop prediction"
    )
    pred_start_date = pred.get("predicted_open_start_date")
    pred_end_date = pred.get("predicted_open_end_date")

    if tier == "HIGH_DEMAND":
        rationale = (
            "Rapid sell-out velocity detected: widen timeWindowMinutes to 30m for adjacent afternoon backup, "
            "keep autoRebookOnExpire=true, and tighten jitter to 15-25s inside [predicted_drop - 15m .. +15m]."
        )
    elif tier == "FAST":
        rationale = (
            "Fast booking velocity: use 20-35s jitter inside the predicted drop window, 60-90s outside, "
            "20m showtime flexibility, and autoRebookOnExpire=true."
        )
    elif tier == "MODERATE":
        rationale = (
            "Moderate fill speed: stay stealthy at 90-150s normally, step up to 30-45s in the predicted drop window, "
            "keep +/-15m showtime window and autoRebookOnExpire=true."
        )
    else:
        rationale = (
            "Low/baseline fill velocity: use gentle 120-240s normal jitter (45-60s during predicted drop window), "
            "+/-15m showtime window, and autoRebookOnExpire=true."
        )

    return {
        "demand_tier": tier,
        "has_drop_window": bool(burst_start and burst_end),
        "burst_window_start_hhmm": burst_start,
        "burst_window_end_hhmm": burst_end,
        "predicted_drop_date_start": pred_start_date,
        "predicted_drop_date_end": pred_end_date,
        "normal_hours": {
            "jitterMin": normal_min,
            "jitterMax": normal_max,
            "jitterMinSeconds": normal_min,
            "jitterMaxSeconds": normal_max,
            "min_interval_seconds": float(normal_min),
            "max_interval_seconds": float(normal_max),
        },
        "drop_window": {
            "window_ist": drop_window_label,
            "jitterMin": burst_min,
            "jitterMax": burst_max,
            "jitterMinSeconds": burst_min,
            "jitterMaxSeconds": burst_max,
            "min_interval_seconds": float(burst_min),
            "max_interval_seconds": float(burst_max),
        },
        "timeWindowMinutes": time_window_mins,
        "autoRebookOnExpire": auto_rebook,
        "firefox_extension": {
            "jitterMinSeconds": burst_min if (burst_start and burst_end) else normal_min,
            "jitterMaxSeconds": burst_max if (burst_start and burst_end) else normal_max,
            "normalJitterMinSeconds": normal_min,
            "normalJitterMaxSeconds": normal_max,
            "burstJitterMinSeconds": burst_min,
            "burstJitterMaxSeconds": burst_max,
            "timeWindowMinutes": time_window_mins,
            "autoRebookOnExpire": auto_rebook,
        },
        "python_bot": {
            "normal_min_interval_seconds": float(normal_min),
            "normal_max_interval_seconds": float(normal_max),
            "burst_min_interval_seconds": float(burst_min),
            "burst_max_interval_seconds": float(burst_max),
            "time_window_minutes_before": time_window_mins,
            "time_window_minutes_after": time_window_mins,
            "auto_rebook_on_expire": auto_rebook,
        },
        "rationale": rationale,
    }


def format_pattern_summary_markdown(
    latest_snapshot: Mapping[str, Any] | None,
    events: Sequence[ReleaseEvent | Mapping[str, Any]],
    prediction: Mapping[str, Any],
    *,
    velocity_stats: Mapping[str, Any] | None = None,
    recommendations: Mapping[str, Any] | None = None,
    output_path: str | Path | None = None,
) -> str:
    """Format a readable Markdown release pattern, velocity, recommendation, and Dec 27 report."""
    target_iso = str(prediction.get("target_date") or DEFAULT_TARGET_DATE)
    coerced_events = [_coerce_event(ev) for ev in events]
    effective_velocity = (
        velocity_stats
        if velocity_stats is not None
        else analyze_booking_velocity([latest_snapshot] if latest_snapshot else [])
    )
    effective_recs = (
        recommendations
        if recommendations is not None
        else recommend_bot_settings(prediction, effective_velocity)
    )

    lines: list[str] = ["# IMAX Release Pattern Tracker — Summary", ""]

    if latest_snapshot:
        movie_title = _clean_space(latest_snapshot.get("movie_title")) or "Dune: Part Three"
        observed_iso = str(latest_snapshot.get("observed_at_iso") or "")
        local_date = str(latest_snapshot.get("local_date") or "")
        local_time = str(latest_snapshot.get("local_time_hhmm") or "")
        target_open = _snapshot_has_target_palazzo_imax(latest_snapshot, target_iso)
        status_label = f"OPEN at PVR Palazzo IMAX 2D" if target_open else "Not yet open at PVR Palazzo IMAX 2D"

        lines.extend(
            [
                f"- **Movie**: {movie_title}",
                f"- **Last Checked (IST)**: `{local_date} {local_time}` (`{observed_iso}`)",
                f"- **Target Date (`{target_iso}`)**: **{status_label}**",
                f"- **Open Dates**: {', '.join(latest_snapshot.get('open_dates') or []) or 'None'}",
                f"- **Total Chennai Theatres Listed**: {latest_snapshot.get('total_theatres', 0)}",
                f"- **IMAX 2D Open Overall**: {'Yes' if latest_snapshot.get('imax_2d_open') else 'No'}"
                + (
                    f" ({'; '.join(latest_snapshot.get('imax_2d_theatres') or [])})"
                    if latest_snapshot.get("imax_2d_theatres")
                    else ""
                ),
                f"- **PVR Palazzo (`IMAX 2D`) Open**: {'Yes' if latest_snapshot.get('palazzo_imax_open') else 'No'}",
                "",
            ]
        )
    else:
        lines.extend(
            [
                f"- **Target Date (`{target_iso}`)**: Awaiting first snapshot",
                "- **Last Checked**: Never",
                "",
            ]
        )

    lines.extend(["## Dec 27 Release Window Prediction", ""])
    lines.append(f"**{prediction.get('message') or 'Collecting baseline — no new drop observed yet'}**")
    lines.append("")

    if prediction.get("has_prediction"):
        min_lead = prediction.get("min_lead_days")
        max_lead = prediction.get("max_lead_days")
        lead_str = (
            f"{min_lead} day(s)"
            if min_lead is not None and min_lead == max_lead
            else f"{min_lead}..{max_lead} days (median {prediction.get('median_lead_days')}d)"
            if min_lead is not None
            else "N/A"
        )
        pred_start = prediction.get("predicted_open_start_date")
        pred_end = prediction.get("predicted_open_end_date")
        pred_date_str = (
            pred_start
            if pred_start and pred_start == pred_end
            else f"{pred_start} to {pred_end}"
            if pred_start and pred_end
            else "Pending"
        )
        lines.extend(
            [
                f"- **Signal Source**: `{prediction.get('source_event_type')}` ({prediction.get('sample_count')} event(s) across {prediction.get('drop_batch_count')} drop(s))",
                f"- **Observed Drop Times (IST)**: `{prediction.get('earliest_time_hhmm')}` .. `{prediction.get('latest_time_hhmm')}` (median `{prediction.get('median_time_hhmm')}`)",
                f"- **Estimated Time Window (±30 min buffer)**: `{prediction.get('time_window_start_hhmm')}` – `{prediction.get('time_window_end_hhmm')} IST`",
                f"- **Advance Lead Days**: {lead_str}",
                f"- **Predicted `{target_iso}` Drop Window**: **{pred_date_str}** around **{prediction.get('time_window_start_hhmm')}–{prediction.get('time_window_end_hhmm')} IST**",
                "",
            ]
        )

    if latest_snapshot and latest_snapshot.get("dates"):
        lines.extend(
            [
                "## Latest Open Dates & Chennai Theatre Comparison",
                "",
                "| Date | ISO Date | Theatres | IMAX Open/Total | Other Chennai IMAX | Palazzo Open/Total | Palazzo Showtimes |",
                "| :--- | :--- | :---: | :---: | :--- | :---: | :--- |",
            ]
        )
        for entry in latest_snapshot["dates"]:
            iso_col = entry.get("iso_date") or "-"
            theatres_cnt = entry.get("total_theatres", 0)
            imax_avail = entry.get("imax_available_count")
            if imax_avail is None:
                imax_avail = int(entry.get("imax_2d_sessions") or 0)
            imax_tot = entry.get("imax_total_count")
            if imax_tot is None:
                imax_tot = imax_avail
            imax_cell = f"{'Yes' if entry.get('imax_2d_open') else 'No'} ({imax_avail}/{imax_tot})"
            other_imax = ", ".join(entry.get("other_imax_theatres") or []) or "-"
            pal_avail = entry.get("palazzo_available_count")
            if pal_avail is None:
                pal_avail = len(entry.get("palazzo_showtimes") or ())
            pal_tot = entry.get("palazzo_total_count")
            if pal_tot is None:
                pal_tot = pal_avail
            pal_cell = f"{'Yes' if entry.get('palazzo_imax_open') else 'No'} ({pal_avail}/{pal_tot})"
            palazzo_times = ", ".join(entry.get("palazzo_showtimes") or []) or "-"
            lines.append(
                f"| {entry.get('date_label', '')} | {iso_col} | {theatres_cnt} | {imax_cell} | {other_imax} | {pal_cell} | {palazzo_times} |"
            )
        lines.append("")

    rate_val = effective_velocity.get("slots_filled_per_hour")
    half_val = effective_velocity.get("minutes_to_50pct_full")
    rate_disp = f"{rate_val:.2f} slots/hr" if rate_val is not None else "Pending (>=2 polls)"
    half_disp = f"{half_val:.1f} min" if half_val is not None else "Not yet reached"
    lines.extend(
        [
            "## Booking Velocity & Demand Tier",
            "",
            f"- **Demand Tier**: `{effective_velocity.get('demand_tier', 'LOW')}`",
            f"- **Palazzo IMAX 2D Availability**: `{effective_velocity.get('latest_palazzo_available', 0)}/{effective_velocity.get('latest_palazzo_total', 0)}` open slots",
            f"- **Chennai IMAX 2D Overall**: `{effective_velocity.get('latest_imax_available', 0)}/{effective_velocity.get('latest_imax_total', 0)}` open slots",
            f"- **Fill Speed**: `{rate_disp}` | **Time to 50% Full**: `{half_disp}`",
            "",
        ]
    )

    norm_cfg = effective_recs.get("normal_hours") or {}
    drop_cfg = effective_recs.get("drop_window") or {}
    lines.extend(
        [
            "## Recommended Bot & Firefox Extension Settings",
            "",
            f"- **Normal Hours Polling (`jitterMin` / `jitterMax`)**: `{norm_cfg.get('jitterMin')}s` – `{norm_cfg.get('jitterMax')}s`",
            f"- **Predicted Drop Window (`[predicted_drop - 15m .. +15m]`)**: `{drop_cfg.get('window_ist')}` -> `jitterMin={drop_cfg.get('jitterMin')}s`, `jitterMax={drop_cfg.get('jitterMax')}s`",
            f"- **Showtime Window (`timeWindowMinutes`)**: `±{effective_recs.get('timeWindowMinutes')} min`",
            f"- **Auto-Rebook on Hold Expiry (`autoRebookOnExpire`)**: `{str(effective_recs.get('autoRebookOnExpire')).lower()}`",
            f"- **Guidance**: {effective_recs.get('rationale', '')}",
            "",
        ]
    )

    lines.extend(["## Observed Release Events", ""])
    if coerced_events:
        lines.extend(
            [
                "| Observed (IST) | Event | Date | Lead Days | Total Theatres | Palazzo Showtimes |",
                "| :--- | :--- | :--- | :---: | :---: | :--- |",
            ]
        )
        for ev in reversed(coerced_events[-30:]):
            date_disp = f"{ev.date_label} ({ev.date_iso})" if ev.date_iso and ev.date_iso != ev.date_label else ev.date_label
            lead_disp = f"{ev.lead_days}d" if ev.lead_days is not None else "-"
            times_disp = ", ".join(ev.palazzo_showtimes) or "-"
            lines.append(
                f"| `{ev.observed_at_iso}` (`{ev.local_time_hhmm}`) | `{ev.event_type}` | {date_disp} | {lead_disp} | {ev.total_theatres} | {times_disp} |"
            )
        lines.append("")
    else:
        lines.extend(["_No release drop events recorded yet._", ""])

    markdown = "\n".join(lines)
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(markdown, encoding="utf-8")
    return markdown


def load_jsonl_records(path: Path) -> list[dict[str, Any]]:
    """Read valid JSON object lines from a JSONL file, skipping blank or corrupt lines."""
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                records.append(parsed)
        except json.JSONDecodeError as exc:
            logger.warning("Skipping corrupt JSONL line %d in %s: %s", line_no, path, exc)
    return records


def append_jsonl_record(path: Path, record: Mapping[str, Any]) -> None:
    """Append a single JSON object as one line in a JSONL log file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(record), ensure_ascii=False) + "\n")


def load_latest_snapshot(path: Path) -> dict[str, Any] | None:
    """Return the most recent snapshot dictionary from ``release_pattern.jsonl``."""
    records = load_jsonl_records(path)
    return records[-1] if records else None


def load_release_events(path: Path) -> list[ReleaseEvent]:
    """Load all persisted ``ReleaseEvent`` entries from ``release_events.jsonl``."""
    return [ReleaseEvent.from_dict(rec) for rec in load_jsonl_records(path)]


def build_pattern_drop_payload(
    cfg: NotificationConfig,
    *,
    events: Sequence[ReleaseEvent],
    snapshot: Mapping[str, Any],
    prediction: Mapping[str, Any],
    target_date: str = DEFAULT_TARGET_DATE,
    movie_url: str = "",
) -> NtfyPayload:
    """Build a gentle default-priority ntfy reminder when new dates or Palazzo IMAX open."""
    movie_name = _clean_space(snapshot.get("movie_title")) or "Dune: Part Three"
    palazzo_events = [ev for ev in events if ev.event_type == "PALAZZO_IMAX_OPENED"]
    target_opened = any(
        ev.event_type == "PALAZZO_IMAX_OPENED"
        and (ev.date_iso == target_date or match_date_label(ev.date_label, target_date))
        for ev in events
    )

    if target_opened:
        title = f"TARGET DATE OPEN: {target_date} Palazzo IMAX 2D ({movie_name})"
    elif palazzo_events:
        opened_dates = ", ".join(ev.date_label for ev in palazzo_events)
        title = f"Palazzo IMAX 2D Opened: {opened_dates} ({movie_name})"
    else:
        opened_dates = ", ".join(ev.date_label for ev in events)
        title = f"New Date Opened: {opened_dates} ({movie_name})"

    body_lines = [f"Movie: {movie_name}"]
    for ev in events:
        lead_note = f" (lead {ev.lead_days}d)" if ev.lead_days is not None else ""
        shows_note = f" | Palazzo IMAX: {', '.join(ev.palazzo_showtimes)}" if ev.palazzo_showtimes else ""
        body_lines.append(f"- {ev.event_type}: {ev.date_label} at {ev.local_time_hhmm} IST{lead_note}{shows_note}")

    body_lines.append(f"Prediction ({target_date}): {prediction.get('message', '')}")
    if movie_url:
        body_lines.append(f"URL: {movie_url}")

    return build_status_payload(
        cfg,
        title=title,
        message="\n".join(body_lines),
        priority="high",
        tags="calendar,cinema",
    )


async def _check_page_block_or_transient(page: Page, http_status: int | None = None) -> None:
    reason = await detect_captcha_or_block(page)
    if reason:
        raise _CaptchaBlockError(reason, page.url, http_status)
    if http_status in (403, 429):
        raise _CaptchaBlockError(f"HTTP {http_status} anti-bot / rate-limit block from District", page.url, http_status)
    if http_status is not None and http_status >= 500:
        raise _TransientPollError(f"HTTP {http_status} server error from District")

    probe = await page.evaluate(_PROBE_TRANSIENT_PAGE_JS)
    if isinstance(probe, dict):
        if probe.get("rate_limit"):
            raise _CaptchaBlockError("Rate-limit / HTTP 403/429 page detected", page.url, http_status)
        if probe.get("empty_hydration"):
            raise _TransientPollError("Empty or incomplete District page hydration")


async def _activate_date_pill(
    page: Page,
    cfg: BotConfig,
    target_pill: Mapping[str, Any],
    *,
    rng: Any = random,
    before_goto: Callable[[], Any] | None = None,
) -> None:
    """Switch to ``target_pill`` via gentle in-page SPA click, falling back to href only if needed."""
    target_text = str(target_pill.get("text") or "")
    target_href = str(target_pill.get("href") or "")

    fresh_dates: list[dict[str, Any]] = await page.evaluate(_EXTRACT_DATES_JS)
    matched = next(
        (
            d
            for d in fresh_dates
            if (target_href and d.get("href") == target_href) or (target_text and d.get("text") == target_text)
        ),
        None,
    )
    if matched and matched.get("is_active"):
        return

    if matched is not None:
        await page.locator(f'[data-bot-date-idx="{matched["dom_idx"]}"]').first.click()
        await asyncio.sleep(0.55 + _rand_float(rng) * 0.55)
        try:
            await page.wait_for_selector(
                'li[class*="movieSessions" i], [data-time-selection], [class*="cinemaSession" i]',
                timeout=3500,
            )
        except PlaywrightTimeoutError:
            pass
        await _check_page_block_or_transient(page)

        verify_dates: list[dict[str, Any]] = await page.evaluate(_EXTRACT_DATES_JS)
        now_active = next(
            (
                d
                for d in verify_dates
                if (target_href and d.get("href") == target_href) or (target_text and d.get("text") == target_text)
            ),
            None,
        )
        if now_active and now_active.get("is_active"):
            return

    if target_href:
        anchor_base = page.url if (page.url or "").startswith(("http://", "https://")) else f"{cfg.browser.base_url.rstrip('/')}/"
        full_url = urljoin(anchor_base, target_href)
        if not is_district_https_url(full_url):
            raise ValueError(f"Refusing non-District or insecure date URL: {full_url!r}")
        if before_goto is not None:
            await before_goto()  # may raise to stop the load
        resp = await page.goto(full_url, wait_until="domcontentloaded")
        await page.wait_for_timeout(800)
        await _check_page_block_or_transient(page, resp.status if resp else None)


def _rand_float(rng: Any) -> float:
    return float(rng()) if callable(rng) else float(rng.random())


async def collect_movie_dates_and_sessions(
    page: Page,
    cfg: BotConfig,
    *,
    movie_url: str,
    rng: Any = random,
) -> tuple[str, list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Load the District movie page once and collect dates + sessions across all date pills."""
    if not is_district_https_url(movie_url):
        raise ValueError(f"Refusing non-District or insecure movie URL: {movie_url!r}")
    resp = await page.goto(movie_url, wait_until="domcontentloaded")
    await page.wait_for_timeout(1200)
    await _check_page_block_or_transient(page, resp.status if resp else None)

    try:
        await page.wait_for_selector(
            'a[class*="cinemaDates" i], a[href*="fromdate="], a[href*="date="], [class*="movieDateText" i], [data-date]',
            timeout=8000,
        )
    except PlaywrightTimeoutError:
        await _check_page_block_or_transient(page)
        raise _TransientPollError("Timed out waiting for District date tabs")

    h1_text = _clean_space(
        await page.evaluate("() => (document.querySelector('h1')?.innerText || document.title || '').trim()")
    )
    date_pills: list[dict[str, Any]] = await page.evaluate(_EXTRACT_DATES_JS)
    if not date_pills:
        await _check_page_block_or_transient(page)
        raise _TransientPollError("No open date pills found on District movie page")

    sessions_by_date: dict[str, list[dict[str, Any]]] = {}
    for pill in date_pills:
        await _activate_date_pill(page, cfg, pill, rng=rng)
        raw_sessions: list[dict[str, Any]] = await page.evaluate(_EXTRACT_SESSIONS_JS)
        key = str(pill.get("text") or pill.get("href") or f"date-{pill.get('dom_idx')}")
        sessions_by_date[key] = raw_sessions

    return h1_text, date_pills, sessions_by_date


async def run_pattern_tracker(
    cfg: BotConfig,
    *,
    min_interval_seconds: float = 300.0,
    max_interval_seconds: float = 420.0,
    once: bool = False,
    notify_on_drop: bool = False,
    target_date: str | None = None,
    logs_dir: str | Path = "./logs",
    profile_dir_override: str | None = None,
) -> PatternTrackerResult:
    """Continuously (or once) capture District release snapshots and update pattern predictions."""
    if min_interval_seconds <= 0 or max_interval_seconds < min_interval_seconds:
        raise ValueError("Intervals must satisfy 0 < min_interval_seconds <= max_interval_seconds.")

    if profile_dir_override:
        cfg.browser.profile_dir = profile_dir_override

    resolved_logs = cfg.resolve_path(logs_dir)
    resolved_logs.mkdir(parents=True, exist_ok=True)
    pattern_log_path = resolved_logs / "release_pattern.jsonl"
    events_log_path = resolved_logs / "release_events.jsonl"
    summary_md_path = resolved_logs / "release_pattern_summary.md"

    resolved_target = target_date or resolve_target_iso_date(cfg.target, datetime.now(IST).date())
    backoff_cap = max(BACKOFF_MAX_SECONDS, float(max_interval_seconds) * 4.0)

    all_snapshots = load_jsonl_records(pattern_log_path)
    prev_snapshot = all_snapshots[-1] if all_snapshots else None
    all_events = load_release_events(events_log_path)
    latest_snapshot = prev_snapshot
    prediction = predict_release_window(all_events, target_date=resolved_target)
    velocity_stats = analyze_booking_velocity(all_snapshots)
    recommendations = recommend_bot_settings(prediction, velocity_stats)

    polls_completed = 0
    events_detected = 0
    consecutive_failures = 0

    async with async_playwright() as p:
        context = await _launch_firefox_context(p, cfg)
        try:
            page = await _get_primary_page(context, cfg)
            movie_url = await _discover_movie_url(page, cfg)
            if not movie_url:
                return PatternTrackerResult(
                    success=False,
                    reason="Could not resolve target movie URL on District.in.",
                    prediction=prediction,
                    velocity_stats=velocity_stats,
                    recommendations=recommendations,
                    summary_path=str(summary_md_path),
                )

            current_movie_id = _extract_movie_id(movie_url)
            movie_snapshots: deque[dict[str, Any]] = deque(
                (
                    snap
                    for snap in all_snapshots
                    if not current_movie_id
                    or not _extract_movie_id(str(snap.get("movie_url") or ""))
                    or _extract_movie_id(str(snap.get("movie_url") or "")) == current_movie_id
                ),
                maxlen=500,
            )
            prev_snapshot = movie_snapshots[-1] if movie_snapshots else None

            attempt = 0
            relaunch_failures = 0
            consecutive_browser_crashes = 0
            crash_alert_sent_in_episode = False
            while True:
                attempt += 1
                try:
                    logger.info("[PATTERN] Snapshot #%d -> %s", attempt, movie_url)
                    h1_text, date_pills, sessions_by_date = await collect_movie_dates_and_sessions(
                        page,
                        cfg,
                        movie_url=movie_url,
                    )
                    observed_at_iso = datetime.now(IST).isoformat(timespec="seconds")
                    snapshot = summarize_page_snapshot(
                        date_pills,
                        sessions_by_date,
                        observed_at_iso,
                        target=cfg.target,
                        movie_title=h1_text or cfg.target.movie_names[0],
                        movie_url=movie_url,
                    )
                    new_events = diff_snapshots(prev_snapshot, snapshot, observed_at_iso)

                    append_jsonl_record(pattern_log_path, snapshot)
                    movie_snapshots.append(snapshot)
                    for ev in new_events:
                        append_jsonl_record(events_log_path, ev.to_dict())

                    if new_events:
                        all_events.extend(new_events)
                        events_detected += len(new_events)

                    prediction = predict_release_window(all_events, target_date=resolved_target)
                    velocity_stats = analyze_booking_velocity(movie_snapshots)
                    recommendations = recommend_bot_settings(prediction, velocity_stats)
                    format_pattern_summary_markdown(
                        snapshot,
                        all_events,
                        prediction,
                        velocity_stats=velocity_stats,
                        recommendations=recommendations,
                        output_path=summary_md_path,
                    )

                    prev_snapshot = snapshot
                    latest_snapshot = snapshot
                    polls_completed += 1
                    consecutive_failures = 0
                    relaunch_failures = 0
                    consecutive_browser_crashes = 0
                    crash_alert_sent_in_episode = False

                    logger.info(
                        "[PATTERN] Recorded snapshot #%d: dates=%d | theatres=%d | imax=%d/%d | palazzo=%d/%d | tier=%s | new_events=%d",
                        polls_completed,
                        len(snapshot["open_dates"]),
                        snapshot["total_theatres"],
                        snapshot["imax_available_count"],
                        snapshot["imax_total_count"],
                        snapshot["palazzo_available_count"],
                        snapshot["palazzo_total_count"],
                        velocity_stats["demand_tier"],
                        len(new_events),
                    )

                    if notify_on_drop and new_events:
                        payload = build_pattern_drop_payload(
                            cfg.notifications,
                            events=new_events,
                            snapshot=snapshot,
                            prediction=prediction,
                            target_date=resolved_target,
                            movie_url=movie_url,
                        )
                        await send_all_notifications(cfg.notifications, payload, ntfy_sender=send_ntfy)

                    if once:
                        return PatternTrackerResult(
                            success=True,
                            reason="Captured single release pattern snapshot.",
                            polls_completed=polls_completed,
                            events_detected=events_detected,
                            latest_snapshot=latest_snapshot,
                            prediction=prediction,
                            velocity_stats=velocity_stats,
                            recommendations=recommendations,
                            summary_path=str(summary_md_path),
                        )

                except (asyncio.CancelledError, KeyboardInterrupt):
                    raise
                except _CaptchaBlockError as exc:
                    consecutive_failures += 1
                    logger.warning(
                        "[PATTERN] CAPTCHA / anti-bot block detected (consecutive=%d): %s",
                        consecutive_failures,
                        exc.reason,
                    )
                    await _save_screenshot(page, cfg, "pattern_captcha")
                    if cfg.notifications.notify_on_captcha:
                        await send_all_notifications(
                            cfg.notifications,
                            build_captcha_payload(
                                cfg.notifications,
                                reason=exc.reason,
                                page_url=exc.page_url or page.url,
                                mode="pattern-tracker",
                            ),
                            ntfy_sender=send_ntfy,
                        )
                    if once:
                        return PatternTrackerResult(
                            success=False,
                            reason=f"Blocked by CAPTCHA/anti-bot check (never bypassed): {exc.reason}",
                            polls_completed=polls_completed,
                            events_detected=events_detected,
                            latest_snapshot=latest_snapshot,
                            prediction=prediction,
                            velocity_stats=velocity_stats,
                            recommendations=recommendations,
                            summary_path=str(summary_md_path),
                        )
                    base_delay = compute_triangular_jitter_seconds(
                        min_interval_seconds,
                        max_interval_seconds,
                        poll_count=attempt,
                    )
                    backoff_s = compute_backoff_delay_seconds(
                        base_delay,
                        consecutive_failures,
                        cap_seconds=backoff_cap,
                    )
                    logger.info(
                        "[PATTERN] Pausing %.1fs (exponential backoff) after block; never bypassing CAPTCHA.",
                        backoff_s,
                    )
                    await asyncio.sleep(backoff_s)
                    continue
                except Exception as exc:  # noqa: BLE001
                    if is_browser_closed_error(exc, page=page, context=context):
                        consecutive_browser_crashes += 1
                        logger.warning(
                            "[PATTERN] Browser closed unexpectedly (%d/%d): %s",
                            consecutive_browser_crashes,
                            MAX_BROWSER_RELAUNCH_ATTEMPTS,
                            exc,
                        )
                        if not crash_alert_sent_in_episode:
                            await send_all_notifications(
                                cfg.notifications,
                                build_status_payload(
                                    cfg.notifications,
                                    title="Browser crashed (pattern-tracker)",
                                    message=f"Browser/page closed unexpectedly; attempting relaunch.\nError: {exc}",
                                    priority="high",
                                    tags="warning,arrows_counterclockwise",
                                ),
                                ntfy_sender=send_ntfy,
                            )
                            crash_alert_sent_in_episode = True
                        if once:
                            return PatternTrackerResult(
                                success=False,
                                reason=f"Browser crashed during pattern snapshot: {exc}",
                                polls_completed=polls_completed,
                                events_detected=events_detected,
                                latest_snapshot=latest_snapshot,
                                prediction=prediction,
                                velocity_stats=velocity_stats,
                                recommendations=recommendations,
                                summary_path=str(summary_md_path),
                            )
                        if consecutive_browser_crashes >= MAX_BROWSER_RELAUNCH_ATTEMPTS:
                            logger.error(
                                "[PATTERN] Browser crashed %d times in a row without a successful poll; exiting.",
                                consecutive_browser_crashes,
                            )
                            raise SystemExit(1)
                        relaunch_ok = False
                        while relaunch_failures < MAX_BROWSER_RELAUNCH_ATTEMPTS:
                            relaunch_failures += 1
                            backoff_s = compute_backoff_delay_seconds(5.0, relaunch_failures, cap_seconds=120.0)
                            logger.warning(
                                "[PATTERN] Relaunch attempt %d/%d in %.1fs...",
                                relaunch_failures,
                                MAX_BROWSER_RELAUNCH_ATTEMPTS,
                                backoff_s,
                            )
                            await asyncio.sleep(backoff_s)
                            try:
                                await context.close()
                            except Exception:
                                pass
                            try:
                                context = await _launch_firefox_context(p, cfg)
                                page = await _get_primary_page(context, cfg)
                                relaunch_ok = True
                                break
                            except Exception as relaunch_exc:  # noqa: BLE001
                                logger.error("[PATTERN] Relaunch attempt %d failed: %s", relaunch_failures, relaunch_exc)
                        if not relaunch_ok:
                            raise SystemExit(1)
                        continue
                    consecutive_failures += 1
                    logger.warning(
                        "[PATTERN] Poll #%d transient error (consecutive=%d): %s",
                        attempt,
                        consecutive_failures,
                        exc,
                    )
                    if once:
                        return PatternTrackerResult(
                            success=False,
                            reason=f"Single snapshot failed: {exc}",
                            polls_completed=polls_completed,
                            events_detected=events_detected,
                            latest_snapshot=latest_snapshot,
                            prediction=prediction,
                            velocity_stats=velocity_stats,
                            recommendations=recommendations,
                            summary_path=str(summary_md_path),
                        )
                    base_delay = compute_triangular_jitter_seconds(
                        min_interval_seconds,
                        max_interval_seconds,
                        poll_count=attempt,
                    )
                    backoff_s = compute_backoff_delay_seconds(
                        base_delay,
                        consecutive_failures,
                        cap_seconds=backoff_cap,
                    )
                    logger.info("[PATTERN] Exponential backoff sleeping %.1fs before retry...", backoff_s)
                    await asyncio.sleep(backoff_s)
                    continue

                sleep_s = compute_triangular_jitter_seconds(
                    min_interval_seconds,
                    max_interval_seconds,
                    poll_count=attempt,
                )
                logger.info(
                    "[PATTERN] Sleeping %.1fs (triangular jitter %.0f-%.0fs) before next snapshot...",
                    sleep_s,
                    min_interval_seconds,
                    max_interval_seconds,
                )
                await asyncio.sleep(sleep_s)
        finally:
            await context.close()
            await close_shared_http_client()
