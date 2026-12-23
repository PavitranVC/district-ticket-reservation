"""Cold-path read-only Palazzo seat open/close timeline tracker and offline HTML visualizer.

Hard invariants:
- Strictly cold-path & read-only: NEVER clicks seats, Proceed, checkout, or payment.
- Enforces Palazzo-only theatre filtering and strict https:// District.in URL validation.
- Respects anti-bot safeguards: max 18 seat fetches/hour, adaptive tiered cadence,
  triangular jitter, and immediate pause + ntfy alert on CAPTCHA / 403 / 429.
- Silent reopen alerts reuse ``src/notifier.py`` with ``priority="default"`` (v2 AES-GCM
  encrypted when an auth key is configured), never urgent/full-screen Sunlight Alarm.
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
import html
import json
import logging
import os
from pathlib import Path
import random
import re
import sqlite3
import time
from typing import Any, Mapping, Sequence
from urllib.parse import urljoin

from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError, async_playwright

from src.config import BotConfig, NotificationConfig, TargetConfig, is_district_https_url, sanitize_ntfy_topic
from src.crypto_auth import canonical_json, key_fingerprint
from src.local_vault import apply_vault_to_notifications, get_vault_mtime_ns, load_vault_if_changed
from src.district_bot import (
    BACKOFF_MAX_SECONDS,
    MAX_BROWSER_RELAUNCH_ATTEMPTS,
    _EXTRACT_DATES_JS,
    _EXTRACT_SESSIONS_JS,
    _discover_movie_url,
    _get_primary_page,
    _handle_optional_seat_count_prompt,
    _launch_firefox_context,
    _save_screenshot,
    is_browser_closed_error,
    compute_backoff_delay_seconds,
    compute_triangular_jitter_seconds,
)
from src.matcher import match_theatre, normalize_text, parse_time_to_minutes
from src.notifier import (
    NtfyPayload,
    build_captcha_payload,
    build_encrypted_data_payload,
    build_status_payload,
    close_shared_http_client,
    send_all_notifications,
    send_ntfy,
)
from src.pattern_tracker import (
    IST,
    _CaptchaBlockError,
    _activate_date_pill,
    _check_page_block_or_transient,
    _dedupe_format_label,
    _default_palazzo_target,
    extract_iso_date_from_text_or_href,
)
from src.seat_scorer import SINGLE_PASS_SEAT_EXTRACT_JS, RawSeat, is_excluded_seat


logger = logging.getLogger("ticket_bot.seat_timeline")

# 2-bit seat occupancy encoding (4 seats per byte, LSB-first).
STATE_OPEN = 0
STATE_BOOKED = 1
STATE_BLOCKED = 2
STATE_UNKNOWN = 3

STATE_NAMES = {
    STATE_OPEN: "OPEN",
    STATE_BOOKED: "BOOKED",
    STATE_BLOCKED: "BLOCKED",
    STATE_UNKNOWN: "UNKNOWN",
}

PRIME_ROWS: tuple[str, ...] = ("H", "F", "I", "G", "E")
PRIME_ROW_SET: frozenset[str] = frozenset(PRIME_ROWS)
ALERT_PRIME_ROWS: tuple[str, ...] = ("H", "F", "I")
ALERT_PRIME_ROW_SET: frozenset[str] = frozenset(ALERT_PRIME_ROWS)

HOLD_RELEASE_WINDOW_MS = 18 * 60 * 1000
BLOCK_OPEN_THRESHOLD = 4
HEAVY_BOOKING_THRESHOLD = 6
PRIME_REOPEN_COOLDOWN_MS = 30 * 60 * 1000
PAST_GRACE_MS = 30 * 60_000
MAX_SEAT_FETCHES_PER_HOUR = 36
UNCHANGED_HEARTBEAT_MS = 6 * 3600_000
PAUSE_GAP_THRESHOLD_MS = 45 * 60_000

RELAY_MESSAGE_TYPE = "SEAT_TIMELINE_UPDATE"
MAX_RELAY_PAYLOAD_BYTES = 3500
RELAY_DEFAULT_INTERVAL_SECONDS = 30.0
RELAY_MIN_GAP_SECONDS = 15.0
RELAY_SIGNIFICANT_EVENTS: frozenset[str] = frozenset(
    {"PRIME_ROW_OPENED", "BLOCK_OPENED", "CANCEL_REOPEN", "HEAVY_BOOKING"}
)
_EVENT_DOT_PRIORITY: dict[str, int] = {
    "BLOCK_OPENED": 5,
    "PRIME_ROW_OPENED": 4,
    "CANCEL_REOPEN": 3,
    "HOLD_RELEASED": 2,
    "HEAVY_BOOKING": 1,
}

DEFAULT_SEAT_DB = "./logs/seat_timeline.db"
DEFAULT_SEAT_REPORT = "./logs/seat_timeline_report.html"

_DEFAULT_EXCLUDED_TIERS = ["Box", "VIP", "Recliner"]
_BLOCKED_HINT_RE = re.compile(r"\b(blocked|maintenance|wheelchair|reserved|locked|hold)\b", re.IGNORECASE)
_BOOKED_HINT_RE = re.compile(r"\b(booked|sold|occupied|unavailable)\b", re.IGNORECASE)
_ROW_PREFIX_RE = re.compile(r"^([A-Za-z]{1,3})[-:]?(\d{1,3})$")
_SEAT_NUM_RE = re.compile(r"(\d{1,3})$")


@dataclass(frozen=True, slots=True)
class RecordedTransition:
    """One seat state change persisted into ``seat_transitions``."""

    show_key: str
    captured_at_ms: int
    seat_id: str
    row_label: str
    from_state: int
    to_state: int
    event_type: str
    is_prime_row: bool


@dataclass(slots=True)
class SnapshotIngestResult:
    """Outcome of persisting one seat-map snapshot."""

    show_key: str
    keyframe_id: int
    layout_hash: str
    layout_created: bool
    captured_at_ms: int
    seat_count: int
    open_count: int
    booked_count: int
    blocked_count: int
    transitions: list[RecordedTransition]
    prime_alert_seats: list[str]
    wave_tags: list[str]
    deduplicated: bool = False


@dataclass(slots=True)
class SeatSweepResult:
    """Outcome summary returned by ``run_palazzo_seat_sweep``."""

    success: bool
    reason: str
    shows_discovered: int = 0
    shows_scanned: int = 0
    fetch_count: int = 0
    alerts_sent: int = 0
    relays_sent: int = 0
    db_path: str = ""
    report_path: str | None = None
    status: str = "OK"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _clean_space(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _quantize_coord(val: float, step: int = 8) -> int:
    return int(round(float(val) / step) * step)


def is_palazzo_theatre(theatre_name: str, target: TargetConfig | None = None) -> bool:
    """Enforce Palazzo-only filtering while rejecting excluded cinemas."""
    norm = normalize_text(theatre_name)
    if not norm or "palazzo" not in norm:
        return False
    effective = target or _default_palazzo_target()
    return match_theatre(theatre_name, effective)


def _format_time_24(time_text: str) -> str:
    mins = parse_time_to_minutes(time_text)
    if mins is None:
        cleaned = _clean_space(time_text)
        return cleaned or "00:00"
    hh, mm = divmod(mins, 60)
    return f"{hh:02d}:{mm:02d}"


def build_show_key(
    movie_name: str,
    theatre_name: str,
    show_date: str,
    show_time: str,
    format_label: str = "IMAX 2D",
) -> str:
    """Build a canonical show identifier key stable across formatting variations."""
    movie_slug = normalize_text(movie_name).replace(" ", "-") or "movie"
    theatre_slug = "pvr-palazzo" if "palazzo" in normalize_text(theatre_name) else (
        normalize_text(theatre_name).replace(" ", "-") or "theatre"
    )
    fmt_norm = _dedupe_format_label(format_label).upper() or "IMAX 2D"
    time_24 = _format_time_24(show_time)
    date_clean = _clean_space(show_date) or "unknown-date"
    return f"{movie_slug}|{theatre_slug}|{date_clean}|{time_24}|{fmt_norm}"


def format_ist_ms(epoch_ms: int) -> str:
    """Format epoch milliseconds into readable IST timestamp string (no year)."""
    dt = datetime.fromtimestamp(epoch_ms / 1000.0, tz=timezone.utc).astimezone(IST)
    hour_12 = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return f"{dt.day} {dt.strftime('%b')}, {hour_12}:{dt.minute:02d}:{dt.second:02d} {ampm}"


def format_short_show_date(raw_date: str) -> str:
    """Format ISO YYYY-MM-DD as '23 Dec' (no year); return input unchanged otherwise."""
    clean = _clean_space(raw_date)
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", clean)
    if not m:
        return clean
    try:
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return clean
    return f"{dt.day} {dt.strftime('%b')}"


def format_short_show_time(raw_time: str) -> str:
    """Format '19:45' or '07:45 PM' as '7:45 PM'; return input unchanged otherwise."""
    clean = _clean_space(raw_time)
    m12 = re.match(r"^(\d{1,2}):(\d{2})\s*([AaPp][Mm])$", clean)
    if m12:
        h, mn = int(m12.group(1)), int(m12.group(2))
        if 1 <= h <= 12 and 0 <= mn <= 59:
            return f"{h}:{mn:02d} {m12.group(3).upper()}"
        return clean
    m24 = re.match(r"^(\d{1,2}):(\d{2})$", clean)
    if m24:
        h, mn = int(m24.group(1)), int(m24.group(2))
        if 0 <= h <= 23 and 0 <= mn <= 59:
            hour_12 = h % 12 or 12
            ampm = "AM" if h < 12 else "PM"
            return f"{hour_12}:{mn:02d} {ampm}"
    return clean


def pack_occupancy(states: Sequence[int]) -> bytes:
    """Pack seat occupancy states (0..3) into compact 2-bit-per-seat bytes (LSB-first)."""
    count = len(states)
    out = bytearray((count + 3) // 4)
    for idx, raw_state in enumerate(states):
        if isinstance(raw_state, bool) or not isinstance(raw_state, int) or not (0 <= raw_state <= 3):
            raise ValueError(f"Seat state must be an integer in 0..3, got {raw_state!r} at index {idx}.")
        out[idx >> 2] |= (raw_state & 0x03) << ((idx & 3) * 2)
    return bytes(out)


def unpack_occupancy(blob: bytes, seat_count: int) -> list[int]:
    """Unpack 2-bit-per-seat bytes back into a list of exact length ``seat_count``."""
    if seat_count < 0:
        raise ValueError(f"seat_count must be non-negative, got {seat_count}.")
    needed_bytes = (seat_count + 3) // 4
    if len(blob) < needed_bytes:
        raise ValueError(
            f"Occupancy blob truncated: expected at least {needed_bytes} byte(s) for {seat_count} seats, got {len(blob)}."
        )
    out: list[int] = []
    for idx in range(seat_count):
        out.append((blob[idx >> 2] >> ((idx & 3) * 2)) & 0x03)
    return out


def _seat_natural_sort_key(seat_id: str) -> tuple[str, int, str]:
    clean = _clean_space(seat_id).upper()
    m = _ROW_PREFIX_RE.match(clean)
    if m:
        return (m.group(1), int(m.group(2)), clean)
    m_num = _SEAT_NUM_RE.search(clean)
    if m_num:
        return (clean[: m_num.start()], int(m_num.group(1)), clean)
    return (clean, 10**9, clean)


def _extract_row_and_col(raw: Mapping[str, Any]) -> tuple[str, int | None]:
    row = _clean_space(raw.get("row_label") or raw.get("r")).upper()
    label = _clean_space(raw.get("seat_id") or raw.get("label") or raw.get("id"))
    col: int | None = None
    if isinstance(raw.get("c"), int):
        col = raw["c"]
    elif isinstance(raw.get("col"), int):
        col = raw["col"]
    m = _ROW_PREFIX_RE.match(label)
    if m:
        if not row:
            row = m.group(1).upper()
        if col is None:
            col = int(m.group(2))
    if col is None:
        m_num = _SEAT_NUM_RE.search(label)
        if m_num:
            col = int(m_num.group(1))
    return row, col


def _classify_raw_seat_state(
    raw: Mapping[str, Any],
    excluded_tiers: Sequence[str] = _DEFAULT_EXCLUDED_TIERS,
) -> tuple[int, bool]:
    """Return ``(state_code, is_excluded)`` for a raw seat dict."""
    row_label = _clean_space(raw.get("row_label") or raw.get("r")).upper()
    label = _clean_space(raw.get("seat_id") or raw.get("label") or raw.get("id") or raw.get("dom_id"))
    tier_label = _clean_space(raw.get("tier_label") or raw.get("t"))
    semantic = _clean_space(raw.get("semantic_attrs") or "")
    raw_seat = RawSeat(
        dom_id=_clean_space(raw.get("dom_id") or label),
        label=label,
        x=float(raw.get("x") or 0.0),
        y=float(raw.get("y") or 0.0),
        width=float(raw.get("width") or raw.get("w") or 20.0),
        height=float(raw.get("height") or raw.get("h") or 20.0),
        is_available=bool(raw.get("is_available", False)),
        row_label=row_label,
        tier_label=tier_label,
        semantic_attrs=semantic,
    )
    explicit_ex = raw.get("is_excluded")
    is_ex = bool(explicit_ex) if explicit_ex is not None else is_excluded_seat(raw_seat, list(excluded_tiers))

    explicit_state = raw.get("state")
    if explicit_state is not None and not isinstance(explicit_state, bool):
        st_int = int(explicit_state)
        if 0 <= st_int <= 3:
            return st_int, is_ex
        raise ValueError(f"Seat state must be in 0..3, got {explicit_state!r}.")

    is_avail = raw.get("is_available")
    if is_avail is None:
        return (STATE_BLOCKED if is_ex else STATE_UNKNOWN), is_ex

    if is_ex:
        return STATE_BLOCKED, True
    if bool(is_avail):
        return STATE_OPEN, False
    # Unavailable seat: distinguish explicit blocked/maintenance/wheelchair vs booked/sold.
    if _BLOCKED_HINT_RE.search(semantic) and not re.search(r"\b(booked|sold|occupied)\b", semantic, re.IGNORECASE):
        return STATE_BLOCKED, False
    if _BOOKED_HINT_RE.search(semantic):
        return STATE_BOOKED, False
    return STATE_BOOKED, False


def canonicalize_seat_snapshot(
    raw_seats: Sequence[Mapping[str, Any] | RawSeat],
    *,
    excluded_tiers: Sequence[str] = _DEFAULT_EXCLUDED_TIERS,
) -> tuple[str, list[dict[str, Any]], list[str], list[int]]:
    """Canonicalize raw seats into ``(layout_hash, layout_seats, rows_order, state_list)``."""
    items: list[tuple[int, int, str, dict[str, Any], int]] = []
    for idx, entry in enumerate(raw_seats):
        if isinstance(entry, RawSeat):
            d: dict[str, Any] = {
                "dom_id": entry.dom_id,
                "label": entry.label,
                "x": entry.x,
                "y": entry.y,
                "width": entry.width,
                "height": entry.height,
                "is_available": entry.is_available,
                "row_label": entry.row_label,
                "tier_label": entry.tier_label,
                "semantic_attrs": entry.semantic_attrs,
            }
        else:
            d = dict(entry)

        row_label, col_num = _extract_row_and_col(d)
        raw_id = _clean_space(d.get("seat_id") or d.get("label") or d.get("id") or d.get("dom_id") or f"S{idx}")
        x_val = float(d.get("x") or 0.0)
        y_val = float(d.get("y") or 0.0)
        w_val = float(d.get("width") or d.get("w") or 20.0)
        h_val = float(d.get("height") or d.get("h") or 20.0)
        tier_label = _clean_space(d.get("tier_label") or d.get("t"))
        state_code, is_ex = _classify_raw_seat_state(d, excluded_tiers=excluded_tiers)

        x_q = _quantize_coord(x_val)
        y_q = _quantize_coord(y_val)
        meta = {
            "id": raw_id,
            "r": row_label,
            "c": col_num,
            "t": tier_label,
            "x": round(x_val),
            "y": round(y_val),
            "w": max(8, round(w_val)),
            "h": max(8, round(h_val)),
            "ex": 1 if is_ex else 0,
            "_xq": x_q,
            "_yq": y_q,
        }
        items.append((y_q, x_q, raw_id.upper(), meta, state_code))

    # Stable spatial sort so DOM order jitter never alters layout_hash or bitmap alignment.
    items.sort(key=lambda tup: (tup[0], tup[1], tup[2]))

    seen_ids: dict[str, int] = {}
    layout_seats: list[dict[str, Any]] = []
    hash_payload: list[dict[str, Any]] = []
    states: list[int] = []
    row_ys: dict[str, list[int]] = {}

    for _, _, _, meta, state_code in items:
        base_id = meta["id"]
        count = seen_ids.get(base_id, 0) + 1
        seen_ids[base_id] = count
        final_id = base_id if count == 1 else f"{base_id}#{count}"
        row_label = meta["r"]
        if row_label:
            row_ys.setdefault(row_label, []).append(meta["_yq"])

        layout_seats.append(
            {
                "id": final_id,
                "r": row_label,
                "c": meta["c"],
                "t": meta["t"],
                "x": meta["x"],
                "y": meta["y"],
                "w": meta["w"],
                "h": meta["h"],
                "ex": meta["ex"],
            }
        )
        hash_payload.append(
            {
                "id": final_id,
                "r": row_label,
                "t": meta["t"],
                "xq": meta["_xq"],
                "yq": meta["_yq"],
                "ex": meta["ex"],
            }
        )
        states.append(state_code)

    rows_order = [
        row for row, _ in sorted(row_ys.items(), key=lambda kv: (sum(kv[1]) / len(kv[1]), kv[0]))
    ]
    canonical_json = json.dumps(hash_payload, ensure_ascii=True, separators=(",", ":"))
    layout_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
    return layout_hash, layout_seats, rows_order, states


def _longest_open_run(row_states: Sequence[int]) -> int:
    best = 0
    cur = 0
    for st in row_states:
        if st == STATE_OPEN:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 0
    return best


class SeatTimelineStore:
    """SQLite WAL store for deduplicated Palazzo seat layouts, 2-bit keyframes, deltas, and rollups."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def __enter__(self) -> SeatTimelineStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the SQLite connection cleanly."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS seat_layouts (
                    layout_hash   TEXT PRIMARY KEY,
                    seats_json    TEXT NOT NULL,
                    rows_json     TEXT NOT NULL,
                    created_at_ms INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS show_meta (
                    show_key      TEXT PRIMARY KEY,
                    theatre_name  TEXT NOT NULL,
                    movie_name    TEXT NOT NULL,
                    format_label  TEXT NOT NULL,
                    show_date     TEXT NOT NULL,
                    show_time     TEXT NOT NULL,
                    seat_url      TEXT,
                    first_seen_ms INTEGER NOT NULL,
                    last_seen_ms  INTEGER NOT NULL,
                    status        TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS seat_keyframes (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    show_key       TEXT NOT NULL REFERENCES show_meta(show_key),
                    layout_hash    TEXT NOT NULL REFERENCES seat_layouts(layout_hash),
                    captured_at_ms INTEGER NOT NULL,
                    occupancy_blob BLOB NOT NULL,
                    open_count     INTEGER NOT NULL,
                    booked_count   INTEGER NOT NULL,
                    blocked_count  INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_keyframes_show_time
                    ON seat_keyframes(show_key, captured_at_ms);

                CREATE TABLE IF NOT EXISTS seat_transitions (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    show_key       TEXT NOT NULL REFERENCES show_meta(show_key),
                    captured_at_ms INTEGER NOT NULL,
                    seat_id        TEXT NOT NULL,
                    row_label      TEXT NOT NULL,
                    from_state     INTEGER NOT NULL,
                    to_state       INTEGER NOT NULL,
                    event_type     TEXT NOT NULL,
                    is_prime_row   INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_transitions_show_time
                    ON seat_transitions(show_key, captured_at_ms);
                CREATE INDEX IF NOT EXISTS idx_transitions_event_row
                    ON seat_transitions(event_type, row_label, captured_at_ms);
                CREATE INDEX IF NOT EXISTS idx_transitions_show_seat
                    ON seat_transitions(show_key, seat_id, captured_at_ms);

                CREATE TABLE IF NOT EXISTS sweep_runs (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at_ms  INTEGER NOT NULL,
                    finished_at_ms INTEGER,
                    shows_scanned  INTEGER NOT NULL DEFAULT 0,
                    fetch_count    INTEGER NOT NULL DEFAULT 0,
                    status         TEXT NOT NULL,
                    note           TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS fetch_log (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    show_key      TEXT NOT NULL,
                    is_target     INTEGER NOT NULL DEFAULT 0,
                    fetched_at_ms INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_fetch_log_ts
                    ON fetch_log(fetched_at_ms, is_target);

                CREATE TABLE IF NOT EXISTS show_rollups (
                    show_key        TEXT PRIMARY KEY REFERENCES show_meta(show_key),
                    t50_ms          INTEGER,
                    t90_ms          INTEGER,
                    h_survival_ms   INTEGER,
                    f_survival_ms   INTEGER,
                    i_survival_ms   INTEGER,
                    total_reopens   INTEGER NOT NULL DEFAULT 0,
                    last_updated_ms INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alert_cooldowns (
                    show_key      TEXT PRIMARY KEY,
                    last_alert_ms INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_prime_alerts (
                    show_key      TEXT PRIMARY KEY,
                    seat_ids_json TEXT NOT NULL,
                    queued_at_ms  INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS relay_state (
                    show_key      TEXT PRIMARY KEY,
                    last_relay_ms INTEGER NOT NULL
                );
                """
            )

    def upsert_layout(
        self,
        layout_hash: str,
        layout_seats: Sequence[Mapping[str, Any]],
        rows_order: Sequence[str],
        created_at_ms: int,
    ) -> bool:
        """Insert a layout if absent; return True if newly created."""
        cur = self._conn.execute(
            """
            INSERT OR IGNORE INTO seat_layouts(layout_hash, seats_json, rows_json, created_at_ms)
            VALUES (?, ?, ?, ?)
            """,
            (
                layout_hash,
                json.dumps(list(layout_seats), ensure_ascii=True, separators=(",", ":")),
                json.dumps(list(rows_order), ensure_ascii=True, separators=(",", ":")),
                int(created_at_ms),
            ),
        )
        return cur.rowcount > 0

    def upsert_show(
        self,
        *,
        show_key: str,
        theatre_name: str,
        movie_name: str,
        format_label: str,
        show_date: str,
        show_time: str,
        seat_url: str | None,
        observed_at_ms: int,
        status: str = "OPEN",
    ) -> None:
        """Create or update show metadata preserving earliest ``first_seen_ms``."""
        fmt_norm = _dedupe_format_label(format_label) or "IMAX 2D"
        safe_url = seat_url.strip() if seat_url and is_district_https_url(seat_url) else None
        self._conn.execute(
            """
            INSERT INTO show_meta(
                show_key, theatre_name, movie_name, format_label,
                show_date, show_time, seat_url, first_seen_ms, last_seen_ms, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(show_key) DO UPDATE SET
                theatre_name = excluded.theatre_name,
                movie_name = excluded.movie_name,
                format_label = excluded.format_label,
                show_date = excluded.show_date,
                show_time = excluded.show_time,
                seat_url = COALESCE(excluded.seat_url, show_meta.seat_url),
                first_seen_ms = MIN(show_meta.first_seen_ms, excluded.first_seen_ms),
                last_seen_ms = MAX(show_meta.last_seen_ms, excluded.last_seen_ms),
                status = excluded.status
            """,
            (
                show_key,
                _clean_space(theatre_name),
                _clean_space(movie_name),
                fmt_norm,
                _clean_space(show_date),
                _clean_space(show_time),
                safe_url,
                int(observed_at_ms),
                int(observed_at_ms),
                _clean_space(status) or "OPEN",
            ),
        )

    def _last_booked_timestamps(self, show_key: str, seat_ids: Sequence[str], before_ms: int) -> dict[str, int]:
        if not seat_ids:
            return {}
        out: dict[str, int] = {}
        # Chunk seat IDs to stay well below SQLite variable limits.
        chunk_size = 400
        for start in range(0, len(seat_ids), chunk_size):
            chunk = list(seat_ids[start : start + chunk_size])
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"""
                SELECT seat_id, MAX(captured_at_ms) AS last_ts
                FROM seat_transitions
                WHERE show_key = ?
                  AND to_state = ?
                  AND captured_at_ms <= ?
                  AND seat_id IN ({placeholders})
                GROUP BY seat_id
                """,
                [show_key, STATE_BOOKED, int(before_ms), *chunk],
            ).fetchall()
            for row in rows:
                if row["last_ts"] is not None:
                    out[str(row["seat_id"])] = int(row["last_ts"])
        return out

    def record_snapshot(
        self,
        *,
        show_key: str,
        theatre_name: str,
        movie_name: str,
        format_label: str,
        show_date: str,
        show_time: str,
        raw_seats: Sequence[Mapping[str, Any] | RawSeat],
        captured_at_ms: int | None = None,
        seat_url: str | None = None,
        excluded_tiers: Sequence[str] = _DEFAULT_EXCLUDED_TIERS,
        screen_position: str = "top",
        unchanged_dedup: bool = True,
    ) -> SnapshotIngestResult:
        """Persist a deduplicated layout, 2-bit keyframe, classified transitions, and rollup."""
        del screen_position  # Reserved for future layout orientation storage.
        ts_ms = _now_ms() if captured_at_ms is None else int(captured_at_ms)
        layout_hash, layout_seats, rows_order, states = canonicalize_seat_snapshot(
            raw_seats, excluded_tiers=excluded_tiers
        )
        blob = pack_occupancy(states)
        open_count = sum(1 for st in states if st == STATE_OPEN)
        booked_count = sum(1 for st in states if st == STATE_BOOKED)
        blocked_count = sum(1 for st in states if st == STATE_BLOCKED)
        bookable = open_count + booked_count
        show_status = "SOLD_OUT" if bookable > 0 and open_count == 0 else "OPEN"

        with self._conn:
            layout_created = self.upsert_layout(layout_hash, layout_seats, rows_order, ts_ms)
            self.upsert_show(
                show_key=show_key,
                theatre_name=theatre_name,
                movie_name=movie_name,
                format_label=format_label,
                show_date=show_date,
                show_time=show_time,
                seat_url=seat_url,
                observed_at_ms=ts_ms,
                status=show_status,
            )

            prev_row = self._conn.execute(
                """
                SELECT id, layout_hash, captured_at_ms, occupancy_blob
                FROM seat_keyframes
                WHERE show_key = ? AND captured_at_ms <= ?
                ORDER BY captured_at_ms DESC, id DESC
                LIMIT 1
                """,
                (show_key, ts_ms),
            ).fetchone()

            if (
                unchanged_dedup
                and prev_row is not None
                and prev_row["layout_hash"] == layout_hash
                and bytes(prev_row["occupancy_blob"]) == blob
                and 0 <= (ts_ms - int(prev_row["captured_at_ms"])) < UNCHANGED_HEARTBEAT_MS
            ):
                prev_kf_id = int(prev_row["id"])
                self._conn.execute(
                    """
                    UPDATE show_rollups
                    SET last_updated_ms = MAX(last_updated_ms, ?)
                    WHERE show_key = ?
                    """,
                    (ts_ms, show_key),
                )
                return SnapshotIngestResult(
                    show_key=show_key,
                    keyframe_id=prev_kf_id,
                    layout_hash=layout_hash,
                    layout_created=layout_created,
                    captured_at_ms=ts_ms,
                    seat_count=len(states),
                    open_count=open_count,
                    booked_count=booked_count,
                    blocked_count=blocked_count,
                    transitions=[],
                    prime_alert_seats=[],
                    wave_tags=[],
                    deduplicated=True,
                )

            cur_kf = self._conn.execute(
                """
                INSERT INTO seat_keyframes(
                    show_key, layout_hash, captured_at_ms, occupancy_blob,
                    open_count, booked_count, blocked_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (show_key, layout_hash, ts_ms, blob, open_count, booked_count, blocked_count),
            )
            keyframe_id = int(cur_kf.lastrowid)

            transitions: list[RecordedTransition] = []
            prime_alert_seats: list[str] = []
            wave_tags: list[str] = []

            if prev_row is not None:
                prev_states_by_id: dict[str, int] = {}
                if prev_row["layout_hash"] == layout_hash:
                    prev_unpacked = unpack_occupancy(bytes(prev_row["occupancy_blob"]), len(layout_seats))
                    for meta, st in zip(layout_seats, prev_unpacked):
                        prev_states_by_id[meta["id"]] = st
                else:
                    prev_layout = self._conn.execute(
                        "SELECT seats_json FROM seat_layouts WHERE layout_hash = ?",
                        (prev_row["layout_hash"],),
                    ).fetchone()
                    if prev_layout:
                        prev_seats = json.loads(prev_layout["seats_json"])
                        prev_unpacked = unpack_occupancy(bytes(prev_row["occupancy_blob"]), len(prev_seats))
                        for meta, st in zip(prev_seats, prev_unpacked):
                            prev_states_by_id[meta["id"]] = st

                prev_ts_ms = int(prev_row["captured_at_ms"])
                changes: list[tuple[dict[str, Any], int, int]] = []
                for meta, curr_state in zip(layout_seats, states):
                    prev_state = prev_states_by_id.get(meta["id"], STATE_UNKNOWN)
                    if prev_state != curr_state:
                        changes.append((meta, prev_state, curr_state))

                opened_changes = [c for c in changes if c[2] == STATE_OPEN]
                closed_changes = [c for c in changes if c[2] == STATE_BOOKED]
                is_block_open_wave = len(opened_changes) >= BLOCK_OPEN_THRESHOLD
                is_heavy_booking_wave = len(closed_changes) >= HEAVY_BOOKING_THRESHOLD

                if is_block_open_wave:
                    wave_tags.append("BLOCK_OPENED")
                if is_heavy_booking_wave:
                    wave_tags.append("HEAVY_BOOKING")

                booked_to_open_ids = [
                    c[0]["id"] for c in opened_changes if c[1] == STATE_BOOKED
                ]
                last_booked_map = self._last_booked_timestamps(show_key, booked_to_open_ids, prev_ts_ms)

                rows_to_insert: list[tuple[Any, ...]] = []
                for meta, from_st, to_st in changes:
                    seat_id = meta["id"]
                    row_label = meta["r"]
                    is_prime = row_label in PRIME_ROW_SET

                    if to_st == STATE_OPEN:
                        if is_block_open_wave or from_st == STATE_BLOCKED:
                            event_type = "BLOCK_OPENED"
                        elif from_st == STATE_BOOKED:
                            ref_booked_ts = last_booked_map.get(seat_id, prev_ts_ms)
                            elapsed_ms = ts_ms - ref_booked_ts
                            event_type = "HOLD_RELEASED" if elapsed_ms <= HOLD_RELEASE_WINDOW_MS else "CANCEL_REOPEN"
                        else:
                            event_type = "PRIME_ROW_OPENED" if is_prime else "OPENED"

                        if row_label in ALERT_PRIME_ROW_SET and from_st in (STATE_BOOKED, STATE_BLOCKED):
                            prime_alert_seats.append(seat_id)
                        if is_prime and "PRIME_ROW_OPENED" not in wave_tags:
                            wave_tags.append("PRIME_ROW_OPENED")
                    elif to_st == STATE_BOOKED:
                        event_type = "HEAVY_BOOKING" if is_heavy_booking_wave else "BOOKED"
                    elif to_st == STATE_BLOCKED:
                        event_type = "BLOCKED"
                    else:
                        event_type = "OPENED"

                    rec = RecordedTransition(
                        show_key=show_key,
                        captured_at_ms=ts_ms,
                        seat_id=seat_id,
                        row_label=row_label,
                        from_state=from_st,
                        to_state=to_st,
                        event_type=event_type,
                        is_prime_row=is_prime,
                    )
                    transitions.append(rec)
                    rows_to_insert.append(
                        (
                            rec.show_key,
                            rec.captured_at_ms,
                            rec.seat_id,
                            rec.row_label,
                            rec.from_state,
                            rec.to_state,
                            rec.event_type,
                            1 if rec.is_prime_row else 0,
                        )
                    )

                if rows_to_insert:
                    self._conn.executemany(
                        """
                        INSERT INTO seat_transitions(
                            show_key, captured_at_ms, seat_id, row_label,
                            from_state, to_state, event_type, is_prime_row
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows_to_insert,
                    )

            self._update_rollup_after_snapshot(
                show_key=show_key,
                ts_ms=ts_ms,
                layout_seats=layout_seats,
                states=states,
                open_count=open_count,
                booked_count=booked_count,
                transitions=transitions,
            )

        return SnapshotIngestResult(
            show_key=show_key,
            keyframe_id=keyframe_id,
            layout_hash=layout_hash,
            layout_created=layout_created,
            captured_at_ms=ts_ms,
            seat_count=len(states),
            open_count=open_count,
            booked_count=booked_count,
            blocked_count=blocked_count,
            transitions=transitions,
            prime_alert_seats=prime_alert_seats,
            wave_tags=wave_tags,
        )

    def _get_layout_cached(self, layout_hash: str, cache: dict[str, tuple[list[dict[str, Any]], list[str]]]) -> tuple[list[dict[str, Any]], list[str]]:
        if layout_hash not in cache:
            row = self._conn.execute(
                "SELECT seats_json, rows_json FROM seat_layouts WHERE layout_hash = ?",
                (layout_hash,),
            ).fetchone()
            if not row:
                cache[layout_hash] = ([], [])
            else:
                cache[layout_hash] = (json.loads(row["seats_json"]), json.loads(row["rows_json"]))
        return cache[layout_hash]

    def _compute_show_analytics_and_frames(
        self,
        show_key: str,
        *,
        include_frames: bool,
        layouts_out: dict[str, dict[str, Any]] | None = None,
        layout_cache: dict[str, tuple[list[dict[str, Any]], list[str]]] | None = None,
        target_keyframe_id: int | None = None,
        capture_target_frame: bool = False,
    ) -> tuple[
        dict[str, Any],
        list[dict[str, Any]],
        tuple[dict[str, Any], list[dict[str, Any]], list[str], list[int]] | None,
    ]:
        """Compute analytics (and optionally report frames or one target frame) in a single unpack pass."""
        keyframes = self._conn.execute(
            """
            SELECT id, layout_hash, captured_at_ms, occupancy_blob,
                   open_count, booked_count, blocked_count
            FROM seat_keyframes
            WHERE show_key = ?
            ORDER BY captured_at_ms ASC, id ASC
            """,
            (show_key,),
        ).fetchall()

        if not keyframes:
            return (
                {
                    "show_key": show_key,
                    "snapshot_count": 0,
                    "t50_ms": None,
                    "t90_ms": None,
                    "row_survival_ms": {r: None for r in PRIME_ROWS},
                    "row_still_open": {r: False for r in PRIME_ROWS},
                    "total_reopens": 0,
                    "hold_releases": 0,
                    "cancel_reopens": 0,
                    "block_opens": 0,
                    "heavy_bookings": 0,
                    "latest_open_count": 0,
                    "latest_booked_count": 0,
                    "latest_blocked_count": 0,
                    "latest_fill_ratio": 0.0,
                    "best_time_score": 0.0,
                    "recommendation": "No snapshots recorded yet.",
                    "last_updated_ms": 0,
                },
                [],
                None,
            )

        total_reopens = 0
        hold_releases = 0
        cancel_reopens = 0
        block_opens = 0
        heavy_bookings = 0
        trans_by_ts: dict[int, list[dict[str, Any]]] = {}

        if include_frames:
            trans_rows = self._conn.execute(
                """
                SELECT captured_at_ms, seat_id, row_label, from_state, to_state, event_type, is_prime_row
                FROM seat_transitions
                WHERE show_key = ?
                ORDER BY captured_at_ms ASC, id ASC
                """,
                (show_key,),
            ).fetchall()
            for tr in trans_rows:
                ts_tr = int(tr["captured_at_ms"])
                from_st = int(tr["from_state"])
                to_st = int(tr["to_state"])
                ev = str(tr["event_type"])
                if to_st == STATE_OPEN and from_st in (STATE_BOOKED, STATE_BLOCKED):
                    total_reopens += 1
                if ev == "HOLD_RELEASED":
                    hold_releases += 1
                elif ev == "CANCEL_REOPEN":
                    cancel_reopens += 1
                elif ev == "BLOCK_OPENED":
                    block_opens += 1
                elif ev == "HEAVY_BOOKING":
                    heavy_bookings += 1
                trans_by_ts.setdefault(ts_tr, []).append(
                    {
                        "id": str(tr["seat_id"]),
                        "r": str(tr["row_label"]),
                        "f": from_st,
                        "t": to_st,
                        "e": ev,
                        "p": int(tr["is_prime_row"]),
                    }
                )
        else:
            trans_counts_rows = self._conn.execute(
                """
                SELECT event_type, from_state, to_state, COUNT(*) AS cnt
                FROM seat_transitions
                WHERE show_key = ?
                GROUP BY event_type, from_state, to_state
                """,
                (show_key,),
            ).fetchall()
            for row in trans_counts_rows:
                cnt = int(row["cnt"])
                ev = str(row["event_type"])
                from_st = int(row["from_state"])
                to_st = int(row["to_state"])
                if to_st == STATE_OPEN and from_st in (STATE_BOOKED, STATE_BLOCKED):
                    total_reopens += cnt
                if ev == "HOLD_RELEASED":
                    hold_releases += cnt
                elif ev == "CANCEL_REOPEN":
                    cancel_reopens += cnt
                elif ev == "BLOCK_OPENED":
                    block_opens += cnt
                elif ev == "HEAVY_BOOKING":
                    heavy_bookings += cnt

        first_ts = int(keyframes[0]["captured_at_ms"])
        last_ts = int(keyframes[-1]["captured_at_ms"])
        t50_ms: int | None = None
        t90_ms: int | None = None
        row_ever_open: dict[str, bool] = {r: False for r in PRIME_ROWS}
        row_last_open_ts: dict[str, int] = {}
        row_latest_open_count: dict[str, int] = {r: 0 for r in PRIME_ROWS}
        row_latest_total_count: dict[str, int] = {r: 0 for r in PRIME_ROWS}
        eff_layout_cache: dict[str, tuple[list[dict[str, Any]], list[str]]] = (
            layout_cache if layout_cache is not None else {}
        )
        frames: list[dict[str, Any]] = []
        target_frame_bundle: tuple[dict[str, Any], list[dict[str, Any]], list[str], list[int]] | None = None
        last_idx = len(keyframes) - 1

        for kf_idx, kf in enumerate(keyframes):
            lh = str(kf["layout_hash"])
            ts = int(kf["captured_at_ms"])
            open_cnt = int(kf["open_count"])
            booked_cnt = int(kf["booked_count"])
            bookable = open_cnt + booked_cnt
            if bookable > 0:
                fill = booked_cnt / bookable
                if t50_ms is None and fill >= 0.50:
                    t50_ms = ts - first_ts
                if t90_ms is None and fill >= 0.90:
                    t90_ms = ts - first_ts

            seats, rows_order = self._get_layout_cached(lh, eff_layout_cache)
            if include_frames and layouts_out is not None and lh not in layouts_out:
                layouts_out[lh] = {"seats": seats, "rows": rows_order}

            states: list[int] = []
            per_row_open: dict[str, int] = {}
            per_row_total: dict[str, int] = {}
            row_state_lists: dict[str, list[int]] = {}
            if seats:
                states = unpack_occupancy(bytes(kf["occupancy_blob"]), len(seats))
                for meta, st in zip(seats, states):
                    rl = meta["r"]
                    if rl in PRIME_ROW_SET:
                        if include_frames:
                            row_state_lists.setdefault(rl, []).append(st)
                        if st != STATE_BLOCKED:
                            per_row_total[rl] = per_row_total.get(rl, 0) + 1
                        if st == STATE_OPEN:
                            per_row_open[rl] = per_row_open.get(rl, 0) + 1
                for rl in PRIME_ROWS:
                    if per_row_open.get(rl, 0) > 0:
                        row_ever_open[rl] = True
                        row_last_open_ts[rl] = ts
                if kf_idx == last_idx:
                    for rl in PRIME_ROWS:
                        row_latest_open_count[rl] = per_row_open.get(rl, 0)
                        row_latest_total_count[rl] = per_row_total.get(rl, 0)

            if capture_target_frame and (
                (target_keyframe_id is not None and int(kf["id"]) == int(target_keyframe_id))
                or (target_keyframe_id is None and kf_idx == last_idx)
            ):
                target_frame_bundle = (dict(kf), seats, rows_order, states)

            if include_frames:
                frame_trans = trans_by_ts.get(ts, [])
                opened_cnt = sum(1 for tr in frame_trans if tr["t"] == STATE_OPEN)
                closed_cnt = sum(1 for tr in frame_trans if tr["t"] == STATE_BOOKED)
                event_types = {tr["e"] for tr in frame_trans}
                has_prime_open = any(tr["t"] == STATE_OPEN and tr["p"] == 1 for tr in frame_trans)
                has_block_open = "BLOCK_OPENED" in event_types or opened_cnt >= BLOCK_OPEN_THRESHOLD
                has_cancel_reopen = "CANCEL_REOPEN" in event_types
                has_hold_release = "HOLD_RELEASED" in event_types
                has_heavy_booking = "HEAVY_BOOKING" in event_types or closed_cnt >= HEAVY_BOOKING_THRESHOLD

                if has_block_open:
                    dot_kind = "BLOCK_OPENED"
                    dot_label = "Block / Wave Opened"
                elif has_prime_open:
                    dot_kind = "PRIME_ROW_OPENED"
                    if has_cancel_reopen and has_hold_release:
                        dot_label = "Prime Row Opened (Hold & Cancel)"
                    elif has_cancel_reopen:
                        dot_label = "Prime Row Opened (Cancel Reopen)"
                    elif has_hold_release:
                        dot_label = "Prime Row Opened (Hold Released)"
                    else:
                        dot_label = "Prime Row Opened"
                elif has_cancel_reopen:
                    dot_kind = "CANCEL_REOPEN"
                    dot_label = "Cancellation Reopen (>18m)"
                elif has_hold_release:
                    dot_kind = "HOLD_RELEASED"
                    dot_label = "Hold Released (<=18m)"
                elif has_heavy_booking:
                    dot_kind = "HEAVY_BOOKING"
                    dot_label = "Heavy Booking Wave"
                else:
                    dot_kind = ""
                    dot_label = ""

                affected_ids = (
                    [tr["id"] for tr in frame_trans if tr["t"] == STATE_OPEN]
                    if dot_kind in {"BLOCK_OPENED", "PRIME_ROW_OPENED", "CANCEL_REOPEN", "HOLD_RELEASED"}
                    else [tr["id"] for tr in frame_trans]
                )
                prime_summary = {
                    rl: {
                        "open": per_row_open.get(rl, 0),
                        "total": per_row_total.get(rl, 0),
                        "maxRun": _longest_open_run(row_state_lists.get(rl, ())),
                    }
                    for rl in PRIME_ROWS
                    if rl in row_state_lists
                }
                prev_frame_ts = int(frames[-1]["ts"]) if frames else None
                gap_from_prev_ms = (ts - prev_frame_ts) if (prev_frame_ts is not None and ts >= prev_frame_ts) else 0
                paused_gap_label = (
                    f"Paused {_fmt_duration(gap_from_prev_ms)}"
                    if (prev_frame_ts is not None and gap_from_prev_ms >= PAUSE_GAP_THRESHOLD_MS)
                    else ""
                )
                frames.append(
                    {
                        "ts": ts,
                        "ist": format_ist_ms(ts),
                        "gapFromPrevMs": gap_from_prev_ms,
                        "pausedGapLabel": paused_gap_label,
                        "lh": lh,
                        "occ": base64.b64encode(bytes(kf["occupancy_blob"])).decode("ascii"),
                        "open": open_cnt,
                        "booked": booked_cnt,
                        "blocked": int(kf["blocked_count"]),
                        "dOpen": opened_cnt,
                        "dClose": closed_cnt,
                        "dot": dot_kind,
                        "dotLabel": dot_label,
                        "hasPrimeOpen": has_prime_open,
                        "changedIds": [tr["id"] for tr in frame_trans],
                        "affectedIds": affected_ids[:16],
                        "affectedTotal": len(affected_ids),
                        "prime": prime_summary,
                    }
                )

        row_survival_ms: dict[str, int | None] = {}
        row_still_open: dict[str, bool] = {}
        for rl in PRIME_ROWS:
            if not row_ever_open[rl]:
                row_survival_ms[rl] = None
                row_still_open[rl] = False
            else:
                row_survival_ms[rl] = row_last_open_ts[rl] - first_ts
                row_still_open[rl] = row_latest_open_count[rl] > 0

        latest_open = int(keyframes[-1]["open_count"])
        latest_booked = int(keyframes[-1]["booked_count"])
        latest_blocked = int(keyframes[-1]["blocked_count"])
        latest_bookable = latest_open + latest_booked
        latest_fill = round(latest_booked / latest_bookable, 4) if latest_bookable > 0 else 0.0

        # Best-time-to-book score (0..100): favors prime row availability & reopen activity,
        # penalizes high sell-out ratio and fast t50 vanish times.
        prime_avail_sum = sum(row_latest_open_count[r] for r in ALERT_PRIME_ROWS)
        prime_total_sum = sum(row_latest_total_count[r] for r in ALERT_PRIME_ROWS)
        prime_open_ratio = (prime_avail_sum / prime_total_sum) if prime_total_sum > 0 else (1.0 - latest_fill)
        reopen_bonus = min(18.0, (cancel_reopens + block_opens) * 2.5)
        speed_penalty = 0.0
        if t50_ms is not None:
            t50_min = t50_ms / 60000.0
            if t50_min <= 30:
                speed_penalty = 20.0
            elif t50_min <= 120:
                speed_penalty = 10.0
        score = round(
            max(0.0, min(100.0, (prime_open_ratio * 55.0) + ((1.0 - latest_fill) * 30.0) + reopen_bonus - speed_penalty)),
            1,
        )

        if prime_avail_sum >= 2 and latest_fill < 0.7:
            recommendation = "Book now — strong prime-row (H/F/I) availability before rush."
        elif prime_avail_sum == 0 and (block_opens > 0 or cancel_reopens > 0):
            recommendation = "Prime rows currently full — monitor silent H/F/I reopen alerts."
        elif latest_fill >= 0.85:
            recommendation = "Nearly sold out — rely on cancellation/hold-release reopens."
        else:
            recommendation = "Moderate pace — keep watching H/F/I/G/E survival curve."

        analytics = {
            "show_key": show_key,
            "snapshot_count": len(keyframes),
            "t50_ms": t50_ms,
            "t90_ms": t90_ms,
            "row_survival_ms": row_survival_ms,
            "row_still_open": row_still_open,
            "row_latest_open": row_latest_open_count,
            "row_latest_total": row_latest_total_count,
            "total_reopens": total_reopens,
            "hold_releases": hold_releases,
            "cancel_reopens": cancel_reopens,
            "block_opens": block_opens,
            "heavy_bookings": heavy_bookings,
            "latest_open_count": latest_open,
            "latest_booked_count": latest_booked,
            "latest_blocked_count": latest_blocked,
            "latest_fill_ratio": latest_fill,
            "best_time_score": score,
            "recommendation": recommendation,
            "last_updated_ms": last_ts,
        }
        return analytics, frames, target_frame_bundle

    def compute_show_analytics(self, show_key: str) -> dict[str, Any]:
        """Compute fill curve (t50/t90), H/F/I/G/E row survival, reopen stats, and booking score."""
        analytics, _, _ = self._compute_show_analytics_and_frames(show_key, include_frames=False)
        return analytics

    def _update_rollup_after_snapshot(
        self,
        *,
        show_key: str,
        ts_ms: int,
        layout_seats: Sequence[Mapping[str, Any]],
        states: Sequence[int],
        open_count: int,
        booked_count: int,
        transitions: Sequence[RecordedTransition],
    ) -> None:
        """Incrementally update ``show_rollups`` in O(N) for chronological snapshots."""
        existing = self._conn.execute(
            "SELECT * FROM show_rollups WHERE show_key = ?",
            (show_key,),
        ).fetchone()
        if existing is not None:
            if ts_ms < int(existing["last_updated_ms"]):
                self._recompute_and_save_rollup(show_key)
                return
            first_row = self._conn.execute(
                """
                SELECT captured_at_ms
                FROM seat_keyframes
                WHERE show_key = ?
                ORDER BY captured_at_ms ASC, id ASC
                LIMIT 1
                """,
                (show_key,),
            ).fetchone()
            first_ts = int(first_row["captured_at_ms"]) if first_row else ts_ms
            t50_ms = existing["t50_ms"]
            t90_ms = existing["t90_ms"]
            h_surv = existing["h_survival_ms"]
            f_surv = existing["f_survival_ms"]
            i_surv = existing["i_survival_ms"]
            total_reopens = int(existing["total_reopens"])
        else:
            kf_cnt = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM seat_keyframes WHERE show_key = ?",
                (show_key,),
            ).fetchone()
            if kf_cnt and int(kf_cnt["cnt"]) > 1:
                self._recompute_and_save_rollup(show_key)
                return
            first_ts = ts_ms
            t50_ms = None
            t90_ms = None
            h_surv = None
            f_surv = None
            i_surv = None
            total_reopens = 0

        elapsed_ms = max(0, ts_ms - first_ts)
        bookable = open_count + booked_count
        if bookable > 0:
            fill = booked_count / bookable
            if t50_ms is None and fill >= 0.50:
                t50_ms = elapsed_ms
            if t90_ms is None and fill >= 0.90:
                t90_ms = elapsed_ms

        h_open = False
        f_open = False
        i_open = False
        for meta, st in zip(layout_seats, states):
            if st == STATE_OPEN:
                rl = meta["r"]
                if rl == "H":
                    h_open = True
                elif rl == "F":
                    f_open = True
                elif rl == "I":
                    i_open = True
                if h_open and f_open and i_open:
                    break
        if h_open:
            h_surv = elapsed_ms
        if f_open:
            f_surv = elapsed_ms
        if i_open:
            i_surv = elapsed_ms

        new_reopens = sum(
            1 for tr in transitions if tr.to_state == STATE_OPEN and tr.from_state in (STATE_BOOKED, STATE_BLOCKED)
        )
        total_reopens += new_reopens

        self._conn.execute(
            """
            INSERT INTO show_rollups(
                show_key, t50_ms, t90_ms, h_survival_ms, f_survival_ms,
                i_survival_ms, total_reopens, last_updated_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(show_key) DO UPDATE SET
                t50_ms = excluded.t50_ms,
                t90_ms = excluded.t90_ms,
                h_survival_ms = excluded.h_survival_ms,
                f_survival_ms = excluded.f_survival_ms,
                i_survival_ms = excluded.i_survival_ms,
                total_reopens = excluded.total_reopens,
                last_updated_ms = excluded.last_updated_ms
            """,
            (show_key, t50_ms, t90_ms, h_surv, f_surv, i_surv, total_reopens, ts_ms),
        )

    def _recompute_and_save_rollup(self, show_key: str) -> None:
        analytics = self.compute_show_analytics(show_key)
        row_surv = analytics["row_survival_ms"]
        self._conn.execute(
            """
            INSERT INTO show_rollups(
                show_key, t50_ms, t90_ms, h_survival_ms, f_survival_ms,
                i_survival_ms, total_reopens, last_updated_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(show_key) DO UPDATE SET
                t50_ms = excluded.t50_ms,
                t90_ms = excluded.t90_ms,
                h_survival_ms = excluded.h_survival_ms,
                f_survival_ms = excluded.f_survival_ms,
                i_survival_ms = excluded.i_survival_ms,
                total_reopens = excluded.total_reopens,
                last_updated_ms = excluded.last_updated_ms
            """,
            (
                show_key,
                analytics["t50_ms"],
                analytics["t90_ms"],
                row_surv.get("H"),
                row_surv.get("F"),
                row_surv.get("I"),
                int(analytics["total_reopens"]),
                int(analytics["last_updated_ms"]),
            ),
        )

    def get_rollup(self, show_key: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM show_rollups WHERE show_key = ?", (show_key,)).fetchone()
        return dict(row) if row else None

    def list_shows(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT show_key, theatre_name, movie_name, format_label,
                   show_date, show_time, seat_url, first_seen_ms, last_seen_ms, status
            FROM show_meta
            """
        ).fetchall()
        shows = [dict(r) for r in rows]

        def _sort_key(show: dict[str, Any]) -> tuple[str, int, str, str]:
            raw_date = _clean_space(show.get("show_date")) or "9999-99-99"
            raw_time = _clean_space(show.get("show_time"))
            minutes = 10**6
            m12 = re.match(r"^(\d{1,2}):(\d{2})\s*([AaPp][Mm])$", raw_time)
            if m12:
                h, mn = int(m12.group(1)), int(m12.group(2))
                if 1 <= h <= 12 and 0 <= mn <= 59:
                    ampm = m12.group(3).upper()
                    h24 = (h % 12) + (12 if ampm == "PM" else 0)
                    minutes = h24 * 60 + mn
            else:
                m24 = re.match(r"^(\d{1,2}):(\d{2})$", raw_time)
                if m24:
                    h, mn = int(m24.group(1)), int(m24.group(2))
                    if 0 <= h <= 23 and 0 <= mn <= 59:
                        minutes = h * 60 + mn
            return (raw_date, minutes, raw_time, str(show.get("show_key") or ""))

        shows.sort(key=_sort_key)
        return shows

    def get_latest_keyframe_time(self, show_key: str) -> int | None:
        row = self._conn.execute(
            "SELECT MAX(captured_at_ms) AS max_ts FROM seat_keyframes WHERE show_key = ?",
            (show_key,),
        ).fetchone()
        return int(row["max_ts"]) if row and row["max_ts"] is not None else None

    def record_sweep_run(
        self,
        *,
        started_at_ms: int,
        finished_at_ms: int,
        shows_scanned: int,
        fetch_count: int,
        status: str,
        note: str = "",
    ) -> int:
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO sweep_runs(
                    started_at_ms, finished_at_ms, shows_scanned, fetch_count, status, note
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    int(started_at_ms),
                    int(finished_at_ms),
                    int(shows_scanned),
                    int(fetch_count),
                    _clean_space(status) or "OK",
                    str(note or ""),
                ),
            )
            return int(cur.lastrowid)

    def record_fetch(
        self,
        show_key: str,
        *,
        is_target: bool = False,
        fetched_at_ms: int | None = None,
    ) -> None:
        ts = _now_ms() if fetched_at_ms is None else int(fetched_at_ms)
        with self._conn:
            self._conn.execute(
                "INSERT INTO fetch_log(show_key, is_target, fetched_at_ms) VALUES (?, ?, ?)",
                (str(show_key), 1 if is_target else 0, ts),
            )

    def count_recent_non_target_fetches(self, now_ms: int, window_ms: int = 3600_000) -> int:
        cutoff = int(now_ms) - int(window_ms)
        row = self._conn.execute(
            "SELECT COUNT(*) AS total FROM fetch_log WHERE is_target = 0 AND fetched_at_ms >= ?",
            (cutoff,),
        ).fetchone()
        return int(row["total"]) if row else 0

    def get_non_target_cap_wait_ms(
        self,
        now_ms: int,
        *,
        cap_per_hour: int = 6,
        window_ms: int = 3600_000,
    ) -> int:
        """Return milliseconds until a non-target fetch slot frees up under the rolling hourly cap."""
        cutoff = int(now_ms) - int(window_ms)
        rows = self._conn.execute(
            """
            SELECT fetched_at_ms
            FROM fetch_log
            WHERE is_target = 0 AND fetched_at_ms >= ?
            ORDER BY fetched_at_ms ASC
            """,
            (cutoff,),
        ).fetchall()
        cap = max(1, int(cap_per_hour))
        if len(rows) < cap:
            return 0
        blocking_ts = int(rows[len(rows) - cap]["fetched_at_ms"])
        return max(0, (blocking_ts + int(window_ms) + 1) - int(now_ms))

    def count_recent_fetches(self, now_ms: int, window_ms: int = 3600_000) -> int:
        cutoff = int(now_ms) - int(window_ms)
        run_row = self._conn.execute(
            "SELECT COALESCE(SUM(fetch_count), 0) AS total FROM sweep_runs WHERE started_at_ms >= ?",
            (cutoff,),
        ).fetchone()
        kf_row = self._conn.execute(
            "SELECT COUNT(*) AS total FROM seat_keyframes WHERE captured_at_ms >= ?",
            (cutoff,),
        ).fetchone()
        fl_row = self._conn.execute(
            "SELECT COUNT(*) AS total FROM fetch_log WHERE fetched_at_ms >= ?",
            (cutoff,),
        ).fetchone()
        runs_total = int(run_row["total"]) if run_row else 0
        kf_total = int(kf_row["total"]) if kf_row else 0
        fl_total = int(fl_row["total"]) if fl_row else 0
        return max(runs_total, kf_total, fl_total)

    def can_send_prime_alert(
        self,
        show_key: str,
        now_ms: int,
        *,
        cooldown_ms: int = PRIME_REOPEN_COOLDOWN_MS,
    ) -> bool:
        row = self._conn.execute(
            "SELECT last_alert_ms FROM alert_cooldowns WHERE show_key = ?",
            (show_key,),
        ).fetchone()
        if row is None:
            return True
        return (int(now_ms) - int(row["last_alert_ms"])) >= int(cooldown_ms)

    def mark_prime_alert_sent(self, show_key: str, now_ms: int) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO alert_cooldowns(show_key, last_alert_ms) VALUES (?, ?)
                ON CONFLICT(show_key) DO UPDATE SET last_alert_ms = excluded.last_alert_ms
                """,
                (show_key, int(now_ms)),
            )

    def get_pending_prime_alert(self, show_key: str) -> list[str]:
        row = self._conn.execute(
            "SELECT seat_ids_json FROM pending_prime_alerts WHERE show_key = ?",
            (show_key,),
        ).fetchone()
        if row is None or not row["seat_ids_json"]:
            return []
        try:
            items = json.loads(str(row["seat_ids_json"]))
        except (TypeError, ValueError):
            return []
        return [str(s) for s in items if str(s).strip()]

    def queue_pending_prime_alert(
        self,
        show_key: str,
        seat_ids: Sequence[str],
        queued_at_ms: int,
    ) -> None:
        existing = self.get_pending_prime_alert(show_key)
        merged = list(dict.fromkeys([*existing, *(str(s) for s in seat_ids if str(s).strip())]))
        if not merged:
            return
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO pending_prime_alerts(show_key, seat_ids_json, queued_at_ms)
                VALUES (?, ?, ?)
                ON CONFLICT(show_key) DO UPDATE SET
                    seat_ids_json = excluded.seat_ids_json,
                    queued_at_ms = excluded.queued_at_ms
                """,
                (show_key, json.dumps(merged, ensure_ascii=True, separators=(",", ":")), int(queued_at_ms)),
            )

    def clear_pending_prime_alert(self, show_key: str) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM pending_prime_alerts WHERE show_key = ?",
                (show_key,),
            )

    def get_open_seat_ids(self, show_key: str) -> set[str]:
        kf, seats, _rows_order, states = self.get_frame_layout_and_states(show_key)
        if kf is None or not seats or not states:
            return set()
        open_ids: set[str] = set()
        for seat, state in zip(seats, states):
            if int(state) == STATE_OPEN:
                sid = str(seat.get("seat_id") or seat.get("id") or "").strip()
                if sid:
                    open_ids.add(sid)
        return open_ids

    def get_last_relay_time(self, show_key: str) -> int | None:
        row = self._conn.execute(
            "SELECT last_relay_ms FROM relay_state WHERE show_key = ?",
            (show_key,),
        ).fetchone()
        return int(row["last_relay_ms"]) if row and row["last_relay_ms"] is not None else None

    def mark_relay_sent(self, show_key: str, now_ms: int) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO relay_state(show_key, last_relay_ms) VALUES (?, ?)
                ON CONFLICT(show_key) DO UPDATE SET last_relay_ms = excluded.last_relay_ms
                """,
                (show_key, int(now_ms)),
            )

    def get_show_meta(self, show_key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT show_key, theatre_name, movie_name, format_label,
                   show_date, show_time, seat_url, first_seen_ms, last_seen_ms, status
            FROM show_meta
            WHERE show_key = ?
            """,
            (show_key,),
        ).fetchone()
        return dict(row) if row else None

    def get_frame_layout_and_states(
        self,
        show_key: str,
        keyframe_id: int | None = None,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[str], list[int]]:
        if keyframe_id is not None:
            kf = self._conn.execute(
                """
                SELECT id, layout_hash, captured_at_ms, occupancy_blob,
                       open_count, booked_count, blocked_count
                FROM seat_keyframes
                WHERE show_key = ? AND id = ?
                """,
                (show_key, int(keyframe_id)),
            ).fetchone()
        else:
            kf = self._conn.execute(
                """
                SELECT id, layout_hash, captured_at_ms, occupancy_blob,
                       open_count, booked_count, blocked_count
                FROM seat_keyframes
                WHERE show_key = ?
                ORDER BY captured_at_ms DESC, id DESC
                LIMIT 1
                """,
                (show_key,),
            ).fetchone()
        if kf is None:
            return None, [], [], []
        layout_cache: dict[str, tuple[list[dict[str, Any]], list[str]]] = {}
        seats, rows_order = self._get_layout_cached(str(kf["layout_hash"]), layout_cache)
        states = unpack_occupancy(bytes(kf["occupancy_blob"]), len(seats)) if seats else []
        return dict(kf), seats, rows_order, states

    def get_recent_event_summaries(
        self,
        show_key: str,
        *,
        limit: int = 6,
        max_seats_per_event: int = 10,
    ) -> list[dict[str, Any]]:
        """Summarize recent transitions grouped by snapshot timestamp (newest first)."""
        fetch_cap = max(120, limit * 80)
        rows = self._conn.execute(
            """
            SELECT captured_at_ms, seat_id, row_label, from_state, to_state, event_type, is_prime_row
            FROM seat_transitions
            WHERE show_key = ?
            ORDER BY captured_at_ms DESC, id DESC
            LIMIT ?
            """,
            (show_key, fetch_cap),
        ).fetchall()
        if not rows:
            return []

        grouped: dict[int, list[sqlite3.Row]] = {}
        for row in rows:
            grouped.setdefault(int(row["captured_at_ms"]), []).append(row)

        summaries: list[dict[str, Any]] = []
        seat_cap = max(1, max_seats_per_event)
        for ts in sorted(grouped.keys(), reverse=True):
            items = grouped[ts]
            opened_cnt = sum(1 for r in items if int(r["to_state"]) == STATE_OPEN)
            closed_cnt = sum(1 for r in items if int(r["to_state"]) == STATE_BOOKED)
            ev_types = {str(r["event_type"]) for r in items}
            has_prime_open = any(int(r["to_state"]) == STATE_OPEN and int(r["is_prime_row"]) == 1 for r in items)
            prime_reopened = sorted(
                dict.fromkeys(
                    str(r["seat_id"])
                    for r in items
                    if int(r["to_state"]) == STATE_OPEN
                    and int(r["from_state"]) in (STATE_BOOKED, STATE_BLOCKED)
                    and str(r["row_label"]).upper() in ALERT_PRIME_ROW_SET
                ),
                key=_seat_natural_sort_key,
            )

            if "BLOCK_OPENED" in ev_types or opened_cnt >= BLOCK_OPEN_THRESHOLD:
                dom_type = "BLOCK_OPENED"
            elif has_prime_open:
                dom_type = "PRIME_ROW_OPENED"
            elif "CANCEL_REOPEN" in ev_types:
                dom_type = "CANCEL_REOPEN"
            elif "HOLD_RELEASED" in ev_types:
                dom_type = "HOLD_RELEASED"
            elif "HEAVY_BOOKING" in ev_types or closed_cnt >= HEAVY_BOOKING_THRESHOLD:
                dom_type = "HEAVY_BOOKING"
            else:
                dom_type = max(ev_types, key=lambda et: _EVENT_DOT_PRIORITY.get(et, 0))

            if dom_type in {"BLOCK_OPENED", "PRIME_ROW_OPENED", "CANCEL_REOPEN", "HOLD_RELEASED"}:
                seat_ids = [str(r["seat_id"]) for r in items if int(r["to_state"]) == STATE_OPEN]
                unique_seats = list(dict.fromkeys(prime_reopened + seat_ids))[:seat_cap]
            else:
                seat_ids = [str(r["seat_id"]) for r in items]
                unique_seats = list(dict.fromkeys(seat_ids))[:seat_cap]

            summaries.append(
                {
                    "event_type": dom_type,
                    "seat_ids": unique_seats,
                    "prime_reopened_seats": prime_reopened[:seat_cap],
                    "delta_open": opened_cnt,
                    "delta_booked": closed_cnt,
                    "ts": ts,
                }
            )
            if len(summaries) >= max(1, limit):
                break
        return summaries

    def mark_past_shows(self, now_ms: int | None = None) -> int:
        """Flip status='PAST' for ended shows without deleting archived data."""
        ref_ms = _now_ms() if now_ms is None else int(now_ms)
        rows = self._conn.execute(
            "SELECT show_key, show_date, show_time, status FROM show_meta"
        ).fetchall()
        to_mark: list[str] = []
        for row in rows:
            status = str(row["status"] or "").strip().upper()
            if status in {"PAST", "EXPIRED"}:
                continue
            if is_show_past(str(row["show_date"] or ""), str(row["show_time"] or ""), ref_ms):
                to_mark.append(str(row["show_key"]))
        if not to_mark:
            return 0
        with self._conn:
            self._conn.executemany(
                "UPDATE show_meta SET status = 'PAST' WHERE show_key = ?",
                [(sk,) for sk in to_mark],
            )
        return len(to_mark)

    def get_resume_state(
        self,
        now_ms: int | None = None,
        *,
        alert_show_date: str | None = None,
        alert_show_time: str | None = None,
        active_shows: Sequence[Mapping[str, Any]] | None = None,
        failure_backoff_until_ms: Mapping[str, int] | None = None,
        non_target_cap_per_hour: int = 6,
    ) -> dict[str, int | None]:
        """Return DB resume metrics: show_count, last_activity_ms, paused_ms, next_due_in_ms."""
        ref_ms = _now_ms() if now_ms is None else int(now_ms)
        show_row = self._conn.execute("SELECT COUNT(*) AS cnt FROM show_meta").fetchone()
        show_count = int(show_row["cnt"]) if show_row else 0
        sr_row = self._conn.execute("SELECT MAX(finished_at_ms) AS max_ts FROM sweep_runs").fetchone()
        kf_row = self._conn.execute("SELECT MAX(captured_at_ms) AS max_ts FROM seat_keyframes").fetchone()
        sr_ts = int(sr_row["max_ts"]) if (sr_row and sr_row["max_ts"] is not None) else 0
        kf_ts = int(kf_row["max_ts"]) if (kf_row and kf_row["max_ts"] is not None) else 0
        last_activity_ms = max(sr_ts, kf_ts) or None
        paused_ms = max(0, ref_ms - last_activity_ms) if last_activity_ms is not None else None

        has_target_filter = bool(alert_show_date or alert_show_time)
        next_due_in_ms: int | None = None
        if active_shows is not None:
            shows = [dict(s) for s in active_shows]
        else:
            shows = self.list_shows()
        target_active_24h = False
        if has_target_filter:
            for show in shows:
                if matches_alert_target(
                    str(show.get("show_date") or ""),
                    str(show.get("show_time") or ""),
                    alert_show_date=alert_show_date,
                    alert_show_time=alert_show_time,
                ):
                    st_ms = _parse_show_start_ms(
                        str(show.get("show_date") or ""),
                        str(show.get("show_time") or ""),
                    )
                    if st_ms is not None and 0 <= (st_ms - ref_ms) <= 24 * 3600_000:
                        target_active_24h = True
                        break
        non_target_wait_ms = (
            self.get_non_target_cap_wait_ms(ref_ms, cap_per_hour=non_target_cap_per_hour)
            if target_active_24h
            else 0
        )
        for show in shows:
            if str(show.get("is_available") or "").strip() == "0":
                status = "SOLD_OUT"
            else:
                status = str(show.get("status") or "OPEN").strip().upper()
            if status in {"EXPIRED", "PAST"} or (active_shows is not None and status == "SOLD_OUT"):
                continue
            show_date = str(show.get("show_date") or "")
            show_time = str(show.get("show_time") or "")
            if is_show_past(show_date, show_time, ref_ms):
                continue
            sk = show["show_key"]
            is_target = has_target_filter and matches_alert_target(
                show_date,
                show_time,
                alert_show_date=alert_show_date,
                alert_show_time=alert_show_time,
            )
            backoff_until = (failure_backoff_until_ms or {}).get(sk)
            last_kf_ms = self.get_latest_keyframe_time(sk)
            if last_kf_ms is None:
                remaining_ms = max(0, backoff_until - ref_ms) if backoff_until is not None else 0
                if not is_target and non_target_wait_ms > 0:
                    remaining_ms = max(remaining_ms, non_target_wait_ms)
                if next_due_in_ms is None or remaining_ms < next_due_in_ms:
                    next_due_in_ms = remaining_ms
                continue
            last_seen_raw = show.get("last_seen_ms")
            last_seen_ms = int(last_seen_raw) if last_seen_raw is not None else 0
            if active_shows is not None:
                meta = self.get_show_meta(sk)
                if meta and meta.get("last_seen_ms") is not None:
                    last_seen_ms = max(last_seen_ms, int(meta["last_seen_ms"]))
            last_ms = max(last_kf_ms, last_seen_ms)
            start_ms = _parse_show_start_ms(show_date, show_time)
            min_s, _max_s = compute_show_recheck_interval_seconds(
                start_ms, ref_ms, status=status, is_target=is_target
            )
            remaining_ms = max(0, (last_ms + int(min_s * 1000)) - ref_ms)
            if not is_target and non_target_wait_ms > 0:
                remaining_ms = max(remaining_ms, non_target_wait_ms)
            if backoff_until is not None:
                remaining_ms = max(remaining_ms, max(0, backoff_until - ref_ms))
            if next_due_in_ms is None or remaining_ms < next_due_in_ms:
                next_due_in_ms = remaining_ms

        return {
            "show_count": show_count,
            "last_activity_ms": last_activity_ms,
            "paused_ms": paused_ms,
            "next_due_in_ms": next_due_in_ms,
        }

    def export_report_payload(
        self,
        selected_show_key: str | None = None,
        *,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Build the self-contained JSON payload consumed by the offline HTML visualizer."""
        ref_ms = _now_ms() if now_ms is None else int(now_ms)
        shows = self.list_shows()
        layouts_out: dict[str, dict[str, Any]] = {}
        live_out: list[dict[str, Any]] = []
        past_out: list[dict[str, Any]] = []
        layout_cache: dict[str, tuple[list[dict[str, Any]], list[str]]] = {}

        for show in shows:
            sk = show["show_key"]
            analytics, frames, _ = self._compute_show_analytics_and_frames(
                sk,
                include_frames=True,
                layouts_out=layouts_out,
                layout_cache=layout_cache,
            )
            status_upper = str(show["status"] or "").strip().upper()
            past_flag = status_upper in {"PAST", "EXPIRED"} or is_show_past(
                str(show["show_date"] or ""),
                str(show["show_time"] or ""),
                ref_ms,
            )
            item = {
                "show_key": sk,
                "theatre_name": show["theatre_name"],
                "movie_name": show["movie_name"],
                "format_label": show["format_label"],
                "show_date": show["show_date"],
                "show_time": show["show_time"],
                "status": show["status"],
                "is_past": past_flag,
                "analytics": analytics,
                "frames": frames,
            }
            if past_flag:
                past_out.append(item)
            else:
                live_out.append(item)

        def _sort_key(s: Mapping[str, Any]) -> tuple[str, int, str]:
            mins = parse_time_to_minutes(str(s.get("show_time") or ""))
            return (
                str(s.get("show_date") or "9999-99-99"),
                mins if mins is not None else 10**6,
                str(s.get("show_key") or ""),
            )

        live_out.sort(key=_sort_key)
        past_out.sort(key=_sort_key)
        shows_out = live_out + past_out

        default_selected = live_out[0]["show_key"] if live_out else (past_out[0]["show_key"] if past_out else "")
        selected = selected_show_key if (
            selected_show_key and any(s["show_key"] == selected_show_key for s in shows_out)
        ) else default_selected

        return {
            "generated_at_ist": format_ist_ms(ref_ms),
            "selected_show_key": selected,
            "prime_rows": list(PRIME_ROWS),
            "layouts": layouts_out,
            "shows": shows_out,
        }


def _pack_row_major_summary(
    layout_seats: Sequence[Mapping[str, Any]],
    rows_order: Sequence[str],
    states: Sequence[int],
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]]]:
    """Build row-major 2-bit occupancy base64, row lengths, row counts, and prime-row stats."""
    by_row: dict[str, list[tuple[int, int, str, int]]] = {}
    for meta, st in zip(layout_seats, states):
        rl = _clean_space(meta.get("r")).upper() or "?"
        col = meta.get("c")
        col_key = int(col) if isinstance(col, int) and not isinstance(col, bool) else 10**9
        x_key = int(meta.get("x") or 0)
        sid = str(meta.get("id") or "")
        by_row.setdefault(rl, []).append((col_key, x_key, sid, int(st)))

    ordered_rows: list[str] = []
    seen_rows: set[str] = set()
    for rl in rows_order:
        clean_rl = _clean_space(rl).upper()
        if clean_rl in by_row and clean_rl not in seen_rows:
            ordered_rows.append(clean_rl)
            seen_rows.add(clean_rl)
    for rl in sorted(by_row.keys()):
        if rl not in seen_rows:
            ordered_rows.append(rl)

    row_major_states: list[int] = []
    layout_rows: list[dict[str, Any]] = []
    row_counts: list[dict[str, Any]] = []
    prime_rows: dict[str, dict[str, int]] = {}

    for rl in ordered_rows:
        entries = sorted(by_row[rl], key=lambda tup: (tup[0], tup[1], tup[2]))
        row_states = [tup[3] for tup in entries]
        row_major_states.extend(row_states)
        layout_rows.append({"r": rl, "n": len(row_states)})
        o_cnt = sum(1 for st in row_states if st == STATE_OPEN)
        b_cnt = sum(1 for st in row_states if st == STATE_BOOKED)
        x_cnt = sum(1 for st in row_states if st == STATE_BLOCKED)
        row_counts.append({"r": rl, "open": o_cnt, "booked": b_cnt, "blocked": x_cnt})
        if rl in PRIME_ROW_SET:
            prime_rows[rl] = {
                "open": o_cnt,
                "total": o_cnt + b_cnt,
                "max_run": _longest_open_run(row_states),
            }

    ordered_prime = {rl: prime_rows[rl] for rl in PRIME_ROWS if rl in prime_rows}
    occ_b64 = base64.b64encode(pack_occupancy(row_major_states)).decode("ascii") if row_major_states else ""
    return occ_b64, layout_rows, row_counts, ordered_prime


def _estimate_v2_envelope_bytes(
    plaintext_bytes: int,
    *,
    has_ctx: bool = True,
    ts_ms: int | None = None,
) -> int:
    b64_ct_len = ((plaintext_bytes + 16 + 2) // 3) * 4
    ts_len = len(str(int(ts_ms))) if ts_ms is not None else max(13, len(str(_now_ms())))
    # Exact canonical JSON v2 envelope overhead:
    # {"alg":"AES-256-GCM+HMAC-SHA256","ct":"<b64>","iv":"<24>","nonce":"<32>","sig":"<64>","ts":<digits>,"v":2}
    # = 201 + ts_len (+25 when "ctx":"<16>" is present).
    return b64_ct_len + 201 + ts_len + (25 if has_ctx else 0)


def _measure_relay_bytes(
    payload: Mapping[str, Any],
    *,
    auth_key: str | None = None,
    topic: str | None = None,
) -> int:
    del auth_key  # Sized deterministically without encrypting per candidate.
    raw = canonical_json(dict(payload)).encode("utf-8")
    # build_encrypted_data_payload always passes channel="ntfy-alert", so ctx is always present.
    del topic
    return _estimate_v2_envelope_bytes(len(raw), has_ctx=True)


def build_timeline_relay_payload(
    store: SeatTimelineStore,
    show_key: str,
    *,
    keyframe_id: int | None = None,
    auth_key: str | None = None,
    topic: str | None = None,
    max_bytes: int = MAX_RELAY_PAYLOAD_BYTES,
    max_events: int = 6,
    alert_show_date: str | None = None,
    alert_show_time: str | None = None,
) -> dict[str, Any]:
    """Build a bounded-size ``SEAT_TIMELINE_UPDATE`` JSON payload guaranteed under ``max_bytes`` when encrypted."""
    show = store.get_show_meta(show_key)
    if show is None:
        raise ValueError(f"No snapshot data found for show_key={show_key!r}.")
    analytics, _, target_bundle = store._compute_show_analytics_and_frames(
        show_key,
        include_frames=False,
        target_keyframe_id=keyframe_id,
        capture_target_frame=True,
    )
    if target_bundle is None:
        raise ValueError(f"No snapshot data found for show_key={show_key!r}.")
    kf, layout_seats, rows_order, states = target_bundle
    captured_at_ms = int(kf["captured_at_ms"])
    occ_b64, layout_rows, row_counts, prime_rows = _pack_row_major_summary(layout_seats, rows_order, states)
    recent_events = store.get_recent_event_summaries(show_key, limit=max(1, max_events), max_seats_per_event=10)
    allow_prime_alerts = matches_alert_target(
        str(show["show_date"] or ""),
        str(show["show_time"] or ""),
        alert_show_date=alert_show_date,
        alert_show_time=alert_show_time,
    )
    if allow_prime_alerts:
        prime_rows_placeholders = ",".join("?" for _ in ALERT_PRIME_ROWS)
        prime_reopen_rows = store._conn.execute(
            f"""
            SELECT seat_id
            FROM seat_transitions
            WHERE show_key = ?
              AND captured_at_ms = ?
              AND to_state = ?
              AND from_state IN (?, ?)
              AND UPPER(row_label) IN ({prime_rows_placeholders})
            ORDER BY id ASC
            """,
            [show_key, captured_at_ms, STATE_OPEN, STATE_BOOKED, STATE_BLOCKED, *ALERT_PRIME_ROWS],
        ).fetchall()
        current_prime_reopened = list(
            dict.fromkeys(
                s[:12]
                for s in sorted(
                    {str(r["seat_id"]) for r in prime_reopen_rows},
                    key=_seat_natural_sort_key,
                )
            )
        )
    else:
        current_prime_reopened = []

    def _trim_events(evs: Sequence[Mapping[str, Any]], cap: int, seat_cap: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for ev in evs[:cap]:
            item: dict[str, Any] = {
                "event_type": str(ev.get("event_type") or "OPENED"),
                "seat_ids": [str(s)[:12] for s in list(ev.get("seat_ids") or [])[:seat_cap]],
                "delta_open": int(ev.get("delta_open") or 0),
                "delta_booked": int(ev.get("delta_booked") or 0),
                "ts": int(ev.get("ts") or 0),
            }
            if allow_prime_alerts:
                ev_prime = [str(s)[:12] for s in list(ev.get("prime_reopened_seats") or [])[:seat_cap]]
                if ev_prime:
                    item["prime_reopened_seats"] = ev_prime
            out.append(item)
        return out

    def _make_base(
        theatre_cap: int = 80,
        movie_cap: int = 80,
        verdict_cap: int = 120,
        prime_seat_cap: int = 10,
    ) -> dict[str, Any]:
        return {
            "type": RELAY_MESSAGE_TYPE,
            "show_key": str(show["show_key"]),
            "theatre_name": str(show["theatre_name"])[:theatre_cap],
            "movie_name": str(show["movie_name"])[:movie_cap],
            "format_label": str(show["format_label"])[:32],
            "show_date": str(show["show_date"])[:16],
            "show_time": str(show["show_time"])[:16],
            "captured_at_ms": captured_at_ms,
            "open_count": int(kf["open_count"]),
            "booked_count": int(kf["booked_count"]),
            "blocked_count": int(kf["blocked_count"]),
            "prime_rows": prime_rows,
            "prime_reopened_seats": current_prime_reopened[:prime_seat_cap],
            "analytics": {
                "t50_ms": analytics["t50_ms"],
                "t90_ms": analytics["t90_ms"],
                "book_score": analytics["best_time_score"],
                "verdict": str(analytics["recommendation"] or "")[:verdict_cap],
            },
        }

    candidates: list[dict[str, Any]] = []
    if occ_b64 and layout_rows:
        c1 = _make_base(prime_seat_cap=10)
        c1["events"] = _trim_events(recent_events, max_events, 10)
        c1["occupancy_b64"] = occ_b64
        c1["layout_rows"] = layout_rows
        c1["row_counts"] = row_counts
        candidates.append(c1)

        c2 = _make_base(prime_seat_cap=8)
        c2["events"] = _trim_events(recent_events, min(max_events, 5), 8)
        c2["occupancy_b64"] = occ_b64
        c2["layout_rows"] = layout_rows
        candidates.append(c2)

    c3 = _make_base(prime_seat_cap=8)
    c3["events"] = _trim_events(recent_events, min(max_events, 5), 8)
    c3["row_counts"] = row_counts
    candidates.append(c3)

    c4 = _make_base(theatre_cap=60, movie_cap=60, verdict_cap=80, prime_seat_cap=5)
    c4["events"] = _trim_events(recent_events, 3, 5)
    c4["row_counts"] = row_counts
    candidates.append(c4)

    c5 = _make_base(theatre_cap=48, movie_cap=48, verdict_cap=64, prime_seat_cap=4)
    c5["events"] = _trim_events(recent_events, 2, 4)
    candidates.append(c5)

    c6 = _make_base(theatre_cap=40, movie_cap=40, verdict_cap=48, prime_seat_cap=0)
    c6["events"] = []
    candidates.append(c6)

    for candidate in candidates:
        if _measure_relay_bytes(candidate, auth_key=auth_key, topic=topic) < max_bytes:
            return candidate
    return candidates[-1]


def should_send_timeline_relay(
    store: SeatTimelineStore,
    show_key: str,
    now_ms: int,
    *,
    wave_tags: Sequence[str] = (),
    transitions: Sequence[RecordedTransition] = (),
    interval_seconds: float = RELAY_DEFAULT_INTERVAL_SECONDS,
    min_gap_seconds: float = RELAY_MIN_GAP_SECONDS,
) -> tuple[bool, str]:
    """Gate PC->phone timeline relays with configurable interval, significant-event bypass, and hard min gap."""
    last_ms = store.get_last_relay_time(show_key)
    if last_ms is None:
        return True, "initial"
    elapsed_ms = int(now_ms) - last_ms
    min_gap_ms = max(0, int(round(min_gap_seconds * 1000.0)))
    if elapsed_ms < min_gap_ms:
        return False, "min_gap"
    has_significant = any(tag in RELAY_SIGNIFICANT_EVENTS for tag in wave_tags) or any(
        tr.event_type in RELAY_SIGNIFICANT_EVENTS for tr in transitions
    )
    if has_significant:
        return True, "significant"
    interval_ms = max(min_gap_ms, int(round(interval_seconds * 1000.0)))
    if elapsed_ms >= interval_ms:
        return True, "interval"
    return False, "interval_wait"


async def send_timeline_relay_if_eligible(
    store: SeatTimelineStore,
    cfg: NotificationConfig,
    ingest: SnapshotIngestResult,
    *,
    interval_seconds: float = RELAY_DEFAULT_INTERVAL_SECONDS,
    min_gap_seconds: float = RELAY_MIN_GAP_SECONDS,
    sender: Any = None,
    alert_show_date: str | None = None,
    alert_show_time: str | None = None,
) -> bool:
    """Send a silent E2E-encrypted v2 ``SEAT_TIMELINE_UPDATE`` relay when eligible."""
    auth_key = (cfg.effective_auth_key or "").strip()
    if not auth_key:
        logger.warning("[RELAY] Skipping phone relay: auth_key/remote_pin not configured (refusing plaintext).")
        return False

    eff_min_gap = max(RELAY_MIN_GAP_SECONDS, float(min_gap_seconds))
    allowed, reason = should_send_timeline_relay(
        store,
        ingest.show_key,
        ingest.captured_at_ms,
        wave_tags=ingest.wave_tags,
        transitions=ingest.transitions,
        interval_seconds=interval_seconds,
        min_gap_seconds=eff_min_gap,
    )
    if not allowed:
        logger.debug("[RELAY] Suppressed %s (%s)", ingest.show_key, reason)
        return False

    topic = sanitize_ntfy_topic(cfg.ntfy_topic) or None
    relay_dict = build_timeline_relay_payload(
        store,
        ingest.show_key,
        keyframe_id=ingest.keyframe_id,
        auth_key=auth_key,
        topic=topic,
        max_bytes=MAX_RELAY_PAYLOAD_BYTES,
        alert_show_date=alert_show_date,
        alert_show_time=alert_show_time,
    )
    ntfy_payload = build_encrypted_data_payload(
        cfg,
        data=relay_dict,
        alert_type=RELAY_MESSAGE_TYPE,
        priority="default",
    )
    payload_len = len(ntfy_payload.body.encode("utf-8"))
    if payload_len >= MAX_RELAY_PAYLOAD_BYTES:
        logger.warning(
            "[RELAY] Skipping %s: encrypted payload (%d bytes) exceeds safety limit (%d bytes).",
            ingest.show_key,
            payload_len,
            MAX_RELAY_PAYLOAD_BYTES,
        )
        return False

    send_fn = sender or send_ntfy
    ok = bool(await send_fn(ntfy_payload))
    if ok:
        store.mark_relay_sent(ingest.show_key, ingest.captured_at_ms)
        logger.info(
            "[RELAY] Sent %s (%s, %d bytes, grid=%s)",
            ingest.show_key,
            reason,
            payload_len,
            "yes" if "occupancy_b64" in relay_dict else "rows-only",
        )
    return ok


def build_prime_reopen_payload(
    cfg: NotificationConfig,
    *,
    movie_name: str,
    theatre_name: str,
    show_date: str,
    show_time: str,
    format_label: str,
    seat_ids: Sequence[str],
    seat_url: str = "",
) -> NtfyPayload:
    """Build a silent default-priority encrypted v2 ntfy alert when rows H/F/I reopen."""
    unique_seats = list(dict.fromkeys(str(s) for s in seat_ids if str(s).strip()))
    preview = ", ".join(unique_seats[:10]) + (f" (+{len(unique_seats) - 10} more)" if len(unique_seats) > 10 else "")
    title = f"Prime row reopened: {movie_name} ({show_date} {show_time})"
    lines = [
        f"Theatre: {theatre_name} ({_dedupe_format_label(format_label) or 'IMAX 2D'})",
        f"Show: {show_date} {show_time}",
        f"Reopened prime seats (H/F/I): {preview}",
        "Silent update (30m cooldown per show).",
    ]
    if seat_url and is_district_https_url(seat_url):
        lines.append(f"Link: {seat_url}")
    return build_status_payload(
        cfg,
        title=title,
        message="\n".join(lines),
        priority="default",
        tags="eyes,ticket",
    )


def maybe_send_prime_reopen_alert(
    store: SeatTimelineStore,
    cfg: NotificationConfig,
    ingest: SnapshotIngestResult,
    *,
    movie_name: str,
    theatre_name: str,
    show_date: str,
    show_time: str,
    format_label: str,
    seat_url: str = "",
    cooldown_ms: int = PRIME_REOPEN_COOLDOWN_MS,
) -> NtfyPayload | None:
    """Build and return a prime-row reopen payload if eligible under the 30m per-show cooldown."""
    if not ingest.prime_alert_seats:
        return None
    if not store.can_send_prime_alert(ingest.show_key, ingest.captured_at_ms, cooldown_ms=cooldown_ms):
        return None
    return build_prime_reopen_payload(
        cfg,
        movie_name=movie_name,
        theatre_name=theatre_name,
        show_date=show_date,
        show_time=show_time,
        format_label=format_label,
        seat_ids=ingest.prime_alert_seats,
        seat_url=seat_url,
    )


async def send_prime_reopen_alert_if_eligible(
    store: SeatTimelineStore,
    cfg: NotificationConfig,
    ingest: SnapshotIngestResult,
    *,
    movie_name: str,
    theatre_name: str,
    show_date: str,
    show_time: str,
    format_label: str,
    seat_url: str = "",
    cooldown_ms: int = PRIME_REOPEN_COOLDOWN_MS,
    sender: Any = None,
) -> bool:
    """Send a silent default-priority encrypted v2 ntfy alert when rows H/F/I reopen.

    If sending fails or the 30-minute per-show cooldown blocks it, keep the seats
    pending in SQLite. On later polls, pending seats are sent only if still open
    and the show start time has not passed.
    """
    show_start_ms = _parse_show_start_ms(show_date, show_time)
    if show_start_ms is not None and ingest.captured_at_ms > show_start_ms:
        store.clear_pending_prime_alert(ingest.show_key)
        return False

    pending_seats = store.get_pending_prime_alert(ingest.show_key)
    fresh_seats = list(dict.fromkeys(str(s) for s in ingest.prime_alert_seats if str(s).strip()))
    if pending_seats:
        open_ids = store.get_open_seat_ids(ingest.show_key)
        pending_still_open = [s for s in pending_seats if s in open_ids] if open_ids else []
    else:
        pending_still_open = []

    candidate_seats = list(dict.fromkeys([*pending_still_open, *fresh_seats]))
    if not candidate_seats:
        if pending_seats:
            store.clear_pending_prime_alert(ingest.show_key)
        return False

    if not store.can_send_prime_alert(ingest.show_key, ingest.captured_at_ms, cooldown_ms=cooldown_ms):
        store.queue_pending_prime_alert(ingest.show_key, candidate_seats, ingest.captured_at_ms)
        return False

    payload = build_prime_reopen_payload(
        cfg,
        movie_name=movie_name,
        theatre_name=theatre_name,
        show_date=show_date,
        show_time=show_time,
        format_label=format_label,
        seat_ids=candidate_seats,
        seat_url=seat_url,
    )
    send_fn = sender or send_ntfy
    ok = bool(await send_fn(payload))
    if ok:
        store.mark_prime_alert_sent(ingest.show_key, ingest.captured_at_ms)
        store.clear_pending_prime_alert(ingest.show_key)
    else:
        store.queue_pending_prime_alert(ingest.show_key, candidate_seats, ingest.captured_at_ms)
    return ok


def compute_show_recheck_interval_seconds(
    show_start_ms: int | None,
    now_ms: int,
    *,
    status: str = "OPEN",
    is_target: bool = False,
) -> tuple[float, float]:
    """Return adaptive ``(min_s, max_s)`` cold-path sweep interval for a Palazzo show."""
    if show_start_ms is not None:
        delta_ms = show_start_ms - now_ms
        if 0 <= delta_ms <= 24 * 3600_000:
            if is_target:
                return (120.0, 240.0)
            if status.upper() != "SOLD_OUT":
                return (360.0, 600.0)
            return (3600.0, 7200.0)
    if status.upper() == "SOLD_OUT":
        return (3600.0, 7200.0)
    if show_start_ms is None:
        return (1500.0, 2700.0)
    hours_until = (show_start_ms - now_ms) / 3600_000.0
    if hours_until <= 24.0:
        return (600.0, 900.0)
    if hours_until <= 96.0:
        return (1500.0, 2700.0)
    return (3600.0, 7200.0)


def _parse_show_start_ms(show_date: str, show_time: str) -> int | None:
    try:
        d = date.fromisoformat(show_date)
    except ValueError:
        return None
    mins = parse_time_to_minutes(show_time)
    if mins is None:
        return None
    hh, mm = divmod(mins, 60)
    dt = datetime(d.year, d.month, d.day, hh, mm, tzinfo=IST)
    return int(dt.timestamp() * 1000)


def is_show_past(show_date: str, show_time: str, now_ms: int | None = None) -> bool:
    """Return True when parsed IST show start time + ``PAST_GRACE_MS`` <= ``now_ms``."""
    start_ms = _parse_show_start_ms(show_date, show_time)
    if start_ms is None:
        return False
    ref_ms = _now_ms() if now_ms is None else int(now_ms)
    return (start_ms + PAST_GRACE_MS) <= ref_ms


def matches_alert_target(
    show_date: str,
    show_time: str,
    *,
    alert_show_date: str | None = None,
    alert_show_time: str | None = None,
) -> bool:
    """Return True iff show matches configured target alert date/time (if specified)."""
    target_date = _clean_space(alert_show_date)
    target_time = _clean_space(alert_show_time)
    if not target_date and not target_time:
        return True
    if target_date and _clean_space(show_date) != target_date:
        return False
    if target_time:
        target_mins = parse_time_to_minutes(target_time)
        show_mins = parse_time_to_minutes(show_time)
        if target_mins is None or show_mins is None or target_mins != show_mins:
            return False
    return True


def _safe_json_for_script(data: Any) -> str:
    """Serialize JSON safely for inline ``<script type="application/json">`` with zero breakout risk."""
    raw = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _fmt_duration(ms: int | None) -> str:
    if ms is None:
        return "—"
    total_min = max(0, round(ms / 60000.0))
    if total_min < 60:
        return f"{total_min}m"
    hrs, mins = divmod(total_min, 60)
    return f"{hrs}h {mins:02d}m"


def format_seat_timeline_summary(store: SeatTimelineStore) -> str:
    """Format a concise CLI summary of tracked Palazzo shows and booking analytics."""
    shows = store.list_shows()
    if not shows:
        return "No Palazzo seat snapshots recorded yet."
    lines = [f"Palazzo Seat Timeline Summary ({len(shows)} show(s)):", ""]
    for show in shows:
        an = store.compute_show_analytics(show["show_key"])
        surv = an["row_survival_ms"]
        fill_pct = round(an["latest_fill_ratio"] * 100.0, 1)
        lines.append(
            f"- {format_short_show_date(show['show_date'])} {format_short_show_time(show['show_time'])} [{show['format_label']}] | "
            f"open={an['latest_open_count']} booked={an['latest_booked_count']} ({fill_pct}% full) | "
            f"t50={_fmt_duration(an['t50_ms'])} t90={_fmt_duration(an['t90_ms'])} | "
            f"H={_fmt_duration(surv.get('H'))} F={_fmt_duration(surv.get('F'))} I={_fmt_duration(surv.get('I'))} | "
            f"reopens={an['total_reopens']} (holds={an['hold_releases']}, cancels={an['cancel_reopens']}, waves={an['block_opens']}) | "
            f"score={an['best_time_score']}/100"
        )
    return "\n".join(lines)


REPORT_CSP_CONTENT = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data:; base-uri 'none'; form-action 'none'"
)


def get_report_css() -> str:
    """Return the CSS stylesheet body used by the single-file offline HTML player."""
    start_tag = "<style>"
    end_tag = "</style>"
    s_idx = _HTML_TEMPLATE.find(start_tag)
    e_idx = _HTML_TEMPLATE.find(end_tag, s_idx + len(start_tag)) if s_idx != -1 else -1
    if s_idx == -1 or e_idx == -1:
        return ""
    return _HTML_TEMPLATE[s_idx + len(start_tag) : e_idx]


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'">
<title>__PAGE_TITLE__</title>
<style>
:root{
  --bg:#0b1120;--panel:#111827;--panel2:#0f172a;--border:#1f2937;
  --text:#e5e7eb;--muted:#94a3b8;--open:#10b981;--booked:#334155;--blocked:#1e293b;--unknown:#64748b;
  --dot-prime:#22c55e;--dot-hold:#38bdf8;--dot-cancel:#f59e0b;--dot-block:#a855f7;--dot-heavy:#ef4444;
  --accent:#38bdf8;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;padding:18px}
.wrap{max-width:1360px;margin:0 auto;display:flex;flex-direction:column;gap:14px}
.topbar{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:14px 18px}
.brand h1{margin:0;font-size:18px;letter-spacing:.2px}
.brand p{margin:2px 0 0;color:var(--muted);font-size:12px}
.select-row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.tab-group{display:inline-flex;gap:4px;background:var(--panel2);border:1px solid #334155;border-radius:8px;padding:2px}
.tab-btn{background:transparent;border:none;color:var(--muted);padding:5px 10px;border-radius:6px;font-size:12px;font-weight:600;cursor:pointer}
.tab-btn:hover{color:var(--text)}
.tab-btn.active{background:#0284c7;color:#fff}
select,button{background:var(--panel2);color:var(--text);border:1px solid #334155;border-radius:8px;padding:7px 11px;font-size:13px;cursor:pointer}
button:hover,select:hover{border-color:#64748b}
button.primary{background:#0284c7;border-color:#0284c7;color:#fff;font-weight:600}
button:disabled{opacity:.45;cursor:not-allowed}
.card{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:14px 16px}
.scrubber-card{display:flex;flex-direction:column;gap:10px}
.scrubber-meta{display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;align-items:center}
.ts-badge{font-family:ui-monospace,Consolas,monospace;font-size:13px;color:#f8fafc;background:#1e293b;padding:4px 9px;border-radius:6px}
.scrubber-wrap{position:relative;height:38px;display:flex;align-items:center;padding:0 8px}
.scrubber-track{position:relative;width:100%;height:8px;background:#1e293b;border-radius:999px}
.scrubber-progress{position:absolute;left:0;top:0;height:100%;background:linear-gradient(90deg,#0284c7,#38bdf8);border-radius:999px;pointer-events:none}
#timeline-slider{position:absolute;left:0;top:0;width:100%;height:38px;margin:0;opacity:0.01;cursor:pointer;z-index:2}
.scrubber-thumb{position:absolute;top:50%;width:16px;height:16px;border-radius:50%;background:#f8fafc;border:2px solid #0284c7;transform:translate(-50%,-50%);pointer-events:none;z-index:3;box-shadow:0 0 0 3px rgba(56,189,248,.22)}
.marker-layer{position:absolute;left:0;right:0;top:0;height:100%;z-index:4;pointer-events:none}
.dot{position:absolute;top:50%;width:12px;height:12px;border-radius:50%;transform:translate(-50%,-50%);border:2px solid var(--panel);pointer-events:auto;cursor:pointer;padding:0;transition:transform .12s ease}
.dot:hover,.dot:focus-visible{transform:translate(-50%,-50%) scale(1.45);outline:none;z-index:6}
.dot.active{box-shadow:0 0 0 3px rgba(255,255,255,.45)}
.dot-PRIME_ROW_OPENED{background:var(--dot-prime)}
.dot-HOLD_RELEASED{background:var(--dot-hold)}
.dot-CANCEL_REOPEN{background:var(--dot-cancel)}
.dot-BLOCK_OPENED{background:var(--dot-block)}
.dot-HEAVY_BOOKING{background:var(--dot-heavy)}
.controls{display:flex;gap:8px;align-items:center;flex-wrap:wrap;justify-content:space-between}
.ctrl-left,.legend{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.leg{display:inline-flex;align-items:center;gap:5px;font-size:12px;color:var(--muted)}
.leg i{display:inline-block;width:9px;height:9px;border-radius:50%}
.main-grid{display:grid;grid-template-columns:minmax(0,1fr) 310px;gap:14px}
@media(max-width:980px){.main-grid{grid-template-columns:1fr}}
.seat-stage{overflow:auto;display:flex;flex-direction:column;align-items:center;gap:8px}
.screen-bar{width:68%;max-width:520px;text-align:center;font-size:11px;letter-spacing:3px;color:#cbd5e1;padding:6px 0;border-bottom:3px solid #38bdf8;border-radius:0 0 18px 18px;margin-bottom:4px}
svg#seat-svg{max-width:100%;height:auto;display:block}
@keyframes pulseRing{0%{stroke-width:2.5px;stroke-opacity:1}50%{stroke-width:4.5px;stroke-opacity:.55}100%{stroke-width:2.5px;stroke-opacity:1}}
.seat-changed{stroke:#f8fafc;animation:pulseRing 1.1s ease-in-out infinite}
.stats-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-bottom:12px}
.stat{background:var(--panel2);border:1px solid var(--border);border-radius:8px;padding:8px 10px}
.stat .k{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.4px}
.stat .v{font-size:18px;font-weight:700;margin-top:2px}
.row-list{display:flex;flex-direction:column;gap:6px;margin-bottom:12px}
.row-bar{display:flex;align-items:center;gap:8px;font-size:12px}
.row-pill{min-width:24px;text-align:center;font-weight:700;border-radius:5px;padding:2px 5px;background:#1e293b;color:#86efac}
.bar-bg{flex:1;height:8px;background:#1e293b;border-radius:999px;overflow:hidden}
.bar-fill{height:100%;background:var(--open)}
.chips{display:flex;flex-wrap:wrap;gap:5px;max-height:140px;overflow:auto}
.chip{font-family:ui-monospace,Consolas,monospace;font-size:11px;padding:2px 6px;border-radius:5px;background:#1e293b;border:1px solid #334155}
.chip.open{border-color:#22c55e;color:#86efac}
.chip.booked{border-color:#ef4444;color:#fca5a5}
.trend-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin-bottom:12px}
.chart-wrap{width:100%;overflow-x:auto}
svg#curve-svg{width:100%;height:150px;display:block;cursor:pointer;background:var(--panel2);border:1px solid var(--border);border-radius:8px}
table{width:100%;border-collapse:collapse;font-size:12px;margin-top:10px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--border)}
th{color:var(--muted);font-weight:600}
tr.show-row{cursor:pointer}
tr.show-row:hover{background:#172033}
tr.show-row.selected{background:#0c2d48}
.tooltip{position:fixed;z-index:9999;pointer-events:none;background:#020617;color:#f8fafc;border:1px solid #475569;border-radius:8px;padding:8px 10px;font-size:12px;max-width:300px;box-shadow:0 8px 24px rgba(0,0,0,.5);display:none}
.tooltip .tt-head{font-weight:700;margin-bottom:2px}
.tooltip .tt-sub{color:#cbd5e1;font-size:11px;margin-top:2px}
.empty{padding:36px;text-align:center;color:var(--muted)}
</style>
</head>
<body>
<div class="wrap">
  <header class="topbar">
    <div class="brand">
      <h1>Palazzo Seat Open/Close Timeline</h1>
      <p id="subtitle">Offline read-only replay &amp; weekly booking trends</p>
    </div>
    <div class="select-row">
      <div class="tab-group" role="tablist" aria-label="Show archive filter">
        <button id="tab-live" type="button" class="tab-btn active" role="tab" aria-selected="true">Live (0)</button>
        <button id="tab-past" type="button" class="tab-btn" role="tab" aria-selected="false">Past Archive (0)</button>
      </div>
      <label for="show-select" style="color:var(--muted);font-size:12px">Showtime:</label>
      <select id="show-select" aria-label="Select Palazzo showtime"></select>
    </div>
  </header>

  <section id="empty-state" class="card empty" style="display:none">
    No Palazzo seat snapshots recorded yet. Run <code>python track_pattern.py --track-seats --once</code> to populate <code>logs/seat_timeline.db</code>.
  </section>

  <section id="app-body" style="display:none;flex-direction:column;gap:14px">
    <div class="card scrubber-card">
      <div class="scrubber-meta">
        <div><span class="ts-badge" id="frame-ist">—</span> <span id="frame-counter" style="color:var(--muted);font-size:12px;margin-left:6px"></span></div>
        <div id="frame-event-note" style="font-size:12px;color:#cbd5e1"></div>
      </div>
      <div class="scrubber-wrap" id="scrubber-wrap">
        <div class="scrubber-track" id="scrubber-track">
          <div class="scrubber-progress" id="scrubber-progress"></div>
        </div>
        <div class="marker-layer" id="marker-layer"></div>
        <input type="range" id="timeline-slider" min="0" max="0" value="0" step="1" aria-label="Timeline scrubber">
        <div class="scrubber-thumb" id="scrubber-thumb"></div>
      </div>
      <div class="controls">
        <div class="ctrl-left">
          <button id="btn-prev" type="button">Prev Event</button>
          <button id="btn-play" type="button" class="primary">Play</button>
          <button id="btn-next" type="button">Next Event</button>
          <select id="speed-select" aria-label="Playback speed">
            <option value="0.5">0.5x</option>
            <option value="1" selected>1x</option>
            <option value="2">2x</option>
            <option value="4">4x</option>
          </select>
        </div>
        <div class="legend">
          <span class="leg"><i style="background:var(--dot-prime)"></i>Prime Row (H/F/I/G/E)</span>
          <span class="leg"><i style="background:var(--dot-hold)"></i>Hold Released (&le;18m)</span>
          <span class="leg"><i style="background:var(--dot-cancel)"></i>Cancel Reopen (&gt;18m)</span>
          <span class="leg"><i style="background:var(--dot-block)"></i>Block Opened (&ge;4)</span>
          <span class="leg"><i style="background:var(--dot-heavy)"></i>Heavy Booking (&ge;6)</span>
        </div>
      </div>
    </div>

    <div class="main-grid">
      <div class="card seat-stage">
        <div class="screen-bar">SCREEN THIS WAY</div>
        <svg id="seat-svg" role="img" aria-label="Palazzo auditorium seat map"></svg>
      </div>
      <aside class="card">
        <div class="stats-grid">
          <div class="stat"><div class="k">Open</div><div class="v" id="st-open" style="color:var(--open)">0</div></div>
          <div class="stat"><div class="k">Booked</div><div class="v" id="st-booked">0</div></div>
          <div class="stat"><div class="k">Blocked</div><div class="v" id="st-blocked" style="color:var(--muted)">0</div></div>
          <div class="stat"><div class="k">Changed Now</div><div class="v" id="st-delta" style="color:var(--accent)">0</div></div>
        </div>
        <div style="font-size:12px;color:var(--muted);margin-bottom:6px;font-weight:600">Preferred Rows (H / F / I / G / E)</div>
        <div class="row-list" id="prime-row-bars"></div>
        <div style="font-size:12px;color:var(--muted);margin:10px 0 6px;font-weight:600">Changed Seats This Frame</div>
        <div class="chips" id="changed-chips"></div>
      </aside>
    </div>

    <section class="card">
      <h2 style="margin:0 0 10px;font-size:15px">Best-Time-to-Book &amp; Weekly Palazzo Trends</h2>
      <div class="trend-grid" id="trend-cards"></div>
      <div class="chart-wrap">
        <svg id="curve-svg" viewBox="0 0 900 150" preserveAspectRatio="none" aria-label="Occupancy fill curve"></svg>
      </div>
      <div style="margin-top:8px;font-size:12px;color:#cbd5e1" id="recommendation-line"></div>
      <div style="overflow-x:auto">
        <table id="shows-table">
          <thead>
            <tr>
              <th>Date</th><th>Showtime</th><th>Format</th><th>Open/Total</th>
              <th>t50</th><th>t90</th><th>H / F / I Survival</th><th>Reopens</th><th>Score</th>
            </tr>
          </thead>
          <tbody id="shows-tbody"></tbody>
        </table>
      </div>
    </section>
  </section>
</div>
<div class="tooltip" id="tooltip" role="tooltip"></div>
<script type="application/json" id="timeline-data">__DATA_JSON__</script>
<script>
(function(){
  "use strict";
  const SVG_NS = "http://www.w3.org/2000/svg";
  const DATA = JSON.parse(document.getElementById("timeline-data").textContent || "{}");
  const SHOWS = Array.isArray(DATA.shows) ? DATA.shows : [];
  const LAYOUTS = DATA.layouts || {};
  const PRIME_ROWS = Array.isArray(DATA.prime_rows) ? DATA.prime_rows : ["H","F","I","G","E"];
  const STATE_LABEL = ["OPEN","BOOKED","BLOCKED","UNKNOWN"];
  const STATE_COLOR = ["#10b981","#334155","#1e293b","#64748b"];
  const DOT_COLORS = {
    PRIME_ROW_OPENED:"#22c55e",
    HOLD_RELEASED:"#38bdf8",
    CANCEL_REOPEN:"#f59e0b",
    BLOCK_OPENED:"#a855f7",
    HEAVY_BOOKING:"#ef4444"
  };

  const els = {
    subtitle: document.getElementById("subtitle"),
    tabLive: document.getElementById("tab-live"),
    tabPast: document.getElementById("tab-past"),
    showSelect: document.getElementById("show-select"),
    empty: document.getElementById("empty-state"),
    body: document.getElementById("app-body"),
    slider: document.getElementById("timeline-slider"),
    progress: document.getElementById("scrubber-progress"),
    thumb: document.getElementById("scrubber-thumb"),
    markers: document.getElementById("marker-layer"),
    frameIst: document.getElementById("frame-ist"),
    frameCounter: document.getElementById("frame-counter"),
    frameNote: document.getElementById("frame-event-note"),
    btnPrev: document.getElementById("btn-prev"),
    btnPlay: document.getElementById("btn-play"),
    btnNext: document.getElementById("btn-next"),
    speed: document.getElementById("speed-select"),
    seatSvg: document.getElementById("seat-svg"),
    stOpen: document.getElementById("st-open"),
    stBooked: document.getElementById("st-booked"),
    stBlocked: document.getElementById("st-blocked"),
    stDelta: document.getElementById("st-delta"),
    primeBars: document.getElementById("prime-row-bars"),
    changedChips: document.getElementById("changed-chips"),
    trendCards: document.getElementById("trend-cards"),
    curveSvg: document.getElementById("curve-svg"),
    recLine: document.getElementById("recommendation-line"),
    showsTbody: document.getElementById("shows-tbody"),
    tooltip: document.getElementById("tooltip")
  };

  let curShow = null;
  let curIdx = 0;
  let playTimer = null;
  let renderedLayoutHash = "";
  let seatRects = [];
  let markerByIdx = Object.create(null);
  let activeMarkerIdx = -1;
  let curvePlayhead = null;
  let curvePts = [];

  function svgEl(tag, attrs){
    const n = document.createElementNS(SVG_NS, tag);
    if(attrs){ for(const [k,v] of Object.entries(attrs)){ n.setAttribute(k, String(v)); } }
    return n;
  }

  function clearEl(node){ while(node.firstChild){ node.removeChild(node.firstChild); } }

  function fmtDur(ms){
    if(ms === null || ms === undefined) return "—";
    const m = Math.max(0, Math.round(ms / 60000));
    if(m < 60) return m + "m";
    const h = Math.floor(m / 60), r = m % 60;
    return h + "h " + String(r).padStart(2,"0") + "m";
  }

  function decodeOcc(b64, count){
    const bin = atob(b64 || "");
    const out = new Uint8Array(count);
    for(let i = 0; i < count; i++){
      const byteIdx = i >> 2;
      const b = byteIdx < bin.length ? bin.charCodeAt(byteIdx) : 0;
      out[i] = (b >> ((i & 3) * 2)) & 3;
    }
    return out;
  }

  function showTip(ev, title, line1, line2){
    clearEl(els.tooltip);
    const h = document.createElement("div");
    h.className = "tt-head";
    h.textContent = title;
    els.tooltip.appendChild(h);
    if(line1){
      const d1 = document.createElement("div");
      d1.className = "tt-sub";
      d1.textContent = line1;
      els.tooltip.appendChild(d1);
    }
    if(line2){
      const d2 = document.createElement("div");
      d2.className = "tt-sub";
      d2.textContent = line2;
      els.tooltip.appendChild(d2);
    }
    els.tooltip.style.display = "block";
    positionTip(ev);
  }

  function positionTip(ev){
    const pad = 14;
    const x = Math.min(window.innerWidth - 315, ev.clientX + pad);
    const y = Math.max(10, Math.min(window.innerHeight - 100, ev.clientY - 14));
    els.tooltip.style.left = Math.max(8, x) + "px";
    els.tooltip.style.top = y + "px";
  }

  function hideTip(){ els.tooltip.style.display = "none"; }

  function stopPlay(){
    if(playTimer !== null){ clearInterval(playTimer); playTimer = null; }
    els.btnPlay.textContent = "Play";
  }

  function startPlay(){
    if(!curShow || curShow.frames.length <= 1) return;
    stopPlay();
    const speed = parseFloat(els.speed.value || "1") || 1;
    const ms = Math.max(180, Math.round(900 / speed));
    els.btnPlay.textContent = "Pause";
    playTimer = setInterval(()=>{
      if(curIdx >= curShow.frames.length - 1){ stopPlay(); return; }
      setFrame(curIdx + 1);
    }, ms);
  }

  function buildSeatGrid(layoutHash){
    const layout = LAYOUTS[layoutHash];
    clearEl(els.seatSvg);
    seatRects = [];
    renderedLayoutHash = layoutHash;
    if(!layout || !Array.isArray(layout.seats) || layout.seats.length === 0) return;

    const seats = layout.seats;
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for(const s of seats){
      if(s.x < minX) minX = s.x;
      if(s.y < minY) minY = s.y;
      if(s.x + s.w > maxX) maxX = s.x + s.w;
      if(s.y + s.h > maxY) maxY = s.y + s.h;
    }
    const padX = 48, padY = 24;
    const w = Math.max(300, maxX - minX + padX * 2);
    const h = Math.max(180, maxY - minY + padY * 2);
    els.seatSvg.setAttribute("viewBox", "0 0 " + w + " " + h);
    els.seatSvg.setAttribute("width", String(Math.min(920, w)));

    const rowBounds = {};
    for(const s of seats){
      if(!s.r) continue;
      if(!rowBounds[s.r]) rowBounds[s.r] = {y: s.y + s.h/2, n: 1};
      else { rowBounds[s.r].y += s.y + s.h/2; rowBounds[s.r].n += 1; }
    }
    for(const [rl, info] of Object.entries(rowBounds)){
      const ry = info.y / info.n - minY + padY + 4;
      const isPrime = PRIME_ROWS.includes(rl);
      for(const lx of [16, w - 16]){
        const lbl = svgEl("text", {
          x: lx, y: ry, "text-anchor":"middle", "font-size":"11",
          "font-weight": isPrime ? "700" : "500",
          fill: isPrime ? "#86efac" : "#94a3b8"
        });
        lbl.textContent = rl;
        els.seatSvg.appendChild(lbl);
      }
    }

    for(let i = 0; i < seats.length; i++){
      const s = seats[i];
      const rx = s.x - minX + padX;
      const ry = s.y - minY + padY;
      const rect = svgEl("rect", {
        x: rx, y: ry, width: Math.max(8, s.w - 2), height: Math.max(8, s.h - 2),
        rx: 4, ry: 4, fill: STATE_COLOR[3], stroke: PRIME_ROWS.includes(s.r) ? "#3b82f6" : "#0f172a",
        "stroke-width": PRIME_ROWS.includes(s.r) ? "1.1" : "0.6"
      });
      rect.dataset.idx = String(i);
      rect.addEventListener("mouseenter", (ev)=>{
        const fr = curShow && curShow.frames[curIdx];
        const st = rect.dataset.stateLabel || "UNKNOWN";
        const chg = fr && fr.changedIds.includes(s.id) ? "Changed at this frame" : "";
        showTip(ev, s.id + (s.r ? " (Row " + s.r + ")" : ""), st + (s.t ? " • " + s.t : ""), chg);
      });
      rect.addEventListener("mousemove", positionTip);
      rect.addEventListener("mouseleave", hideTip);
      els.seatSvg.appendChild(rect);
      seatRects.push({el: rect, meta: s});
    }
  }

  function renderMarkers(){
    clearEl(els.markers);
    markerByIdx = Object.create(null);
    activeMarkerIdx = -1;
    if(!curShow) return;
    const frames = curShow.frames;
    const denom = Math.max(1, frames.length - 1);
    frames.forEach((fr, i)=>{
      if(!fr.dot) return;
      const pct = frames.length === 1 ? 50 : (i / denom) * 100;
      const dot = document.createElement("button");
      dot.type = "button";
      dot.className = "dot dot-" + fr.dot + (i === curIdx ? " active" : "");
      dot.style.left = pct.toFixed(3) + "%";
      dot.setAttribute("aria-label", fr.dotLabel + " at " + fr.ist);
      dot.addEventListener("click", (ev)=>{
        ev.stopPropagation();
        stopPlay();
        setFrame(i);
      });
      dot.addEventListener("mouseenter", (ev)=>{
        const ids = fr.affectedIds.length ? fr.affectedIds.join(", ") + (fr.affectedTotal > fr.affectedIds.length ? " +" + (fr.affectedTotal - fr.affectedIds.length) + " more" : "") : "—";
        showTip(ev, fr.dotLabel, fr.ist + " | +" + fr.dOpen + " open / -" + fr.dClose + " booked", "Seats: " + ids);
      });
      dot.addEventListener("mousemove", positionTip);
      dot.addEventListener("mouseleave", hideTip);
      els.markers.appendChild(dot);
      markerByIdx[i] = dot;
      if(i === curIdx) activeMarkerIdx = i;
    });
  }

  function renderCurve(){
    clearEl(els.curveSvg);
    curvePlayhead = null;
    curvePts = [];
    if(!curShow || curShow.frames.length === 0) return;
    const frames = curShow.frames;
    const W = 900, H = 150, P = 18;
    const denom = Math.max(1, frames.length - 1);
    const pts = frames.map((fr, i)=>{
      const total = fr.open + fr.booked;
      const fill = total > 0 ? fr.booked / total : 0;
      const x = P + (frames.length === 1 ? (W - P*2)/2 : (i / denom) * (W - P*2));
      const y = (H - P) - fill * (H - P*2);
      return [x, y, fill];
    });
    curvePts = pts;
    for(const pct of [0, 50, 90, 100]){
      const y = (H - P) - (pct / 100) * (H - P*2);
      els.curveSvg.appendChild(svgEl("line", {x1:P, y1:y, x2:W-P, y2:y, stroke:"#1f2937", "stroke-dasharray":pct===50||pct===90?"4 4":"none"}));
      const lbl = svgEl("text", {x:4, y:y+4, "font-size":"9", fill:"#64748b"});
      lbl.textContent = pct + "%";
      els.curveSvg.appendChild(lbl);
    }
    const dPath = pts.map((p, i)=>(i===0?"M":"L")+p[0].toFixed(1)+","+p[1].toFixed(1)).join(" ");
    els.curveSvg.appendChild(svgEl("path", {d:dPath, fill:"none", stroke:"#38bdf8", "stroke-width":"2.2"}));
    frames.forEach((fr, i)=>{
      if(!fr.dot) return;
      els.curveSvg.appendChild(svgEl("circle", {cx:pts[i][0].toFixed(1), cy:pts[i][1].toFixed(1), r:"4", fill:DOT_COLORS[fr.dot]||"#94a3b8"}));
    });
    const phX = pts[curIdx] ? pts[curIdx][0] : P;
    curvePlayhead = svgEl("line", {x1:phX, y1:P-4, x2:phX, y2:H-P+4, stroke:"#f8fafc", "stroke-width":"1.6"});
    els.curveSvg.appendChild(curvePlayhead);
    els.curveSvg.onclick = (ev)=>{
      const rect = els.curveSvg.getBoundingClientRect();
      const rel = Math.max(0, Math.min(1, (ev.clientX - rect.left - P*(rect.width/W)) / Math.max(1, (W - P*2)*(rect.width/W))));
      stopPlay();
      setFrame(Math.round(rel * (frames.length - 1)));
    };
  }

  function updateTimelineCursor(){
    if(activeMarkerIdx !== curIdx){
      if(markerByIdx[activeMarkerIdx]) markerByIdx[activeMarkerIdx].classList.remove("active");
      if(markerByIdx[curIdx]) markerByIdx[curIdx].classList.add("active");
      activeMarkerIdx = curIdx;
    }
    if(curvePlayhead && curvePts[curIdx]){
      const phX = curvePts[curIdx][0];
      curvePlayhead.setAttribute("x1", String(phX));
      curvePlayhead.setAttribute("x2", String(phX));
    }
  }

  const LIVE_SHOWS = SHOWS.filter(s => !s.is_past);
  const PAST_SHOWS = SHOWS.filter(s => !!s.is_past);
  let activeTab = "live";
  function currentShows(){ return activeTab === "past" ? PAST_SHOWS : LIVE_SHOWS; }

  function renderShowListControls(){
    els.tabLive.textContent = "Live (" + LIVE_SHOWS.length + ")";
    els.tabPast.textContent = "Past Archive (" + PAST_SHOWS.length + ")";
    const isPast = activeTab === "past";
    els.tabLive.classList.toggle("active", !isPast);
    els.tabLive.setAttribute("aria-selected", String(!isPast));
    els.tabPast.classList.toggle("active", isPast);
    els.tabPast.setAttribute("aria-selected", String(isPast));
    const list = currentShows();
    clearEl(els.showSelect);
    if(list.length === 0){
      const opt = document.createElement("option");
      opt.value = "";
      opt.disabled = true;
      opt.textContent = isPast ? "No archived shows yet" : "No live shows";
      els.showSelect.appendChild(opt);
      els.showSelect.disabled = true;
    } else {
      els.showSelect.disabled = false;
      for(const s of list){
        const opt = document.createElement("option");
        opt.value = s.show_key;
        const sa = s.analytics || {};
        const tot = (sa.latest_open_count||0) + (sa.latest_booked_count||0);
        opt.textContent = fmtShortDate(s.show_date) + " • " + fmtShortTime(s.show_time) + " · " + s.format_label + " · Open " + (sa.latest_open_count||0) + "/" + tot;
        els.showSelect.appendChild(opt);
      }
    }
  }

  function switchTab(tab){
    stopPlay();
    activeTab = tab === "past" ? "past" : "live";
    renderShowListControls();
    const list = currentShows();
    if(list.length > 0){
      selectShow(list[0].show_key);
    } else {
      renderShowsTable();
    }
  }

  function renderShowsTable(){
    clearEl(els.showsTbody);
    const list = currentShows();
    for(const s of list){
      const sa = s.analytics || {};
      const rs = sa.row_survival_ms || {};
      const tr = document.createElement("tr");
      tr.className = "show-row" + (curShow && s.show_key === curShow.show_key ? " selected" : "");
      const tot = (sa.latest_open_count||0) + (sa.latest_booked_count||0);
      const cols = [
        fmtShortDate(s.show_date), fmtShortTime(s.show_time), s.format_label,
        (sa.latest_open_count||0) + "/" + tot,
        fmtDur(sa.t50_ms), fmtDur(sa.t90_ms),
        fmtDur(rs.H) + " / " + fmtDur(rs.F) + " / " + fmtDur(rs.I),
        String(sa.total_reopens||0),
        (sa.best_time_score ?? 0) + "/100"
      ];
      for(const val of cols){
        const td = document.createElement("td"); td.textContent = val; tr.appendChild(td);
      }
      tr.addEventListener("click", ()=>selectShow(s.show_key));
      els.showsTbody.appendChild(tr);
    }
  }

  function renderAnalytics(){
    if(!curShow) return;
    const an = curShow.analytics || {};
    const surv = an.row_survival_ms || {};
    clearEl(els.trendCards);
    const items = [
      ["t50 Fill Time", fmtDur(an.t50_ms)],
      ["t90 Fill Time", fmtDur(an.t90_ms)],
      ["Row H Survival", fmtDur(surv.H)],
      ["Row F Survival", fmtDur(surv.F)],
      ["Row I Survival", fmtDur(surv.I)],
      ["Reopens (H/C/W)", (an.hold_releases||0) + " / " + (an.cancel_reopens||0) + " / " + (an.block_opens||0)],
      ["Best-Time Score", (an.best_time_score ?? 0) + "/100"]
    ];
    for(const [k,v] of items){
      const c = document.createElement("div");
      c.className = "stat";
      const ke = document.createElement("div"); ke.className = "k"; ke.textContent = k;
      const ve = document.createElement("div"); ve.className = "v"; ve.style.fontSize = "15px"; ve.textContent = String(v);
      c.appendChild(ke); c.appendChild(ve);
      els.trendCards.appendChild(c);
    }
    els.recLine.textContent = "Verdict: " + (an.recommendation || "—");
    renderShowsTable();
  }

  function setFrame(idx){
    if(!curShow || curShow.frames.length === 0) return;
    curIdx = Math.max(0, Math.min(curShow.frames.length - 1, idx));
    const fr = curShow.frames[curIdx];
    const denom = Math.max(1, curShow.frames.length - 1);
    const pct = curShow.frames.length === 1 ? 100 : (curIdx / denom) * 100;
    els.slider.max = String(curShow.frames.length - 1);
    els.slider.value = String(curIdx);
    els.progress.style.width = pct.toFixed(3) + "%";
    els.thumb.style.left = pct.toFixed(3) + "%";
    els.frameIst.textContent = fr.ist;
    els.frameCounter.textContent = "Frame " + (curIdx + 1) + " / " + curShow.frames.length;
    const baseNote = fr.dotLabel ? (fr.dotLabel + " • +" + fr.dOpen + " open / -" + fr.dClose + " booked") : ("+" + fr.dOpen + " open / -" + fr.dClose + " booked");
    els.frameNote.textContent = fr.pausedGapLabel ? (fr.pausedGapLabel + " • " + baseNote) : baseNote;

    if(renderedLayoutHash !== fr.lh){ buildSeatGrid(fr.lh); }
    const states = decodeOcc(fr.occ, seatRects.length);
    const changedSet = new Set(fr.changedIds || []);
    for(let i = 0; i < seatRects.length; i++){
      const {el, meta} = seatRects[i];
      const st = states[i];
      el.setAttribute("fill", STATE_COLOR[st] || STATE_COLOR[3]);
      el.dataset.stateLabel = STATE_LABEL[st] || "UNKNOWN";
      if(changedSet.has(meta.id)){
        el.classList.add("seat-changed");
      } else {
        el.classList.remove("seat-changed");
        el.setAttribute("stroke", PRIME_ROWS.includes(meta.r) && st === 0 ? "#86efac" : (PRIME_ROWS.includes(meta.r) ? "#3b82f6" : "#0f172a"));
      }
    }

    els.stOpen.textContent = String(fr.open);
    els.stBooked.textContent = String(fr.booked);
    els.stBlocked.textContent = String(fr.blocked);
    els.stDelta.textContent = "+" + fr.dOpen + " / -" + fr.dClose;

    clearEl(els.primeBars);
    const prime = fr.prime || {};
    for(const rl of PRIME_ROWS){
      if(!prime[rl]) continue;
      const info = prime[rl];
      const rowDiv = document.createElement("div"); rowDiv.className = "row-bar";
      const pill = document.createElement("span"); pill.className = "row-pill"; pill.textContent = rl;
      const bg = document.createElement("div"); bg.className = "bar-bg";
      const fill = document.createElement("div"); fill.className = "bar-fill";
      const ratio = info.total > 0 ? Math.round((info.open / info.total) * 100) : 0;
      fill.style.width = ratio + "%";
      bg.appendChild(fill);
      const txt = document.createElement("span"); txt.style.minWidth = "72px"; txt.style.textAlign = "right";
      txt.textContent = info.open + "/" + info.total + " (r" + info.maxRun + ")";
      rowDiv.appendChild(pill); rowDiv.appendChild(bg); rowDiv.appendChild(txt);
      els.primeBars.appendChild(rowDiv);
    }

    clearEl(els.changedChips);
    if((fr.changedIds || []).length === 0){
      const none = document.createElement("span"); none.style.color = "var(--muted)"; none.style.fontSize = "12px";
      none.textContent = "No seat changes at this snapshot.";
      els.changedChips.appendChild(none);
    } else {
      const idState = {};
      for(let i = 0; i < seatRects.length; i++){ idState[seatRects[i].meta.id] = states[i]; }
      for(const id of fr.changedIds.slice(0, 60)){
        const ch = document.createElement("span");
        const st = idState[id];
        ch.className = "chip " + (st === 0 ? "open" : (st === 1 ? "booked" : ""));
        ch.textContent = id;
        els.changedChips.appendChild(ch);
      }
      if(fr.changedIds.length > 60){
        const more = document.createElement("span"); more.className = "chip";
        more.textContent = "+" + (fr.changedIds.length - 60) + " more";
        els.changedChips.appendChild(more);
      }
    }

    updateTimelineCursor();
  }

  function jumpEvent(dir){
    if(!curShow) return;
    const frames = curShow.frames;
    let i = curIdx + dir;
    while(i >= 0 && i < frames.length){
      if(frames[i].dot){ stopPlay(); setFrame(i); return; }
      i += dir;
    }
    const target = dir > 0 ? frames.length - 1 : 0;
    stopPlay();
    setFrame(target);
  }

  function selectShow(showKey){
    stopPlay();
    const list = currentShows();
    const found = list.find(s => s.show_key === showKey) || SHOWS.find(s => s.show_key === showKey) || list[0] || SHOWS[0];
    if(!found) return;
    curShow = found;
    if(els.showSelect.value !== found.show_key) els.showSelect.value = found.show_key;
    renderedLayoutHash = "";
    curIdx = Math.max(0, found.frames.length - 1);
    renderAnalytics();
    renderMarkers();
    renderCurve();
    setFrame(curIdx);
  }

  const MONTHS_SHORT = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
  function fmtShortDate(raw){
    const s = String(raw||"").trim();
    const m = /^(\\d{4})-(\\d{2})-(\\d{2})$/.exec(s);
    if(!m) return s;
    const mi = parseInt(m[2], 10) - 1;
    const day = parseInt(m[3], 10);
    if(mi < 0 || mi > 11 || !day) return s;
    return day + " " + MONTHS_SHORT[mi];
  }
  function fmtShortTime(raw){
    const s = String(raw||"").trim();
    const m12 = /^(\\d{1,2}):(\\d{2})\\s*([AaPp][Mm])$/.exec(s);
    if(m12){
      const h = parseInt(m12[1], 10), mn = m12[2];
      if(h >= 1 && h <= 12) return h + ":" + mn + " " + m12[3].toUpperCase();
    }
    const m24 = /^(\\d{1,2}):(\\d{2})$/.exec(s);
    if(m24){
      const h24 = parseInt(m24[1], 10), mn = m24[2];
      if(h24 >= 0 && h24 <= 23){
        const h12 = (h24 % 12) || 12;
        return h12 + ":" + mn + " " + (h24 < 12 ? "AM" : "PM");
      }
    }
    return s;
  }
  function init(){
    els.subtitle.textContent = "Offline read-only replay & weekly trends • Generated " + (DATA.generated_at_ist || "");
    if(SHOWS.length === 0){
      els.empty.style.display = "block";
      els.body.style.display = "none";
      return;
    }
    els.empty.style.display = "none";
    els.body.style.display = "flex";
    const initialShow = SHOWS.find(s => s.show_key === DATA.selected_show_key);
    if(LIVE_SHOWS.length === 0 && PAST_SHOWS.length > 0){
      activeTab = "past";
    } else if(initialShow && initialShow.is_past){
      activeTab = "past";
    } else {
      activeTab = "live";
    }
    renderShowListControls();
    els.tabLive.addEventListener("click", ()=>switchTab("live"));
    els.tabPast.addEventListener("click", ()=>switchTab("past"));
    els.showSelect.addEventListener("change", ()=>selectShow(els.showSelect.value));
    els.slider.addEventListener("input", ()=>{ stopPlay(); setFrame(parseInt(els.slider.value, 10) || 0); });
    els.btnPlay.addEventListener("click", ()=>{ if(playTimer !== null) stopPlay(); else startPlay(); });
    els.btnPrev.addEventListener("click", ()=>jumpEvent(-1));
    els.btnNext.addEventListener("click", ()=>jumpEvent(1));
    els.speed.addEventListener("change", ()=>{ if(playTimer !== null) startPlay(); });
    document.addEventListener("keydown", (ev)=>{
      if(ev.target && ["INPUT","SELECT","TEXTAREA"].includes(ev.target.tagName)) return;
      if(ev.code === "Space"){ ev.preventDefault(); if(playTimer !== null) stopPlay(); else startPlay(); }
      else if(ev.key === "ArrowLeft"){ stopPlay(); setFrame(curIdx - 1); }
      else if(ev.key === "ArrowRight"){ stopPlay(); setFrame(curIdx + 1); }
    });
    const activeList = currentShows();
    const initialKey = (initialShow && ((activeTab === "past") === !!initialShow.is_past))
      ? initialShow.show_key
      : (activeList[0] ? activeList[0].show_key : SHOWS[0].show_key);
    selectShow(initialKey);
  }
  init();
})();
</script>
</body>
</html>
"""


def generate_timeline_html(
    db_path: str | Path,
    out_path: str | Path,
    show_key: str | None = None,
    *,
    store: SeatTimelineStore | None = None,
) -> Path:
    """Generate a self-contained offline interactive HTML report from ``db_path``."""
    if store is not None:
        payload = store.export_report_payload(selected_show_key=show_key)
    else:
        with SeatTimelineStore(db_path) as tmp_store:
            payload = tmp_store.export_report_payload(selected_show_key=show_key)

    title_text = html.escape("Palazzo Seat Open/Close Timeline", quote=True)
    safe_json = _safe_json_for_script(payload)
    doc = _HTML_TEMPLATE.replace("__PAGE_TITLE__", title_text).replace("__DATA_JSON__", safe_json)

    output = Path(out_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output.with_name(f"{output.name}.tmp.{os.getpid()}")
    try:
        tmp_path.write_text(doc, encoding="utf-8")
        os.replace(tmp_path, output)
    except BaseException:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return output


_DATE_PILL_SELECTOR = (
    'a[class*="cinemaDates" i], a[href*="fromdate="], a[href*="date="], '
    '[class*="movieDateText" i], [data-date]'
)
_SEAT_LAYOUT_SELECTOR = (
    'span.available[role="button"], span[id="available-seat"], '
    '[aria-label*="seat" i], [class*="seatDiv" i] > span'
)
_SESSION_LIST_SELECTOR = (
    'li[class*="movieSessions" i], [data-time-selection], [class*="cinemaSession" i]'
)


def _extract_resolved_seat_url(page_url: str | None) -> str:
    candidate = _clean_space(page_url)
    if candidate and is_district_https_url(candidate) and "/seat-layout/" in candidate.lower():
        return candidate
    return ""


def _match_palazzo_session(
    raw_sessions: Sequence[Mapping[str, Any]],
    show: Mapping[str, Any],
    target: TargetConfig,
) -> Mapping[str, Any] | None:
    """Locate the matching Palazzo session by (theatre, time, format), falling back to (theatre, time)."""
    target_time = _format_time_24(str(show.get("show_time") or ""))
    target_fmt = (_dedupe_format_label(str(show.get("format_label") or "")) or "IMAX 2D").upper()
    exact_match: Mapping[str, Any] | None = None
    time_match: Mapping[str, Any] | None = None
    for sess in raw_sessions:
        theatre_name = _clean_space(sess.get("theatre_name"))
        if not is_palazzo_theatre(theatre_name, target):
            continue
        sess_time = _format_time_24(str(sess.get("time_text") or ""))
        if sess_time != target_time:
            continue
        sess_fmt = (_dedupe_format_label(str(sess.get("format_text") or "")) or "IMAX 2D").upper()
        if sess_fmt == target_fmt:
            if exact_match is None:
                exact_match = sess
        elif time_match is None:
            time_match = sess
    return exact_match or time_match


async def _collect_palazzo_show_links(
    page: Page,
    cfg: BotConfig,
    movie_url: str,
) -> tuple[str, list[dict[str, str]]]:
    """Read-only discovery of all Palazzo showtime slots (href and button-only) across visible dates."""
    if not is_district_https_url(movie_url):
        raise ValueError(f"Refusing non-District or insecure movie URL: {movie_url!r}")

    resp = await page.goto(movie_url, wait_until="domcontentloaded")
    await page.wait_for_timeout(1200)
    await _check_page_block_or_transient(page, resp.status if resp else None)

    try:
        await page.wait_for_selector(_DATE_PILL_SELECTOR, timeout=8000)
    except PlaywrightTimeoutError:
        await _check_page_block_or_transient(page)
        return "", []

    movie_title = _clean_space(
        await page.evaluate("() => (document.querySelector('h1')?.innerText || document.title || '').trim()")
    )
    date_pills: list[dict[str, Any]] = await page.evaluate(_EXTRACT_DATES_JS)
    ref_date = datetime.now(IST).date()
    base = cfg.browser.base_url.rstrip("/")
    discovered: list[dict[str, str]] = []
    seen_keys: set[str] = set()

    for pill in date_pills:
        await _activate_date_pill(page, cfg, pill)
        raw_sessions: list[dict[str, Any]] = await page.evaluate(_EXTRACT_SESSIONS_JS)
        date_label = _clean_space(pill.get("text"))
        date_href = _clean_space(pill.get("href"))
        iso_date = extract_iso_date_from_text_or_href(
            date_label,
            date_href,
            reference_date=ref_date,
        ) or (date_label or ref_date.isoformat())

        for sess in raw_sessions:
            theatre_name = _clean_space(sess.get("theatre_name"))
            # Strict Palazzo-only filter.
            if not is_palazzo_theatre(theatre_name, cfg.target):
                continue
            time_text = _clean_space(sess.get("time_text"))
            fmt_label = _dedupe_format_label(str(sess.get("format_text") or "")) or "IMAX 2D"
            href = _clean_space(sess.get("href"))
            seat_url = ""
            if href:
                anchor_base = page.url if (page.url or "").startswith(("http://", "https://")) else f"{base}/"
                candidate_url = urljoin(anchor_base, href)
                if not is_district_https_url(candidate_url):
                    logger.warning(
                        "[SEAT] Skipping Palazzo showtime %r (%s %s) with untrusted/insecure href %r.",
                        theatre_name,
                        iso_date,
                        time_text,
                        href,
                    )
                    continue
                seat_url = candidate_url
            else:
                logger.debug(
                    "[SEAT] Keeping button-only Palazzo showtime %r (%s %s) for read-only click fallback.",
                    theatre_name,
                    iso_date,
                    time_text,
                )
            show_key = build_show_key(movie_title or cfg.target.movie_names[0], theatre_name, iso_date, time_text, fmt_label)
            if show_key in seen_keys:
                continue
            seen_keys.add(show_key)
            raw_dom_index = sess.get("dom_index")
            dom_index = "" if raw_dom_index is None else _clean_space(raw_dom_index)
            discovered.append(
                {
                    "show_key": show_key,
                    "theatre_name": theatre_name,
                    "movie_name": movie_title or cfg.target.movie_names[0],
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
    return movie_title, discovered


async def _read_seat_map_readonly(page: Page, seat_url: str) -> tuple[list[dict[str, Any]], str]:
    """Navigate to a seat-layout URL and read seat state in one pass WITHOUT clicking any seat/Proceed."""
    if not is_district_https_url(seat_url):
        raise ValueError(f"Refusing non-District or insecure seat URL: {seat_url!r}")

    resp = await page.goto(seat_url, wait_until="domcontentloaded")
    await page.wait_for_timeout(900)
    await _check_page_block_or_transient(page, resp.status if resp else None)

    await _handle_optional_seat_count_prompt(page, 1)
    try:
        await page.wait_for_selector(_SEAT_LAYOUT_SELECTOR, timeout=12000)
    except PlaywrightTimeoutError:
        await _check_page_block_or_transient(page)
        raise RuntimeError(f"Timed out waiting for seat layout DOM at {seat_url}")

    snapshot: dict[str, Any] = await page.evaluate(SINGLE_PASS_SEAT_EXTRACT_JS)
    raw_seats = list((snapshot or {}).get("seats") or [])
    screen = (snapshot or {}).get("screen") or {}
    screen_pos = str(screen.get("position") or "top")
    return raw_seats, screen_pos


async def _read_seat_map_by_click_readonly(
    page: Page,
    cfg: BotConfig,
    movie_url: str,
    show: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], str, str]:
    """Read-only click-to-seat-map fallback for button-only or stale-URL Palazzo showtimes.

    Hard invariant: ONLY clicks the show's date pill, matched Palazzo showtime button
    (``[data-bot-show-idx]``), and optional seat-count modal (with ``1``).
    NEVER clicks any seat, Proceed, checkout, or payment button.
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
        return [], "top", ""

    date_label = _clean_space(show.get("date_label"))
    date_href = _clean_space(show.get("date_href"))
    show_date = _clean_space(show.get("show_date"))
    target_pill: dict[str, Any] = {"text": date_label, "href": date_href}
    if show_date or date_href or date_label:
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
            target_pill = dict(matched_pill)

    if target_pill.get("text") or target_pill.get("href"):
        await _activate_date_pill(page, cfg, target_pill)

    raw_sessions: list[dict[str, Any]] = await page.evaluate(_EXTRACT_SESSIONS_JS)
    if not raw_sessions:
        try:
            await page.wait_for_selector(_SESSION_LIST_SELECTOR, timeout=3500)
            raw_sessions = await page.evaluate(_EXTRACT_SESSIONS_JS)
        except PlaywrightTimeoutError:
            await _check_page_block_or_transient(page)

    matched = _match_palazzo_session(raw_sessions, show, cfg.target)
    if matched is None:
        logger.warning(
            "[SEAT] Could not relocate Palazzo showtime %s (%s %s) for click fallback.",
            show.get("show_key"),
            show_date,
            show.get("show_time"),
        )
        return [], "top", ""

    raw_idx = matched.get("dom_index")
    dom_idx_str = "" if raw_idx is None else str(raw_idx).strip()
    if isinstance(raw_idx, bool) or not re.fullmatch(r"\d+", dom_idx_str):
        logger.warning(
            "[SEAT] Matched Palazzo showtime %s lacks valid dom_index (%r).",
            show.get("show_key"),
            raw_idx,
        )
        return [], "top", ""

    await page.locator(f'[data-bot-show-idx="{dom_idx_str}"]').first.click()
    await page.wait_for_timeout(900)
    await _check_page_block_or_transient(page)

    if hasattr(page, "wait_for_function"):
        try:
            await page.wait_for_function(
                """() => Boolean(
                    document.querySelector('span.available[role="button"], span[id="available-seat"], [aria-label*="seat" i], [class*="seatDiv" i] > span') ||
                    /how many seats|number of seats|select\\s+(?:no\\.?\\s*of\\s*)?seats/i.test(document.body?.innerText || '')
                )""",
                timeout=12000,
            )
        except PlaywrightTimeoutError:
            await _check_page_block_or_transient(page)
            raise RuntimeError(
                f"Timed out waiting for seat layout or seat-count modal after clicking {show.get('show_key')}"
            )

    await _handle_optional_seat_count_prompt(page, 1)
    try:
        await page.wait_for_selector(_SEAT_LAYOUT_SELECTOR, timeout=12000)
    except PlaywrightTimeoutError:
        await _check_page_block_or_transient(page)
        raise RuntimeError(
            f"Timed out waiting for seat layout DOM after clicking {show.get('show_key')}"
        )

    snapshot: dict[str, Any] = await page.evaluate(SINGLE_PASS_SEAT_EXTRACT_JS)
    raw_seats = list((snapshot or {}).get("seats") or [])
    screen = (snapshot or {}).get("screen") or {}
    screen_pos = str(screen.get("position") or "top")
    if not raw_seats:
        await _check_page_block_or_transient(page)
    resolved_url = _extract_resolved_seat_url(getattr(page, "url", ""))
    return raw_seats, screen_pos, resolved_url


def filter_and_prioritize_palazzo_shows(
    shows: Sequence[Mapping[str, Any]],
    store: SeatTimelineStore,
    *,
    now_ms: int,
    target: TargetConfig | None = None,
    alert_show_date: str | None = None,
    alert_show_time: str | None = None,
) -> list[dict[str, Any]]:
    """Filter strictly to live Palazzo shows and order due shows target-first, then stalest-first."""
    has_target_filter = bool(alert_show_date or alert_show_time)
    due: list[tuple[int, int, dict[str, Any]]] = []
    for show in shows:
        theatre_name = str(show.get("theatre_name") or "")
        if not is_palazzo_theatre(theatre_name, target):
            continue
        sk = str(show.get("show_key") or "")
        show_date = str(show.get("show_date") or "")
        show_time = str(show.get("show_time") or "")
        meta = store.get_show_meta(sk)
        raw_status = str(show.get("status") or "").strip().upper()
        meta_status = str(meta["status"]).strip().upper() if (meta and meta.get("status")) else ""
        if raw_status in {"PAST", "EXPIRED"} or meta_status in {"PAST", "EXPIRED"}:
            continue
        if is_show_past(show_date, show_time, now_ms):
            continue
        is_target = has_target_filter and matches_alert_target(
            show_date,
            show_time,
            alert_show_date=alert_show_date,
            alert_show_time=alert_show_time,
        )
        priority_tier = 0 if is_target else 1
        last_kf_ms = store.get_latest_keyframe_time(sk)
        if last_kf_ms is None:
            due.append((priority_tier, 0, dict(show)))
            continue
        last_seen_raw = meta.get("last_seen_ms") if meta else None
        last_seen_ms = int(last_seen_raw) if last_seen_raw is not None else 0
        last_ms = max(last_kf_ms, last_seen_ms)
        if str(show.get("is_available") or "").strip() == "0":
            raw_status = "SOLD_OUT"
        elif not raw_status:
            raw_status = meta_status or "OPEN"
        start_ms = _parse_show_start_ms(show_date, show_time)
        min_s, _max_s = compute_show_recheck_interval_seconds(
            start_ms, now_ms, status=raw_status, is_target=is_target
        )
        if (now_ms - last_ms) >= int(min_s * 1000):
            due.append((priority_tier, last_ms, dict(show)))
    due.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in due]


async def run_palazzo_seat_sweep(
    cfg: BotConfig,
    *,
    db_path: str | Path = DEFAULT_SEAT_DB,
    report_path: str | Path | None = None,
    once: bool = True,
    seat_alerts: bool = False,
    phone_relay: bool = False,
    alert_show_date: str | None = None,
    alert_show_time: str | None = None,
    relay_interval_seconds: float = RELAY_DEFAULT_INTERVAL_SECONDS,
    max_fetches_per_hour: int = MAX_SEAT_FETCHES_PER_HOUR,
    max_shows_per_wake: int = 6,
    min_wake_seconds: float = 600.0,
    max_wake_seconds: float = 900.0,
    profile_dir_override: str | None = None,
) -> SeatSweepResult:
    """Run cold-path read-only Palazzo seat sweeping into SQLite WAL."""
    if profile_dir_override:
        cfg.browser.profile_dir = profile_dir_override

    resolved_db = cfg.resolve_path(db_path)
    resolved_report = str(cfg.resolve_path(report_path)) if report_path else None
    fetch_times: deque[int] = deque()
    cap = max(1, int(max_fetches_per_hour))
    per_wake = max(1, int(max_shows_per_wake))
    total_scanned = 0
    total_fetches = 0
    total_alerts = 0
    total_relays = 0
    discovered_count = 0
    consecutive_failures = 0
    relaunch_failures = 0
    consecutive_browser_crashes = 0
    crash_alert_sent_in_episode = False
    CRASH_ALERT_COOLDOWN_KEY = "__seat_sweep_browser_crash__"
    CRASH_ALERT_COOLDOWN_MS = 30 * 60_000
    show_failures: dict[str, int] = {}
    show_backoff_until_ms: dict[str, int] = {}
    last_discovered_shows: list[dict[str, Any]] | None = None
    has_target_filter = bool(alert_show_date or alert_show_time)
    NON_TARGET_CAP_PER_HOUR = 6

    with SeatTimelineStore(resolved_db) as store:
        resume_now_ms = _now_ms()
        archived_startup = store.mark_past_shows(resume_now_ms)
        if archived_startup > 0:
            logger.info("[ARCHIVE] Marked %d ended show(s) as PAST at startup.", archived_startup)
        resume_state = store.get_resume_state(
            resume_now_ms,
            alert_show_date=alert_show_date,
            alert_show_time=alert_show_time,
        )
        resume_used = store.count_recent_fetches(resume_now_ms)
        last_ago = _fmt_duration(resume_state["paused_ms"]) if resume_state["paused_ms"] is not None else "never"
        logger.info(
            "[RESUME] Loaded DB: %d show(s) | last activity %s ago | budget %d/%d",
            resume_state["show_count"],
            last_ago,
            resume_used,
            cap,
        )
        if resume_state["paused_ms"] is not None and resume_state["paused_ms"] >= PAUSE_GAP_THRESHOLD_MS:
            store.record_sweep_run(
                started_at_ms=resume_now_ms,
                finished_at_ms=resume_now_ms,
                shows_scanned=0,
                fetch_count=0,
                status="RESUME",
                note=f"Resumed after {_fmt_duration(resume_state['paused_ms'])} pause",
            )
        async with async_playwright() as p:
            context = await _launch_firefox_context(p, cfg)
            try:
                page = await _get_primary_page(context, cfg)
                movie_url = await _discover_movie_url(page, cfg)
                if not movie_url or not is_district_https_url(movie_url):
                    return SeatSweepResult(
                        success=False,
                        reason="Could not resolve valid https:// District.in movie URL.",
                        db_path=str(resolved_db),
                        report_path=resolved_report,
                        status="ERROR",
                    )

                vault_mtime_ns = get_vault_mtime_ns()
                attempt = 0
                while True:
                    attempt += 1
                    started_ms = _now_ms()
                    archived_wake = store.mark_past_shows(started_ms)
                    if archived_wake > 0:
                        logger.info("[ARCHIVE] Marked %d ended show(s) as PAST.", archived_wake)
                    try:
                        vault_creds, new_vault_mtime_ns = load_vault_if_changed(vault_mtime_ns)
                        if new_vault_mtime_ns != vault_mtime_ns:
                            vault_mtime_ns = new_vault_mtime_ns
                        if vault_creds is not None:
                            apply_vault_to_notifications(
                                cfg.notifications,
                                vault_creds,
                                clear_missing_token=True,
                            )
                            fp = key_fingerprint(cfg.notifications.effective_auth_key)
                            logger.info(
                                "[VAULT] Hot-reloaded encrypted credentials (topic=%s, key=%s).",
                                cfg.notifications.ntfy_topic,
                                fp["masked"],
                            )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("[VAULT] Hot-reload skipped (%s); keeping active config.", type(exc).__name__)
                    # Prune in-memory rolling 1h fetch timestamps.
                    while fetch_times and started_ms - fetch_times[0] >= 3600_000:
                        fetch_times.popleft()
                    db_recent = store.count_recent_fetches(started_ms)
                    used_fetches = max(len(fetch_times), db_recent)
                    remaining = max(0, cap - used_fetches)

                    if remaining <= 0:
                        store.record_sweep_run(
                            started_at_ms=started_ms,
                            finished_at_ms=_now_ms(),
                            shows_scanned=0,
                            fetch_count=0,
                            status="BUDGET_CAP",
                            note=f"Reached max_seat_fetches_per_hour={cap}",
                        )
                        if once:
                            if resolved_report and not Path(resolved_report).exists():
                                generate_timeline_html(resolved_db, resolved_report, store=store)
                            return SeatSweepResult(
                                success=True,
                                reason=f"Hourly seat fetch budget reached ({used_fetches}/{cap}); paused safely.",
                                shows_discovered=discovered_count,
                                shows_scanned=total_scanned,
                                fetch_count=total_fetches,
                                alerts_sent=total_alerts,
                                relays_sent=total_relays,
                                db_path=str(resolved_db),
                                report_path=resolved_report,
                                status="BUDGET_CAP",
                            )
                        await asyncio.sleep(compute_triangular_jitter_seconds(min_wake_seconds, max_wake_seconds, poll_count=attempt))
                        continue

                    wake_scanned = 0
                    wake_changed = 0
                    wake_fetches = 0
                    try:
                        _, discovered_shows = await _collect_palazzo_show_links(page, cfg, movie_url)
                        discovered_count = len(discovered_shows)
                        last_discovered_shows = [dict(s) for s in discovered_shows]
                        target_active_24h = False
                        if has_target_filter:
                            for s in discovered_shows:
                                if matches_alert_target(
                                    str(s.get("show_date") or ""),
                                    str(s.get("show_time") or ""),
                                    alert_show_date=alert_show_date,
                                    alert_show_time=alert_show_time,
                                ):
                                    st_ms = _parse_show_start_ms(
                                        str(s.get("show_date") or ""),
                                        str(s.get("show_time") or ""),
                                    )
                                    if st_ms is not None and 0 <= (st_ms - started_ms) <= 24 * 3600_000:
                                        target_active_24h = True
                                        break
                        non_target_used = store.count_recent_non_target_fetches(started_ms)
                        due_shows = filter_and_prioritize_palazzo_shows(
                            discovered_shows,
                            store,
                            now_ms=_now_ms(),
                            target=cfg.target,
                            alert_show_date=alert_show_date,
                            alert_show_time=alert_show_time,
                        )
                        wake_targets = due_shows[: min(per_wake, remaining)]

                        for idx, show in enumerate(wake_targets):
                            sk = show["show_key"]
                            is_target_show = has_target_filter and matches_alert_target(
                                str(show.get("show_date") or ""),
                                str(show.get("show_time") or ""),
                                alert_show_date=alert_show_date,
                                alert_show_time=alert_show_time,
                            )
                            if not is_target_show and target_active_24h and non_target_used >= NON_TARGET_CAP_PER_HOUR:
                                logger.info(
                                    "[BUDGET] Skipping non-target show %s (%d/%d non-target checks used in rolling 1h).",
                                    sk,
                                    non_target_used,
                                    NON_TARGET_CAP_PER_HOUR,
                                )
                                continue
                            bo_until = show_backoff_until_ms.get(sk)
                            if bo_until is not None and _now_ms() < bo_until:
                                continue
                            if idx > 0:
                                await asyncio.sleep(compute_triangular_jitter_seconds(10.0, 18.0, poll_count=attempt + idx))
                            raw_candidate = _clean_space(show.get("seat_url"))
                            if not raw_candidate or not is_district_https_url(raw_candidate):
                                meta = store.get_show_meta(sk)
                                cached_url = _clean_space(meta.get("seat_url")) if meta else ""
                                raw_candidate = cached_url if cached_url and is_district_https_url(cached_url) else ""
                            candidate_url = raw_candidate

                            raw_seats: list[dict[str, Any]] = []
                            screen_pos = "top"
                            resolved_seat_url = ""
                            now_ms = _now_ms()
                            tried_direct = False

                            if candidate_url:
                                tried_direct = True
                                try:
                                    raw_seats, screen_pos = await _read_seat_map_readonly(page, candidate_url)
                                    now_ms = _now_ms()
                                    fetch_times.append(now_ms)
                                    store.record_fetch(sk, is_target=is_target_show, fetched_at_ms=now_ms)
                                    if not is_target_show:
                                        non_target_used += 1
                                    wake_fetches += 1
                                    total_fetches += 1
                                    if raw_seats:
                                        resolved_seat_url = _extract_resolved_seat_url(getattr(page, "url", "")) or candidate_url
                                except (_CaptchaBlockError, asyncio.CancelledError, KeyboardInterrupt):
                                    raise
                                except Exception as exc:  # noqa: BLE001
                                    if is_browser_closed_error(exc, page=page, context=context):
                                        raise
                                    now_ms = _now_ms()
                                    fetch_times.append(now_ms)
                                    store.record_fetch(sk, is_target=is_target_show, fetched_at_ms=now_ms)
                                    if not is_target_show:
                                        non_target_used += 1
                                    wake_fetches += 1
                                    total_fetches += 1
                                    logger.warning(
                                        "[SEAT] Direct seat URL read failed for %s (%s); trying click fallback.",
                                        sk,
                                        exc,
                                    )
                                    raw_seats = []

                            if not raw_seats:
                                if not is_target_show and target_active_24h and non_target_used >= NON_TARGET_CAP_PER_HOUR:
                                    logger.info(
                                        "[BUDGET] Skipping click fallback for non-target show %s (%d/%d used).",
                                        sk,
                                        non_target_used,
                                        NON_TARGET_CAP_PER_HOUR,
                                    )
                                    continue
                                if tried_direct and wake_fetches >= remaining:
                                    logger.warning(
                                        "[SEAT] Hourly fetch budget reached before click fallback for %s; skipping.",
                                        sk,
                                    )
                                    continue
                                try:
                                    raw_seats, screen_pos, click_resolved_url = await _read_seat_map_by_click_readonly(
                                        page, cfg, movie_url, show
                                    )
                                    now_ms = _now_ms()
                                    fetch_times.append(now_ms)
                                    store.record_fetch(sk, is_target=is_target_show, fetched_at_ms=now_ms)
                                    if not is_target_show:
                                        non_target_used += 1
                                    wake_fetches += 1
                                    total_fetches += 1
                                    if click_resolved_url:
                                        resolved_seat_url = click_resolved_url
                                except (_CaptchaBlockError, asyncio.CancelledError, KeyboardInterrupt):
                                    raise
                                except Exception as exc:  # noqa: BLE001
                                    if is_browser_closed_error(exc, page=page, context=context):
                                        raise
                                    now_ms = _now_ms()
                                    fetch_times.append(now_ms)
                                    store.record_fetch(sk, is_target=is_target_show, fetched_at_ms=now_ms)
                                    if not is_target_show:
                                        non_target_used += 1
                                    wake_fetches += 1
                                    total_fetches += 1
                                    fails = show_failures.get(sk, 0) + 1
                                    show_failures[sk] = fails
                                    show_backoff_until_ms[sk] = now_ms + int(
                                        min(3600.0, 120.0 * (2 ** min(fails - 1, 5))) * 1000
                                    )
                                    logger.warning(
                                        "[SEAT] Read-only click fallback failed for %s (%s); backing off.",
                                        sk,
                                        exc,
                                    )
                                    continue

                            if not raw_seats:
                                fails = show_failures.get(sk, 0) + 1
                                show_failures[sk] = fails
                                show_backoff_until_ms[sk] = now_ms + int(
                                    min(3600.0, 120.0 * (2 ** min(fails - 1, 5))) * 1000
                                )
                                logger.warning("[SEAT] Empty seat DOM for %s; backing off.", sk)
                                continue
                            show_failures.pop(sk, None)
                            show_backoff_until_ms.pop(sk, None)
                            ingest = store.record_snapshot(
                                show_key=show["show_key"],
                                theatre_name=show["theatre_name"],
                                movie_name=show["movie_name"],
                                format_label=show["format_label"],
                                show_date=show["show_date"],
                                show_time=show["show_time"],
                                raw_seats=raw_seats,
                                captured_at_ms=now_ms,
                                seat_url=resolved_seat_url or None,
                                excluded_tiers=cfg.seat_selection.excluded_tiers,
                                screen_position=screen_pos,
                            )
                            wake_scanned += 1
                            total_scanned += 1
                            if not ingest.deduplicated:
                                wake_changed += 1
                            logger.info(
                                "[SEAT] %s | open=%d booked=%d blocked=%d deltas=%d waves=%s",
                                show["show_key"],
                                ingest.open_count,
                                ingest.booked_count,
                                ingest.blocked_count,
                                len(ingest.transitions),
                                ingest.wave_tags or "none",
                            )
                            if seat_alerts and (
                                ingest.prime_alert_seats or store.get_pending_prime_alert(show["show_key"])
                            ) and matches_alert_target(
                                show["show_date"],
                                show["show_time"],
                                alert_show_date=alert_show_date,
                                alert_show_time=alert_show_time,
                            ):
                                sent = await send_prime_reopen_alert_if_eligible(
                                    store,
                                    cfg.notifications,
                                    ingest,
                                    movie_name=show["movie_name"],
                                    theatre_name=show["theatre_name"],
                                    show_date=show["show_date"],
                                    show_time=show["show_time"],
                                    format_label=show["format_label"],
                                    seat_url=resolved_seat_url,
                                )
                                if sent:
                                    total_alerts += 1
                            if phone_relay and (
                                not ingest.deduplicated
                                or store.get_last_relay_time(show["show_key"]) is None
                            ):
                                relayed = await send_timeline_relay_if_eligible(
                                    store,
                                    cfg.notifications,
                                    ingest,
                                    interval_seconds=relay_interval_seconds,
                                    alert_show_date=alert_show_date,
                                    alert_show_time=alert_show_time,
                                )
                                if relayed:
                                    total_relays += 1

                        store.record_sweep_run(
                            started_at_ms=started_ms,
                            finished_at_ms=_now_ms(),
                            shows_scanned=wake_scanned,
                            fetch_count=wake_fetches,
                            status="OK",
                            note=f"discovered={discovered_count}, due={len(due_shows)}",
                        )
                        consecutive_failures = 0
                        relaunch_failures = 0
                        consecutive_browser_crashes = 0
                        crash_alert_sent_in_episode = False

                        if resolved_report and (wake_changed > 0 or not Path(resolved_report).exists()):
                            generate_timeline_html(resolved_db, resolved_report, store=store)

                        if once:
                            return SeatSweepResult(
                                success=True,
                                reason=f"Palazzo seat sweep completed (scanned {wake_scanned}/{discovered_count} show(s)).",
                                shows_discovered=discovered_count,
                                shows_scanned=total_scanned,
                                fetch_count=total_fetches,
                                alerts_sent=total_alerts,
                                relays_sent=total_relays,
                                db_path=str(resolved_db),
                                report_path=resolved_report,
                                status="OK",
                            )
                    except (asyncio.CancelledError, KeyboardInterrupt):
                        if resolved_report and wake_changed > 0:
                            generate_timeline_html(resolved_db, resolved_report, store=store)
                        raise
                    except _CaptchaBlockError as exc:
                        if resolved_report and wake_changed > 0:
                            generate_timeline_html(resolved_db, resolved_report, store=store)
                        consecutive_failures += 1
                        logger.warning("[SEAT] CAPTCHA / 403 / 429 block detected (never bypassed): %s", exc.reason)
                        store.record_sweep_run(
                            started_at_ms=started_ms,
                            finished_at_ms=_now_ms(),
                            shows_scanned=wake_scanned,
                            fetch_count=wake_fetches,
                            status="CAPTCHA_PAUSE",
                            note=exc.reason,
                        )
                        await _save_screenshot(page, cfg, "seat_timeline_captcha")
                        if cfg.notifications.notify_on_captcha:
                            await send_all_notifications(
                                cfg.notifications,
                                build_captcha_payload(
                                    cfg.notifications,
                                    reason=exc.reason,
                                    page_url=exc.page_url or page.url,
                                    mode="seat-timeline",
                                ),
                                ntfy_sender=send_ntfy,
                            )
                        if once:
                            return SeatSweepResult(
                                success=False,
                                reason=f"Blocked by CAPTCHA/anti-bot check (never bypassed): {exc.reason}",
                                shows_discovered=discovered_count,
                                shows_scanned=total_scanned,
                                fetch_count=total_fetches,
                                alerts_sent=total_alerts,
                                relays_sent=total_relays,
                                db_path=str(resolved_db),
                                report_path=resolved_report,
                                status="CAPTCHA_PAUSE",
                            )
                        base_delay = compute_triangular_jitter_seconds(min_wake_seconds, max_wake_seconds, poll_count=attempt)
                        backoff_s = compute_backoff_delay_seconds(
                            base_delay, consecutive_failures, cap_seconds=max(BACKOFF_MAX_SECONDS, max_wake_seconds * 2.0)
                        )
                        await asyncio.sleep(backoff_s)
                        continue
                    except Exception as exc:  # noqa: BLE001
                        if resolved_report and wake_changed > 0:
                            try:
                                generate_timeline_html(resolved_db, resolved_report, store=store)
                            except Exception as rep_exc:  # noqa: BLE001
                                logger.warning("[SEAT] Failed to regenerate HTML report after error: %s", rep_exc)
                        if is_browser_closed_error(exc, page=page, context=context):
                            consecutive_browser_crashes += 1
                            crash_now_ms = _now_ms()
                            logger.warning(
                                "[SEAT] Browser closed unexpectedly (%d/%d): %s",
                                consecutive_browser_crashes,
                                MAX_BROWSER_RELAUNCH_ATTEMPTS,
                                exc,
                            )
                            if not crash_alert_sent_in_episode and store.can_send_prime_alert(
                                CRASH_ALERT_COOLDOWN_KEY,
                                crash_now_ms,
                                cooldown_ms=CRASH_ALERT_COOLDOWN_MS,
                            ):
                                await send_all_notifications(
                                    cfg.notifications,
                                    build_status_payload(
                                        cfg.notifications,
                                        title="Browser crashed (seat-timeline)",
                                        message=f"Browser/page closed unexpectedly; attempting relaunch.\nError: {exc}",
                                        priority="high",
                                        tags="warning,arrows_counterclockwise",
                                    ),
                                    ntfy_sender=send_ntfy,
                                )
                                store.mark_prime_alert_sent(CRASH_ALERT_COOLDOWN_KEY, crash_now_ms)
                            else:
                                logger.info(
                                    "[SEAT] Suppressing duplicate browser crash alert (episode/30m cooldown active)."
                                )
                            crash_alert_sent_in_episode = True
                            if once:
                                return SeatSweepResult(
                                    success=False,
                                    reason=f"Browser crashed during seat sweep: {exc}",
                                    shows_discovered=discovered_count,
                                    shows_scanned=total_scanned,
                                    fetch_count=total_fetches,
                                    alerts_sent=total_alerts,
                                    relays_sent=total_relays,
                                    db_path=str(resolved_db),
                                    report_path=resolved_report,
                                    status="ERROR",
                                )
                            if consecutive_browser_crashes >= MAX_BROWSER_RELAUNCH_ATTEMPTS:
                                logger.error(
                                    "[SEAT] Browser crashed %d times in a row without a successful poll; exiting.",
                                    consecutive_browser_crashes,
                                )
                                raise SystemExit(1)
                            relaunch_ok = False
                            while relaunch_failures < MAX_BROWSER_RELAUNCH_ATTEMPTS:
                                relaunch_failures += 1
                                backoff_s = compute_backoff_delay_seconds(5.0, relaunch_failures, cap_seconds=120.0)
                                logger.warning(
                                    "[SEAT] Relaunch attempt %d/%d in %.1fs...",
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
                                    logger.error("[SEAT] Relaunch attempt %d failed: %s", relaunch_failures, relaunch_exc)
                            if not relaunch_ok:
                                raise SystemExit(1)
                            continue
                        consecutive_failures += 1
                        logger.warning("[SEAT] Sweep transient error: %s", exc)
                        store.record_sweep_run(
                            started_at_ms=started_ms,
                            finished_at_ms=_now_ms(),
                            shows_scanned=wake_scanned,
                            fetch_count=wake_fetches,
                            status="ERROR",
                            note=str(exc),
                        )
                        if once:
                            return SeatSweepResult(
                                success=False,
                                reason=f"Seat sweep failed: {exc}",
                                shows_discovered=discovered_count,
                                shows_scanned=total_scanned,
                                fetch_count=total_fetches,
                                alerts_sent=total_alerts,
                                relays_sent=total_relays,
                                db_path=str(resolved_db),
                                report_path=resolved_report,
                                status="ERROR",
                            )
                        base_delay = compute_triangular_jitter_seconds(min_wake_seconds, max_wake_seconds, poll_count=attempt)
                        backoff_s = compute_backoff_delay_seconds(
                            base_delay, consecutive_failures, cap_seconds=max(BACKOFF_MAX_SECONDS, max_wake_seconds * 2.0)
                        )
                        await asyncio.sleep(backoff_s)
                        continue

                    jitter_s = compute_triangular_jitter_seconds(min_wake_seconds, max_wake_seconds, poll_count=attempt)
                    rs = store.get_resume_state(
                        _now_ms(),
                        alert_show_date=alert_show_date,
                        alert_show_time=alert_show_time,
                        active_shows=last_discovered_shows,
                        failure_backoff_until_ms=show_backoff_until_ms,
                        non_target_cap_per_hour=NON_TARGET_CAP_PER_HOUR,
                    )
                    nd_ms = rs.get("next_due_in_ms")
                    if nd_ms is not None:
                        edf_s = max(
                            45.0,
                            (nd_ms / 1000.0) + compute_triangular_jitter_seconds(5.0, 25.0, poll_count=attempt),
                        )
                        sleep_s = min(jitter_s, edf_s)
                    else:
                        sleep_s = jitter_s
                    logger.info(
                        "[SEAT] Sleeping %.1fs before next Palazzo sweep wake (next_due=%.0fs)...",
                        sleep_s,
                        (nd_ms / 1000.0) if nd_ms is not None else -1.0,
                    )
                    await asyncio.sleep(sleep_s)
            finally:
                await context.close()
                await close_shared_http_client()
