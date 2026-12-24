"""Multi-movie offline static HTML viewer, index generator, and splitter.

Output layout (under ``report_dir``, default ``logs/multi/report``):
- ``index.html`` — summary-only Live / Archive dashboard with client-side search,
  release labels, and related-run links (never contains seat layouts or frames).
- ``runs/<run_id>.html`` — self-contained offline seat timeline player reusing the
  CSS and strict Content-Security-Policy from ``src/seat_timeline.py``.
- ``runs/<run_id>_part_<slug>.html`` — theatre/month split parts created when a run
  page would exceed ``MAX_RUN_PAGE_BYTES`` (25 MB), linked from ``runs/<run_id>.html``.

Hard invariants:
- Strictly read-only SQLite access (``?mode=ro`` + ``PRAGMA query_only=ON``).
- Never modifies or deletes source databases or Dune history.
- Never invents, interpolates, or smooths missing seat states.
- Strict CSP, zero external URLs/assets/fonts/CDNs, zero ``innerHTML`` sinks.
- Strict HTML and embedded JSON escaping for all District-originating text.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import hashlib
import html
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping, Sequence

from .matcher import parse_time_to_minutes
from .run_catalog import (
    HEALTH_BLOCKED,
    HEALTH_INTERRUPTED,
    HEALTH_SCANNING,
    INCOMPLETE_SHOW_LABEL,
    USER_CHOICE_ACTIVE,
    USER_CHOICE_ARCHIVED,
    USER_CHOICE_PAUSED,
    RunCatalog,
    RunRecord,
)
from .seat_timeline import (
    BLOCK_OPEN_THRESHOLD,
    HEAVY_BOOKING_THRESHOLD,
    IST,
    PAUSE_GAP_THRESHOLD_MS,
    REPORT_CSP_CONTENT,
    STATE_BLOCKED,
    STATE_BOOKED,
    STATE_OPEN,
    _fmt_duration,
    _longest_open_run,
    _safe_json_for_script,
    format_ist_ms,
    format_short_show_date,
    format_short_show_time,
    get_report_css,
    is_show_past,
    unpack_occupancy,
)
from .watchlist import WatchlistEntry


logger = logging.getLogger("ticket_bot.multi_viewer")

DEFAULT_REPORT_DIR = Path("logs") / "multi" / "report"
RUNS_SUBDIR = "runs"
MAX_RUN_PAGE_BYTES = 25 * 1024 * 1024
REBUILD_MIN_INTERVAL_MS = 5 * 60_000
STALE_WARNING_MS = 30 * 60_000
GAP_PAUSE_MS = 1800

_VIEWER_STATE_FILENAME = ".viewer_state.json"
_UNSAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MULTI_UNDERSCORE_RE = re.compile(r"_+")
_MULTI_DOT_RE = re.compile(r"\.{2,}")
_VALID_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_MONTH_KEY_RE = re.compile(r"^(\d{4})-(\d{2})")
_MONTH_NAMES = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


@dataclass(frozen=True)
class RunPageBuildResult:
    """Outcome of building (or skipping) a single run's HTML page(s)."""

    run_id: str
    status: str  # "built" | "skipped_unchanged" | "skipped_throttled" | "skipped_archived" | "error"
    main_path: Path | None = None
    part_paths: tuple[Path, ...] = ()
    byte_size: int = 0
    reason: str = ""


@dataclass(frozen=True)
class IndexBuildResult:
    """Outcome of building (or skipping) ``index.html``."""

    status: str  # "built" | "skipped_unchanged" | "error"
    path: Path | None = None
    run_count: int = 0
    byte_size: int = 0
    reason: str = ""


@dataclass
class RebuildReport:
    """Aggregated outcome of rebuilding changed run pages and the summary index."""

    runs: dict[str, RunPageBuildResult] = field(default_factory=dict)
    index: IndexBuildResult | None = None
    errors: list[str] = field(default_factory=list)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _esc(value: Any) -> str:
    """Escape text for safe insertion into HTML body or double-quoted attributes."""
    return html.escape("" if value is None else str(value), quote=True)


def _safe_filename_part(raw: str, *, fallback: str = "part", max_len: int = 80) -> str:
    """Sanitize a dynamic filename fragment to ``[A-Za-z0-9._-]+`` with no traversal."""
    text = str(raw or "").strip()
    text = text.replace("/", "_").replace("\\", "_")
    text = _UNSAFE_FILENAME_RE.sub("_", text)
    text = _MULTI_DOT_RE.sub("_", text)
    text = _MULTI_UNDERSCORE_RE.sub("_", text)
    text = text.strip("._-")
    if max_len > 0 and len(text) > max_len:
        text = text[:max_len].strip("._-")
    if not text or ".." in text or "/" in text or "\\" in text:
        clean_fb = _UNSAFE_FILENAME_RE.sub("_", str(fallback or "part")).strip("._-") or "part"
        text = clean_fb[:max_len] if max_len > 0 else clean_fb
    if not _VALID_FILENAME_RE.fullmatch(text) or ".." in text:
        return "part"
    return text


def _resolve_within(root: Path, filename: str) -> Path:
    """Resolve ``filename`` strictly inside ``root``, rejecting any path escape."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise ValueError(f"Unsafe filename rejected: {filename!r}")
    root_resolved = root.resolve()
    candidate = (root_resolved / filename).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"Output path escapes directory {root_resolved}: {filename!r}") from exc
    return candidate


def _atomic_write_text(target: Path, content: str) -> Path:
    """Atomically write UTF-8 text via temp file in same directory + fsync + os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return target


def format_ist_full_ms(epoch_ms: int | None) -> str:
    """Format epoch ms as readable IST timestamp including year, e.g. '23 Dec 2026, 7:45:00 PM IST'."""
    if epoch_ms is None:
        return "—"
    dt = datetime.fromtimestamp(int(epoch_ms) / 1000.0, tz=timezone.utc).astimezone(IST)
    hour_12 = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return f"{dt.day} {dt.strftime('%b %Y')}, {hour_12}:{dt.minute:02d}:{dt.second:02d} {ampm} IST"


def format_bytes(num_bytes: int) -> str:
    """Format byte size into a compact human-readable label."""
    size = max(0, int(num_bytes))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024.0:.1f} KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024.0 * 1024.0):.2f} MB"
    return f"{size / (1024.0 * 1024.0 * 1024.0):.2f} GB"


def _format_month_from_iso(raw_date: str | None) -> str | None:
    if not raw_date:
        return None
    m = _MONTH_KEY_RE.match(str(raw_date).strip())
    if not m:
        return None
    year = int(m.group(1))
    month = int(m.group(2))
    if 1 <= month <= 12:
        return f"{_MONTH_NAMES[month - 1]} {year}"
    return None


def _format_month_from_ms(epoch_ms: int | None) -> str | None:
    if epoch_ms is None:
        return None
    dt = datetime.fromtimestamp(int(epoch_ms) / 1000.0, tz=timezone.utc).astimezone(IST)
    return f"{_MONTH_NAMES[dt.month - 1]} {dt.year}"


def _format_release_dates(first_date: str | None, last_date: str | None) -> str:
    f_clean = str(first_date or "").strip()
    l_clean = str(last_date or "").strip()
    if f_clean and l_clean and f_clean != l_clean:
        return f"{f_clean} to {l_clean}"
    return f_clean or l_clean or "—"


def _connect_db_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _db_file_size_bytes(db_path: Path) -> int:
    """Return persisted DB size (main file + WAL), excluding transient ``-shm``."""
    total = 0
    for suffix in ("", "-wal"):
        candidate = Path(f"{db_path}{suffix}")
        try:
            if candidate.is_file():
                total += candidate.stat().st_size
        except OSError:
            pass
    return total


def _display_status(run: RunRecord) -> tuple[str, str, str]:
    """Return ``(display_label, css_key, reason)`` distinguishing movie status from shows."""
    if run.user_choice == USER_CHOICE_ARCHIVED:
        return ("Archived", "archived", "")
    if run.user_choice == USER_CHOICE_PAUSED:
        return ("Paused", "paused", run.health_reason or "paused")
    if run.health == HEALTH_BLOCKED:
        return ("Blocked", "blocked", run.health_reason or "blocked")
    if run.health == HEALTH_SCANNING:
        return ("Scanning", "scanning", run.health_reason or "")
    return ("Interrupted", "interrupted", run.health_reason or "interrupted")


def _normalize_wanted_rows(wanted_rows: Sequence[str] | None) -> tuple[str, ...]:
    if not wanted_rows:
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for raw in wanted_rows:
        cleaned = str(raw or "").strip().upper()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _format_gap_label(started_at_ms: int, ended_at_ms: int | None, reason: str | None) -> str:
    start_ist = format_ist_full_ms(started_at_ms)
    end_ist = format_ist_full_ms(ended_at_ms) if ended_at_ms is not None else "ongoing"
    clean_reason = str(reason or "").strip() or "unknown"
    return f"No data from {start_ist} to {end_ist} ({clean_reason})"


def _serialize_gaps(gaps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in gaps:
        start_ms = int(raw["started_at_ms"])
        end_raw = raw.get("ended_at_ms")
        end_ms = int(end_raw) if end_raw is not None else None
        reason = str(raw.get("reason") or "").strip() or "unknown"
        out.append(
            {
                "id": int(raw.get("id") or 0),
                "started_at_ms": start_ms,
                "ended_at_ms": end_ms,
                "start_ist": format_ist_full_ms(start_ms),
                "end_ist": format_ist_full_ms(end_ms) if end_ms is not None else "ongoing",
                "reason": reason,
                "label": _format_gap_label(start_ms, end_ms, reason),
            }
        )
    out.sort(key=lambda g: (g["started_at_ms"], g["ended_at_ms"] or 10**18, g["id"]))
    return out


def _read_run_quick_stats(db_path: Path) -> dict[str, Any]:
    """Read summary-only stats from a run DB (never touches layouts or occupancy blobs)."""
    result: dict[str, Any] = {
        "show_count": 0,
        "snapshot_count": 0,
        "theatres": [],
        "formats": [],
        "first_show_date": None,
        "last_show_date": None,
        "first_scan_ms": None,
        "last_scan_ms": None,
        "db_size_bytes": _db_file_size_bytes(db_path),
    }
    if not db_path.is_file():
        return result

    conn = _connect_db_readonly(db_path)
    try:
        if _table_exists(conn, "show_meta"):
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       MIN(NULLIF(show_date, '')) AS min_d,
                       MAX(NULLIF(show_date, '')) AS max_d
                FROM show_meta
                """
            ).fetchone()
            if row is not None:
                result["show_count"] = int(row["cnt"] or 0)
                if row["min_d"]:
                    result["first_show_date"] = str(row["min_d"])
                if row["max_d"]:
                    result["last_show_date"] = str(row["max_d"])
            t_rows = conn.execute(
                "SELECT DISTINCT theatre_name FROM show_meta WHERE theatre_name != '' ORDER BY theatre_name ASC"
            ).fetchall()
            result["theatres"] = [str(r[0]) for r in t_rows]
            f_rows = conn.execute(
                "SELECT DISTINCT format_label FROM show_meta WHERE format_label != '' ORDER BY format_label ASC"
            ).fetchall()
            result["formats"] = [str(r[0]) for r in f_rows]

        scan_mins: list[int] = []
        scan_maxs: list[int] = []
        if _table_exists(conn, "seat_keyframes"):
            kf_row = conn.execute(
                "SELECT COUNT(*) AS cnt, MIN(captured_at_ms) AS mn, MAX(captured_at_ms) AS mx FROM seat_keyframes"
            ).fetchone()
            if kf_row is not None:
                result["snapshot_count"] = int(kf_row["cnt"] or 0)
                if kf_row["mn"] is not None:
                    scan_mins.append(int(kf_row["mn"]))
                if kf_row["mx"] is not None:
                    scan_maxs.append(int(kf_row["mx"]))
        if _table_exists(conn, "sweep_runs"):
            sw_row = conn.execute(
                """
                SELECT MIN(started_at_ms) AS mn,
                       MAX(COALESCE(finished_at_ms, started_at_ms)) AS mx
                FROM sweep_runs
                """
            ).fetchone()
            if sw_row is not None:
                if sw_row["mn"] is not None:
                    scan_mins.append(int(sw_row["mn"]))
                if sw_row["mx"] is not None:
                    scan_maxs.append(int(sw_row["mx"]))
        if scan_mins:
            result["first_scan_ms"] = min(scan_mins)
        if scan_maxs:
            result["last_scan_ms"] = max(scan_maxs)
    finally:
        conn.close()
    return result


def _release_sort_key(run: RunRecord, stats: Mapping[str, Any]) -> tuple[str, int, int, str]:
    first_show = str(stats.get("first_show_date") or "")
    first_scan = stats.get("first_scan_ms")
    if first_scan is None:
        first_scan = run.first_scan_ms if run.first_scan_ms is not None else run.created_at_ms
    if not first_show and first_scan is not None:
        first_show = datetime.fromtimestamp(int(first_scan) / 1000.0, tz=timezone.utc).astimezone(IST).strftime("%Y-%m-%d")
    return (first_show or "9999-99-99", int(first_scan), int(run.created_at_ms), run.run_id)


def _compute_release_labels(
    runs: Sequence[RunRecord],
    stats_by_id: Mapping[str, Mapping[str, Any]],
) -> dict[str, str]:
    """Label repeated titles chronologically as ``Release 1 (Mon YYYY)``, ``Release 2 (...)``, etc."""
    groups: dict[str, list[RunRecord]] = {}
    for run in runs:
        key = (run.normalized_title or "").strip()
        if not key:
            continue
        groups.setdefault(key, []).append(run)

    labels: dict[str, str] = {}
    for _key, group_runs in groups.items():
        if len(group_runs) < 2:
            continue
        ordered = sorted(group_runs, key=lambda r: _release_sort_key(r, stats_by_id.get(r.run_id, {})))
        for idx, run in enumerate(ordered, start=1):
            st = stats_by_id.get(run.run_id, {})
            month = (
                _format_month_from_iso(st.get("first_show_date"))
                or _format_month_from_ms(st.get("first_scan_ms"))
                or _format_month_from_ms(run.first_scan_ms)
                or _format_month_from_ms(run.created_at_ms)
            )
            labels[run.run_id] = f"Release {idx} ({month})" if month else f"Release {idx}"
    return labels


def _collect_related_map(
    catalog: RunCatalog,
    runs: Sequence[RunRecord],
    release_labels: Mapping[str, str],
    *,
    href_prefix: str = "runs/",
) -> dict[str, list[dict[str, str]]]:
    """Build related-run link lists for every run from ``catalog`` in one query."""
    runs_by_id = {r.run_id: r for r in runs}
    related_map: dict[str, list[dict[str, str]]] = {r.run_id: [] for r in runs}
    if not runs:
        return related_map

    rows = catalog._conn.execute(  # noqa: SLF001
        "SELECT run_id_a, run_id_b, relation, note FROM related_runs ORDER BY created_at_ms ASC"
    ).fetchall()
    for row in rows:
        id_a = str(row["run_id_a"])
        id_b = str(row["run_id_b"])
        relation = str(row["relation"] or "rerelease")
        for src_id, dst_id in ((id_a, id_b), (id_b, id_a)):
            if src_id not in related_map:
                continue
            other = runs_by_id.get(dst_id)
            if other is None:
                continue
            safe_dst = _safe_filename_part(other.run_id, fallback="run", max_len=128)
            related_map[src_id].append(
                {
                    "run_id": other.run_id,
                    "title": other.title,
                    "city": other.city,
                    "section": other.section,
                    "release_label": release_labels.get(other.run_id, ""),
                    "relation": relation,
                    "href": f"{href_prefix}{safe_dst}.html",
                }
            )
    return related_map


def read_run_summary(
    run: RunRecord,
    *,
    stats: Mapping[str, Any] | None = None,
    release_label: str = "",
    related_runs: Sequence[Mapping[str, Any]] = (),
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Return a summary-only dictionary for ``index.html`` (NO layouts, blobs, or frames)."""
    ref_ms = _now_ms() if now_ms is None else int(now_ms)
    st = dict(stats) if stats is not None else _read_run_quick_stats(run.db_path)
    status_label, status_key, status_reason = _display_status(run)
    first_scan_ms = st.get("first_scan_ms")
    if first_scan_ms is None:
        first_scan_ms = run.first_scan_ms
    last_scan_ms = st.get("last_scan_ms")
    if last_scan_ms is None:
        last_scan_ms = run.last_successful_scan_ms
    last_show_date = st.get("last_show_date") or run.last_show_date
    first_show_date = st.get("first_show_date")
    db_size_bytes = int(st.get("db_size_bytes") or 0)
    safe_id = _safe_filename_part(run.run_id, fallback="run", max_len=128)

    return {
        "run_id": run.run_id,
        "movie_key": run.movie_key,
        "movie_id": run.movie_id,
        "city": run.city,
        "title": run.title,
        "normalized_title": run.normalized_title,
        "user_choice": run.user_choice,
        "section": run.section,
        "health": run.health,
        "status_label": status_label,
        "status_key": status_key,
        "status_reason": status_reason,
        "release_label": release_label,
        "theatres": list(st.get("theatres") or ()),
        "formats": list(st.get("formats") or ()),
        "first_show_date": first_show_date,
        "last_show_date": last_show_date,
        "release_dates_label": _format_release_dates(first_show_date, last_show_date),
        "first_scan_ms": int(first_scan_ms) if first_scan_ms is not None else None,
        "first_scan_ist": format_ist_full_ms(first_scan_ms) if first_scan_ms is not None else "—",
        "last_scan_ms": int(last_scan_ms) if last_scan_ms is not None else None,
        "last_scan_ist": format_ist_full_ms(last_scan_ms) if last_scan_ms is not None else "—",
        "show_count": int(st.get("show_count") or 0),
        "snapshot_count": int(st.get("snapshot_count") or 0),
        "db_size_bytes": db_size_bytes,
        "db_size_label": format_bytes(db_size_bytes),
        "last_updated_ms": ref_ms,
        "last_updated_ist": format_ist_full_ms(ref_ms),
        "report_href": f"{RUNS_SUBDIR}/{safe_id}.html",
        "related_runs": [dict(rel) for rel in related_runs],
    }


def _summary_signature(summary: Mapping[str, Any]) -> str:
    stable = {
        k: v
        for k, v in summary.items()
        if k not in {"last_updated_ms", "last_updated_ist"}
    }
    raw = json.dumps(stable, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _run_signature(
    run: RunRecord,
    stats: Mapping[str, Any],
    *,
    wanted_rows: Sequence[str],
    gaps: Sequence[Mapping[str, Any]],
    show_flags: Mapping[str, Mapping[str, Any]],
    release_label: str,
    related_runs: Sequence[Mapping[str, Any]],
) -> str:
    payload = {
        "run_id": run.run_id,
        "title": run.title,
        "city": run.city,
        "user_choice": run.user_choice,
        "health": run.health,
        "health_reason": run.health_reason,
        "show_count": int(stats.get("show_count") or 0),
        "snapshot_count": int(stats.get("snapshot_count") or 0),
        "first_scan_ms": stats.get("first_scan_ms"),
        "last_scan_ms": stats.get("last_scan_ms"),
        "theatres": list(stats.get("theatres") or ()),
        "formats": list(stats.get("formats") or ()),
        "wanted_rows": list(wanted_rows),
        "gaps": [
            [int(g.get("id") or 0), int(g["started_at_ms"]), g.get("ended_at_ms"), str(g.get("reason") or "")]
            for g in gaps
        ],
        "flags": sorted(
            [
                str(sk),
                int(f.get("incomplete_data") or 0),
                str(f.get("status_label") or ""),
                str(f.get("reason") or ""),
            ]
            for sk, f in show_flags.items()
        ),
        "release_label": release_label,
        "related": sorted(str(rel.get("run_id") or "") for rel in related_runs),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _compute_show_detail_read_only(
    conn: sqlite3.Connection,
    show: Mapping[str, Any],
    *,
    wanted_rows: tuple[str, ...],
    wanted_set: frozenset[str],
    layouts_out: dict[str, dict[str, Any]],
    layout_cache: dict[str, tuple[list[dict[str, Any]], list[str]]],
    show_flag: Mapping[str, Any] | None,
    ref_ms: int,
) -> tuple[dict[str, Any], int]:
    """Compute one show's analytics and real recorded frames strictly read-only."""
    show_key = str(show["show_key"])
    kf_rows = conn.execute(
        """
        SELECT id, layout_hash, captured_at_ms, occupancy_blob,
               open_count, booked_count, blocked_count
        FROM seat_keyframes
        WHERE show_key = ?
        ORDER BY captured_at_ms ASC, id ASC
        """,
        (show_key,),
    ).fetchall()

    trans_by_ts: dict[int, list[dict[str, Any]]] = {}
    total_reopens = 0
    hold_releases = 0
    cancel_reopens = 0
    block_opens = 0
    heavy_bookings = 0

    if _table_exists(conn, "seat_transitions"):
        tr_rows = conn.execute(
            """
            SELECT captured_at_ms, seat_id, row_label, from_state, to_state, event_type
            FROM seat_transitions
            WHERE show_key = ?
            ORDER BY captured_at_ms ASC, id ASC
            """,
            (show_key,),
        ).fetchall()
        for tr in tr_rows:
            ts_tr = int(tr["captured_at_ms"])
            from_st = int(tr["from_state"])
            to_st = int(tr["to_state"])
            ev = str(tr["event_type"])
            row_label = str(tr["row_label"] or "").strip().upper()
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
                    "r": row_label,
                    "f": from_st,
                    "t": to_st,
                    "e": ev,
                    "w": 1 if row_label in wanted_set else 0,
                }
            )

    def _load_layout(lh: str) -> tuple[list[dict[str, Any]], list[str]]:
        cached = layout_cache.get(lh)
        if cached is not None:
            return cached
        l_row = conn.execute(
            "SELECT seats_json, rows_json FROM seat_layouts WHERE layout_hash = ?",
            (lh,),
        ).fetchone()
        if l_row is None:
            pair: tuple[list[dict[str, Any]], list[str]] = ([], [])
        else:
            seats = json.loads(l_row["seats_json"])
            rows_order = json.loads(l_row["rows_json"])
            pair = (seats, rows_order)
        layout_cache[lh] = pair
        return pair

    frames: list[dict[str, Any]] = []
    t50_ms: int | None = None
    t90_ms: int | None = None
    row_ever_open: dict[str, bool] = {r: False for r in wanted_rows}
    row_last_open_ts: dict[str, int] = {}
    row_latest_open_count: dict[str, int] = {r: 0 for r in wanted_rows}
    row_latest_total_count: dict[str, int] = {r: 0 for r in wanted_rows}
    first_ts = int(kf_rows[0]["captured_at_ms"]) if kf_rows else 0
    last_idx = len(kf_rows) - 1

    for kf_idx, kf in enumerate(kf_rows):
        lh = str(kf["layout_hash"])
        ts = int(kf["captured_at_ms"])
        open_cnt = int(kf["open_count"])
        booked_cnt = int(kf["booked_count"])
        blocked_cnt = int(kf["blocked_count"])
        bookable = open_cnt + booked_cnt
        if bookable > 0:
            fill = booked_cnt / bookable
            if t50_ms is None and fill >= 0.50:
                t50_ms = ts - first_ts
            if t90_ms is None and fill >= 0.90:
                t90_ms = ts - first_ts

        seats, rows_order = _load_layout(lh)
        if lh not in layouts_out:
            layouts_out[lh] = {"seats": seats, "rows": rows_order}

        per_row_open: dict[str, int] = {}
        per_row_total: dict[str, int] = {}
        row_state_lists: dict[str, list[int]] = {}
        if seats and wanted_set:
            states = unpack_occupancy(bytes(kf["occupancy_blob"]), len(seats))
            for meta, st in zip(seats, states):
                rl = str(meta.get("r") or "").strip().upper()
                if rl in wanted_set:
                    row_state_lists.setdefault(rl, []).append(st)
                    if st != STATE_BLOCKED:
                        per_row_total[rl] = per_row_total.get(rl, 0) + 1
                    if st == STATE_OPEN:
                        per_row_open[rl] = per_row_open.get(rl, 0) + 1
            for rl in wanted_rows:
                if per_row_open.get(rl, 0) > 0:
                    row_ever_open[rl] = True
                    row_last_open_ts[rl] = ts
            if kf_idx == last_idx:
                for rl in wanted_rows:
                    row_latest_open_count[rl] = per_row_open.get(rl, 0)
                    row_latest_total_count[rl] = per_row_total.get(rl, 0)

        frame_trans = trans_by_ts.get(ts, [])
        opened_cnt = sum(1 for tr in frame_trans if tr["t"] == STATE_OPEN)
        closed_cnt = sum(1 for tr in frame_trans if tr["t"] == STATE_BOOKED)
        event_types = {tr["e"] for tr in frame_trans}
        has_wanted_open = any(tr["t"] == STATE_OPEN and tr["w"] == 1 for tr in frame_trans)
        has_block_open = "BLOCK_OPENED" in event_types or opened_cnt >= BLOCK_OPEN_THRESHOLD
        has_cancel_reopen = "CANCEL_REOPEN" in event_types
        has_hold_release = "HOLD_RELEASED" in event_types
        has_heavy_booking = "HEAVY_BOOKING" in event_types or closed_cnt >= HEAVY_BOOKING_THRESHOLD

        if has_block_open:
            dot_kind = "BLOCK_OPENED"
            dot_label = "Block / Wave Opened"
        elif has_wanted_open:
            dot_kind = "PRIME_ROW_OPENED"
            if has_cancel_reopen and has_hold_release:
                dot_label = "Wanted Row Opened (Hold & Cancel)"
            elif has_cancel_reopen:
                dot_label = "Wanted Row Opened (Cancel Reopen)"
            elif has_hold_release:
                dot_label = "Wanted Row Opened (Hold Released)"
            else:
                dot_label = "Wanted Row Opened"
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
        wanted_summary = {
            rl: {
                "open": per_row_open.get(rl, 0),
                "total": per_row_total.get(rl, 0),
                "maxRun": _longest_open_run(row_state_lists.get(rl, ())),
            }
            for rl in wanted_rows
            if rl in row_state_lists
        }
        prev_ts = int(frames[-1]["ts"]) if frames else None
        gap_from_prev_ms = (ts - prev_ts) if (prev_ts is not None and ts >= prev_ts) else 0
        paused_gap_label = (
            f"Paused {_fmt_duration(gap_from_prev_ms)}"
            if (prev_ts is not None and gap_from_prev_ms >= PAUSE_GAP_THRESHOLD_MS)
            else ""
        )
        frames.append(
            {
                "ts": ts,
                "ist": format_ist_ms(ts),
                "istFull": format_ist_full_ms(ts),
                "gapFromPrevMs": gap_from_prev_ms,
                "pausedGapLabel": paused_gap_label,
                "lh": lh,
                "occ": base64.b64encode(bytes(kf["occupancy_blob"])).decode("ascii"),
                "open": open_cnt,
                "booked": booked_cnt,
                "blocked": blocked_cnt,
                "dOpen": opened_cnt,
                "dClose": closed_cnt,
                "dot": dot_kind,
                "dotLabel": dot_label,
                "changedIds": [tr["id"] for tr in frame_trans],
                "affectedIds": affected_ids[:16],
                "affectedTotal": len(affected_ids),
                "wanted": wanted_summary,
            }
        )

    row_survival_ms: dict[str, int | None] = {}
    row_still_open: dict[str, bool] = {}
    for rl in wanted_rows:
        if not row_ever_open[rl]:
            row_survival_ms[rl] = None
            row_still_open[rl] = False
        else:
            row_survival_ms[rl] = row_last_open_ts[rl] - first_ts
            row_still_open[rl] = row_latest_open_count[rl] > 0

    latest_open = int(kf_rows[-1]["open_count"]) if kf_rows else 0
    latest_booked = int(kf_rows[-1]["booked_count"]) if kf_rows else 0
    latest_blocked = int(kf_rows[-1]["blocked_count"]) if kf_rows else 0
    latest_bookable = latest_open + latest_booked
    latest_fill = round(latest_booked / latest_bookable, 4) if latest_bookable > 0 else 0.0

    wanted_avail_sum = sum(row_latest_open_count.values())
    wanted_total_sum = sum(row_latest_total_count.values())
    wanted_open_ratio = (wanted_avail_sum / wanted_total_sum) if wanted_total_sum > 0 else (1.0 - latest_fill)
    reopen_bonus = min(18.0, (cancel_reopens + block_opens) * 2.5)
    speed_penalty = 0.0
    if t50_ms is not None:
        t50_min = t50_ms / 60000.0
        if t50_min <= 30:
            speed_penalty = 20.0
        elif t50_min <= 120:
            speed_penalty = 10.0
    score = round(
        max(0.0, min(100.0, (wanted_open_ratio * 55.0) + ((1.0 - latest_fill) * 30.0) + reopen_bonus - speed_penalty)),
        1,
    )
    if not kf_rows:
        recommendation = "No snapshots recorded yet."
    elif score >= 70:
        recommendation = "Strong availability in wanted rows."
    elif score >= 45:
        recommendation = "Moderate availability; monitor reopen events."
    else:
        recommendation = "Filling fast; book early when wanted rows open."

    status_upper = str(show.get("status") or "").strip().upper()
    is_ended = status_upper in {"PAST", "EXPIRED", "ENDED"} or is_show_past(
        str(show.get("show_date") or ""),
        str(show.get("show_time") or ""),
        ref_ms,
    )
    incomplete_data = bool(show_flag and int(show_flag.get("incomplete_data") or 0))
    incomplete_label = (
        str(show_flag.get("status_label") or INCOMPLETE_SHOW_LABEL)
        if incomplete_data
        else ""
    )
    incomplete_reason = str(show_flag.get("reason") or "") if incomplete_data else ""

    item = {
        "show_key": show_key,
        "theatre_name": str(show.get("theatre_name") or ""),
        "movie_name": str(show.get("movie_name") or ""),
        "format_label": str(show.get("format_label") or ""),
        "show_date": str(show.get("show_date") or ""),
        "show_time": str(show.get("show_time") or ""),
        "status": str(show.get("status") or ""),
        "is_past": is_ended,
        "incomplete_data": incomplete_data,
        "incomplete_label": incomplete_label,
        "incomplete_reason": incomplete_reason,
        "analytics": {
            "show_key": show_key,
            "snapshot_count": len(kf_rows),
            "t50_ms": t50_ms,
            "t90_ms": t90_ms,
            "row_survival_ms": row_survival_ms,
            "row_still_open": row_still_open,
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
            "last_updated_ms": int(kf_rows[-1]["captured_at_ms"]) if kf_rows else 0,
        },
        "frames": frames,
    }
    return item, len(kf_rows)


def read_run_detail_payload(
    run: RunRecord,
    *,
    wanted_rows: Sequence[str] = (),
    gaps: Sequence[Mapping[str, Any]] = (),
    show_flags: Mapping[str, Mapping[str, Any]] | None = None,
    release_label: str = "",
    related_runs: Sequence[Mapping[str, Any]] = (),
    db_size_bytes: int | None = None,
    now_ms: int | None = None,
    back_href: str = "../index.html",
) -> dict[str, Any]:
    """Read a complete run payload strictly read-only for the run player HTML page."""
    ref_ms = _now_ms() if now_ms is None else int(now_ms)
    clean_wanted = _normalize_wanted_rows(wanted_rows)
    wanted_set = frozenset(clean_wanted)
    flags_map = dict(show_flags) if show_flags else {}
    serialized_gaps = _serialize_gaps(gaps)

    layouts_out: dict[str, dict[str, Any]] = {}
    shows_out: list[dict[str, Any]] = []
    snapshot_total = 0
    theatres_set: set[str] = set()
    formats_set: set[str] = set()
    first_scan_ms = run.first_scan_ms
    last_scan_ms = run.last_successful_scan_ms
    eff_db_size = _db_file_size_bytes(run.db_path) if db_size_bytes is None else int(db_size_bytes)

    if run.db_path.is_file():
        conn = _connect_db_readonly(run.db_path)
        try:
            if _table_exists(conn, "show_meta"):
                show_rows = conn.execute(
                    """
                    SELECT show_key, theatre_name, movie_name, format_label,
                           show_date, show_time, seat_url, first_seen_ms, last_seen_ms, status
                    FROM show_meta
                    """
                ).fetchall()
                layout_cache: dict[str, tuple[list[dict[str, Any]], list[str]]] = {}
                for row in show_rows:
                    show_dict = dict(row)
                    sk = str(show_dict["show_key"])
                    if show_dict.get("theatre_name"):
                        theatres_set.add(str(show_dict["theatre_name"]))
                    if show_dict.get("format_label"):
                        formats_set.add(str(show_dict["format_label"]))
                    item, snap_cnt = _compute_show_detail_read_only(
                        conn,
                        show_dict,
                        wanted_rows=clean_wanted,
                        wanted_set=wanted_set,
                        layouts_out=layouts_out,
                        layout_cache=layout_cache,
                        show_flag=flags_map.get(sk),
                        ref_ms=ref_ms,
                    )
                    snapshot_total += snap_cnt
                    if item["frames"]:
                        fr_first = int(item["frames"][0]["ts"])
                        fr_last = int(item["frames"][-1]["ts"])
                        first_scan_ms = fr_first if first_scan_ms is None else min(first_scan_ms, fr_first)
                        last_scan_ms = fr_last if last_scan_ms is None else max(last_scan_ms, fr_last)
                    shows_out.append(item)
        finally:
            conn.close()

    def _sort_show(s: Mapping[str, Any]) -> tuple[str, int, str, str]:
        mins = parse_time_to_minutes(str(s.get("show_time") or ""))
        return (
            str(s.get("show_date") or "9999-99-99"),
            mins if mins is not None else 10**6,
            str(s.get("theatre_name") or ""),
            str(s.get("show_key") or ""),
        )

    upcoming = sorted((s for s in shows_out if not s["is_past"]), key=_sort_show)
    ended = sorted((s for s in shows_out if s["is_past"]), key=_sort_show)
    ordered_shows = upcoming + ended
    default_show_key = ordered_shows[0]["show_key"] if ordered_shows else ""

    status_label, status_key, status_reason = _display_status(run)
    dates = sorted({str(s["show_date"]) for s in ordered_shows if s.get("show_date")})

    return {
        "run_id": run.run_id,
        "movie_id": run.movie_id,
        "city": run.city,
        "title": run.title,
        "user_choice": run.user_choice,
        "section": run.section,
        "health": run.health,
        "status_label": status_label,
        "status_key": status_key,
        "status_reason": status_reason,
        "release_label": release_label,
        "theatres": sorted(theatres_set),
        "formats": sorted(formats_set),
        "release_dates_label": _format_release_dates(dates[0] if dates else None, dates[-1] if dates else run.last_show_date),
        "first_scan_ms": first_scan_ms,
        "first_scan_ist": format_ist_full_ms(first_scan_ms) if first_scan_ms is not None else "—",
        "last_scan_ms": last_scan_ms,
        "last_scan_ist": format_ist_full_ms(last_scan_ms) if last_scan_ms is not None else "—",
        "show_count": len(ordered_shows),
        "snapshot_count": snapshot_total,
        "db_size_bytes": eff_db_size,
        "db_size_label": format_bytes(eff_db_size),
        "last_updated_ms": ref_ms,
        "last_updated_ist": format_ist_full_ms(ref_ms),
        "stale_warning_ms": STALE_WARNING_MS,
        "gap_pause_ms": GAP_PAUSE_MS,
        "wanted_rows": list(clean_wanted),
        "gaps": serialized_gaps,
        "related_runs": [dict(rel) for rel in related_runs],
        "back_href": back_href,
        "main_run_href": "",
        "part_label": "",
        "split_parts": [],
        "selected_show_key": default_show_key,
        "layouts": layouts_out,
        "shows": ordered_shows,
    }


def _subset_payload(
    base_payload: Mapping[str, Any],
    shows: Sequence[Mapping[str, Any]],
    *,
    part_label: str,
    main_run_href: str,
) -> dict[str, Any]:
    """Return a lossless payload slice containing ONLY ``shows`` and their referenced layouts."""
    needed_hashes = {
        str(fr["lh"])
        for s in shows
        for fr in s.get("frames", ())
        if fr.get("lh")
    }
    base_layouts = base_payload.get("layouts") or {}
    layouts_slice = {lh: base_layouts[lh] for lh in needed_hashes if lh in base_layouts}
    snap_count = sum(len(s.get("frames", ())) for s in shows)
    theatres = sorted({str(s.get("theatre_name") or "") for s in shows if s.get("theatre_name")})
    formats = sorted({str(s.get("format_label") or "") for s in shows if s.get("format_label")})
    dates = sorted({str(s.get("show_date") or "") for s in shows if s.get("show_date")})

    out = dict(base_payload)
    out["shows"] = list(shows)
    out["layouts"] = layouts_slice
    out["show_count"] = len(shows)
    out["snapshot_count"] = snap_count
    out["theatres"] = theatres
    out["formats"] = formats
    out["release_dates_label"] = _format_release_dates(dates[0] if dates else None, dates[-1] if dates else None)
    out["selected_show_key"] = shows[0]["show_key"] if shows else ""
    out["part_label"] = part_label
    out["main_run_href"] = main_run_href
    out["split_parts"] = []
    return out


_EXTRA_VIEWER_CSS = """
.nav-row{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:6px}
.nav-link{display:inline-flex;align-items:center;gap:5px;color:#7dd3fc;text-decoration:none;font-size:12px;font-weight:600;padding:3px 8px;border:1px solid #334155;border-radius:6px;background:var(--panel2)}
.nav-link:hover{border-color:#38bdf8;color:#e0f2fe}
.badge{display:inline-flex;align-items:center;gap:4px;font-size:11px;font-weight:700;padding:2px 8px;border-radius:999px;border:1px solid transparent;white-space:nowrap}
.badge-scanning{background:rgba(16,185,129,.16);color:#6ee7b7;border-color:rgba(16,185,129,.45)}
.badge-paused{background:rgba(245,158,11,.16);color:#fcd34d;border-color:rgba(245,158,11,.45)}
.badge-interrupted{background:rgba(249,115,22,.16);color:#fdba74;border-color:rgba(249,115,22,.45)}
.badge-blocked{background:rgba(239,68,68,.18);color:#fca5a5;border-color:rgba(239,68,68,.45)}
.badge-archived{background:rgba(100,116,139,.22);color:#cbd5e1;border-color:rgba(148,163,184,.4)}
.badge-release{background:rgba(56,189,248,.16);color:#7dd3fc;border-color:rgba(56,189,248,.45)}
.badge-incomplete{background:rgba(239,68,68,.14);color:#fca5a5;border-color:rgba(239,68,68,.4)}
.stale-banner{display:none;background:rgba(239,68,68,.14);border:1px solid rgba(239,68,68,.5);color:#fecaca;border-radius:10px;padding:10px 14px;font-size:13px;font-weight:600}
.stale-banner.show{display:block}
.gaps-panel{display:none;background:rgba(245,158,11,.08);border:1px solid rgba(245,158,11,.35);border-radius:10px;padding:10px 14px;font-size:12px;color:#fde68a}
.gaps-panel.show{display:block}
.gaps-list{margin:6px 0 0;padding-left:18px;display:flex;flex-direction:column;gap:3px}
.gap-marker{position:absolute;top:0;height:100%;background:repeating-linear-gradient(45deg,rgba(245,158,11,.45),rgba(245,158,11,.45) 4px,rgba(15,23,42,.35) 4px,rgba(15,23,42,.35) 8px);border-radius:4px;pointer-events:none}
.gap-note{color:#fcd34d;font-weight:600}
.parts-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:10px;margin-top:8px}
.part-card{display:flex;flex-direction:column;gap:4px;background:var(--panel2);border:1px solid #334155;border-radius:10px;padding:12px;text-decoration:none;color:var(--text)}
.part-card:hover{border-color:#38bdf8}
.search-input{background:var(--panel2);color:var(--text);border:1px solid #334155;border-radius:8px;padding:7px 11px;font-size:13px;min-width:240px}
.search-input:focus{outline:none;border-color:#38bdf8}
.cards-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:12px}
.run-card{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:14px 16px;display:flex;flex-direction:column;gap:8px;transition:border-color .12s ease;cursor:pointer}
.run-card:hover{border-color:#38bdf8}
.run-card-head{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.run-title-link{color:#f8fafc;text-decoration:none;font-size:16px;font-weight:700;line-height:1.3}
.run-title-link:hover{color:#7dd3fc}
.meta-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px 10px;font-size:12px}
.meta-k{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.35px}
.meta-v{color:var(--text);word-break:break-word}
.rel-links{display:flex;flex-wrap:wrap;gap:6px;margin-top:2px}
.updated-meta{color:var(--muted);font-size:12px}
.card-reason{font-size:12px;color:#fcd34d;background:rgba(245,158,11,.1);border:1px solid rgba(245,158,11,.3);border-radius:6px;padding:4px 8px}
.card-stale{display:none;font-size:12px;font-weight:700;color:#fecaca;background:rgba(239,68,68,.16);border:1px solid rgba(239,68,68,.45);border-radius:6px;padding:4px 8px}
.card-stale.show{display:block}
"""


_RUN_PAGE_JS = r"""
(function(){
  "use strict";
  const SVG_NS = "http://www.w3.org/2000/svg";
  const DATA = JSON.parse(document.getElementById("timeline-data").textContent || "{}");
  const SHOWS = Array.isArray(DATA.shows) ? DATA.shows : [];
  const LAYOUTS = DATA.layouts || {};
  const WANTED_ROWS = Array.isArray(DATA.wanted_rows) ? DATA.wanted_rows : [];
  const GAPS = Array.isArray(DATA.gaps) ? DATA.gaps : [];
  const SPLIT_PARTS = Array.isArray(DATA.split_parts) ? DATA.split_parts : [];
  const STALE_MS = typeof DATA.stale_warning_ms === "number" ? DATA.stale_warning_ms : (30 * 60 * 1000);
  const GAP_PAUSE_MS = typeof DATA.gap_pause_ms === "number" ? DATA.gap_pause_ms : 1800;
  const STATE_KEY = "multi_viewer_state_" + String(DATA.run_id || "run");
  const STATE_LABEL = ["OPEN","BOOKED","BLOCKED","UNKNOWN"];
  const STATE_COLOR = ["#10b981","#334155","#1e293b","#64748b"];
  const DOT_COLORS = {
    PRIME_ROW_OPENED:"#22c55e",
    HOLD_RELEASED:"#38bdf8",
    CANCEL_REOPEN:"#f59e0b",
    BLOCK_OPENED:"#a855f7",
    HEAVY_BOOKING:"#ef4444"
  };
  const MONTHS_SHORT = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];

  const els = {
    staleBanner: document.getElementById("stale-banner"),
    lastUpdated: document.getElementById("last-updated-text"),
    btnRefresh: document.getElementById("btn-refresh"),
    partsSection: document.getElementById("parts-section"),
    partsGrid: document.getElementById("parts-grid"),
    gapsPanel: document.getElementById("gaps-panel"),
    gapsList: document.getElementById("gaps-list"),
    tabUpcoming: document.getElementById("tab-upcoming"),
    tabEnded: document.getElementById("tab-ended"),
    theatreSelect: document.getElementById("theatre-select"),
    dateSelect: document.getElementById("date-select"),
    showSelect: document.getElementById("show-select"),
    showFlags: document.getElementById("show-flags"),
    empty: document.getElementById("empty-state"),
    body: document.getElementById("app-body"),
    slider: document.getElementById("timeline-slider"),
    progress: document.getElementById("scrubber-progress"),
    gapLayer: document.getElementById("gap-layer"),
    thumb: document.getElementById("scrubber-thumb"),
    markers: document.getElementById("marker-layer"),
    frameIst: document.getElementById("frame-ist"),
    frameCounter: document.getElementById("frame-counter"),
    frameNote: document.getElementById("frame-event-note"),
    btnPrevEvent: document.getElementById("btn-prev-event"),
    btnStepBack: document.getElementById("btn-step-back"),
    btnPlay: document.getElementById("btn-play"),
    btnStepFwd: document.getElementById("btn-step-fwd"),
    btnNextEvent: document.getElementById("btn-next-event"),
    speed: document.getElementById("speed-select"),
    seatSvg: document.getElementById("seat-svg"),
    stOpen: document.getElementById("st-open"),
    stBooked: document.getElementById("st-booked"),
    stBlocked: document.getElementById("st-blocked"),
    stDelta: document.getElementById("st-delta"),
    wantedBars: document.getElementById("wanted-row-bars"),
    wantedHeading: document.getElementById("wanted-heading"),
    wantedLegend: document.getElementById("wanted-legend"),
    changedChips: document.getElementById("changed-chips"),
    trendCards: document.getElementById("trend-cards"),
    curveSvg: document.getElementById("curve-svg"),
    recLine: document.getElementById("recommendation-line"),
    showsThead: document.getElementById("shows-thead-row"),
    showsTbody: document.getElementById("shows-tbody"),
    tooltip: document.getElementById("tooltip")
  };

  let curShow = null;
  let curIdx = 0;
  let playTimer = null;
  let gapPauseTimer = null;
  let isPlaying = false;
  let activeTab = "upcoming";
  let selTheatre = "";
  let selDate = "";
  let renderedLayoutHash = "";
  let seatRects = [];
  let markerByIdx = Object.create(null);
  let activeMarkerIdx = -1;
  let curvePlayhead = null;
  let curvePts = [];

  const UPCOMING_SHOWS = SHOWS.filter(s => !s.is_past);
  const ENDED_SHOWS = SHOWS.filter(s => !!s.is_past);

  function svgEl(tag, attrs){
    const n = document.createElementNS(SVG_NS, tag);
    if(attrs){ for(const [k,v] of Object.entries(attrs)){ n.setAttribute(k, String(v)); } }
    return n;
  }
  function clearEl(node){ if(!node) return; while(node.firstChild){ node.removeChild(node.firstChild); } }

  function fmtDur(ms){
    if(ms === null || ms === undefined) return "—";
    const m = Math.max(0, Math.round(ms / 60000));
    if(m < 60) return m + "m";
    const h = Math.floor(m / 60), r = m % 60;
    return h + "h " + String(r).padStart(2,"0") + "m";
  }
  function fmtShortDate(raw){
    const s = String(raw || "").trim();
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
    if(!m) return s;
    const mi = parseInt(m[2], 10) - 1;
    const day = parseInt(m[3], 10);
    if(mi < 0 || mi > 11 || !day) return s;
    return day + " " + MONTHS_SHORT[mi];
  }
  function fmtShortTime(raw){
    const s = String(raw || "").trim();
    const m12 = /^(\d{1,2}):(\d{2})\s*([AaPp][Mm])$/.exec(s);
    if(m12){
      const h = parseInt(m12[1], 10), mn = m12[2];
      if(h >= 1 && h <= 12) return h + ":" + mn + " " + m12[3].toUpperCase();
    }
    const m24 = /^(\d{1,2}):(\d{2})$/.exec(s);
    if(m24){
      const h24 = parseInt(m24[1], 10), mn = m24[2];
      if(h24 >= 0 && h24 <= 23){
        const h12 = (h24 % 12) || 12;
        return h12 + ":" + mn + " " + (h24 < 12 ? "AM" : "PM");
      }
    }
    return s;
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
    const h = document.createElement("div"); h.className = "tt-head"; h.textContent = title;
    els.tooltip.appendChild(h);
    if(line1){ const d1 = document.createElement("div"); d1.className = "tt-sub"; d1.textContent = line1; els.tooltip.appendChild(d1); }
    if(line2){ const d2 = document.createElement("div"); d2.className = "tt-sub"; d2.textContent = line2; els.tooltip.appendChild(d2); }
    els.tooltip.style.display = "block";
    positionTip(ev);
  }
  function positionTip(ev){
    const x = Math.min(window.innerWidth - 315, ev.clientX + 14);
    const y = Math.max(10, Math.min(window.innerHeight - 100, ev.clientY - 14));
    els.tooltip.style.left = Math.max(8, x) + "px";
    els.tooltip.style.top = y + "px";
  }
  function hideTip(){ els.tooltip.style.display = "none"; }

  function checkStaleWarning(){
    const updatedMs = Number(DATA.last_updated_ms || 0);
    const isLiveActive = DATA.section === "live" && DATA.user_choice === "ACTIVE";
    if(!isLiveActive || !updatedMs){
      els.staleBanner.classList.remove("show");
      return;
    }
    const ageMs = Date.now() - updatedMs;
    if(ageMs > STALE_MS){
      const mins = Math.max(1, Math.round(ageMs / 60000));
      els.staleBanner.textContent = "May be interrupted — Last updated " + fmtDur(mins * 60000) + " ago (" + String(DATA.last_updated_ist || "") + ").";
      els.staleBanner.classList.add("show");
    } else {
      els.staleBanner.classList.remove("show");
    }
  }

  function saveViewState(){
    const st = {
      tab: activeTab,
      theatre: selTheatre,
      date: selDate,
      show: curShow ? curShow.show_key : "",
      idx: curIdx,
      ts: (curShow && curShow.frames[curIdx]) ? curShow.frames[curIdx].ts : 0
    };
    const encoded = encodeURIComponent(JSON.stringify(st));
    try { history.replaceState(null, "", "#state=" + encoded); } catch(_e) {}
    try { sessionStorage.setItem(STATE_KEY, JSON.stringify(st)); } catch(_e) {}
  }

  function loadViewState(){
    try {
      const hash = String(window.location.hash || "");
      if(hash.startsWith("#state=")){
        const parsed = JSON.parse(decodeURIComponent(hash.slice(7)));
        if(parsed && typeof parsed === "object") return parsed;
      }
    } catch(_e) {}
    try {
      const raw = sessionStorage.getItem(STATE_KEY);
      if(raw){
        const parsed = JSON.parse(raw);
        if(parsed && typeof parsed === "object") return parsed;
      }
    } catch(_e) {}
    return null;
  }

  function renderSplitParts(){
    if(!els.partsSection || !els.partsGrid) return;
    if(SPLIT_PARTS.length === 0){
      els.partsSection.style.display = "none";
      return;
    }
    els.partsSection.style.display = "block";
    clearEl(els.partsGrid);
    for(const part of SPLIT_PARTS){
      const a = document.createElement("a");
      a.className = "part-card";
      a.href = String(part.href || "#");
      const title = document.createElement("div");
      title.style.fontWeight = "700";
      title.style.color = "#7dd3fc";
      title.textContent = String(part.label || part.filename || "Part");
      const meta = document.createElement("div");
      meta.style.fontSize = "12px";
      meta.style.color = "var(--muted)";
      meta.textContent = String(part.show_count || 0) + " show(s) • " + String(part.snapshot_count || 0) + " snapshot(s) • " + String(part.size_label || "");
      a.appendChild(title);
      a.appendChild(meta);
      els.partsGrid.appendChild(a);
    }
  }

  function renderGapsPanel(){
    if(!els.gapsPanel || !els.gapsList) return;
    if(GAPS.length === 0){
      els.gapsPanel.classList.remove("show");
      return;
    }
    clearEl(els.gapsList);
    for(const g of GAPS){
      const li = document.createElement("li");
      li.textContent = String(g.label || ("No data from " + g.start_ist + " to " + g.end_ist + " (" + g.reason + ")"));
      els.gapsList.appendChild(li);
    }
    els.gapsPanel.classList.add("show");
  }

  function findGapBetween(tsA, tsB){
    if(typeof tsA !== "number" || typeof tsB !== "number" || tsB < tsA) return null;
    for(const g of GAPS){
      const gs = Number(g.started_at_ms);
      const ge = (g.ended_at_ms === null || g.ended_at_ms === undefined) ? Infinity : Number(g.ended_at_ms);
      if(gs <= tsB && ge >= tsA){
        if((gs > tsA && gs <= tsB) || (ge >= tsA && ge < tsB) || (gs <= tsA && ge >= tsB)){
          return g;
        }
      }
    }
    return null;
  }

  function stopPlay(){
    isPlaying = false;
    if(playTimer !== null){ clearTimeout(playTimer); playTimer = null; }
    if(gapPauseTimer !== null){ clearTimeout(gapPauseTimer); gapPauseTimer = null; }
    if(els.btnPlay) els.btnPlay.textContent = "Play";
  }

  function scheduleNextTick(){
    if(!isPlaying || !curShow || curShow.frames.length <= 1){ stopPlay(); return; }
    if(curIdx >= curShow.frames.length - 1){ stopPlay(); return; }
    const speed = parseFloat(els.speed.value || "1") || 1;
    const stepMs = Math.max(180, Math.round(900 / speed));
    const curTs = curShow.frames[curIdx].ts;
    const nextTs = curShow.frames[curIdx + 1].ts;
    const crossedGap = findGapBetween(curTs, nextTs);
    if(crossedGap){
      els.frameNote.textContent = String(crossedGap.label || "No data gap");
      els.frameNote.classList.add("gap-note");
      gapPauseTimer = setTimeout(()=>{
        gapPauseTimer = null;
        if(!isPlaying) return;
        setFrame(curIdx + 1);
        scheduleNextTick();
      }, GAP_PAUSE_MS);
      return;
    }
    playTimer = setTimeout(()=>{
      playTimer = null;
      if(!isPlaying) return;
      setFrame(curIdx + 1);
      scheduleNextTick();
    }, stepMs);
  }

  function startPlay(){
    if(!curShow || curShow.frames.length <= 1) return;
    stopPlay();
    if(curIdx >= curShow.frames.length - 1){ setFrame(0); }
    isPlaying = true;
    els.btnPlay.textContent = "Pause";
    scheduleNextTick();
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
      if(!rowBounds[s.r]) rowBounds[s.r] = {y: s.y + s.h / 2, n: 1};
      else { rowBounds[s.r].y += s.y + s.h / 2; rowBounds[s.r].n += 1; }
    }
    for(const [rl, info] of Object.entries(rowBounds)){
      const ry = info.y / info.n - minY + padY + 4;
      const isWanted = WANTED_ROWS.includes(String(rl).toUpperCase());
      for(const lx of [16, w - 16]){
        const lbl = svgEl("text", {
          x: lx, y: ry, "text-anchor": "middle", "font-size": "11",
          "font-weight": isWanted ? "700" : "500",
          fill: isWanted ? "#86efac" : "#94a3b8"
        });
        lbl.textContent = rl;
        els.seatSvg.appendChild(lbl);
      }
    }

    for(let i = 0; i < seats.length; i++){
      const s = seats[i];
      const rx = s.x - minX + padX;
      const ry = s.y - minY + padY;
      const isWanted = WANTED_ROWS.includes(String(s.r || "").toUpperCase());
      const rect = svgEl("rect", {
        x: rx, y: ry, width: Math.max(8, s.w - 2), height: Math.max(8, s.h - 2),
        rx: 4, ry: 4, fill: STATE_COLOR[3],
        stroke: isWanted ? "#3b82f6" : "#0f172a",
        "stroke-width": isWanted ? "1.2" : "0.6"
      });
      rect.addEventListener("mouseenter", (ev)=>{
        const fr = curShow && curShow.frames[curIdx];
        const st = rect.dataset.stateLabel || "UNKNOWN";
        const chg = fr && (fr.changedIds || []).includes(s.id) ? "Changed at this frame" : "";
        showTip(ev, s.id + (s.r ? " (Row " + s.r + ")" : ""), st + (s.t ? " • " + s.t : ""), chg);
      });
      rect.addEventListener("mousemove", positionTip);
      rect.addEventListener("mouseleave", hideTip);
      els.seatSvg.appendChild(rect);
      seatRects.push({el: rect, meta: s, isWanted: isWanted});
    }
  }

  function renderGapOverlay(){
    if(!els.gapLayer) return;
    clearEl(els.gapLayer);
    if(!curShow || curShow.frames.length < 2 || GAPS.length === 0) return;
    const frames = curShow.frames;
    const denom = Math.max(1, frames.length - 1);
    for(let i = 0; i < frames.length - 1; i++){
      const g = findGapBetween(frames[i].ts, frames[i + 1].ts);
      if(!g) continue;
      const leftPct = (i / denom) * 100;
      const widthPct = Math.max(1.2, ((i + 1) / denom) * 100 - leftPct);
      const band = document.createElement("div");
      band.className = "gap-marker";
      band.style.left = leftPct.toFixed(3) + "%";
      band.style.width = widthPct.toFixed(3) + "%";
      band.title = String(g.label || "");
      els.gapLayer.appendChild(band);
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
      dot.setAttribute("aria-label", fr.dotLabel + " at " + (fr.istFull || fr.ist));
      dot.addEventListener("click", (ev)=>{
        ev.stopPropagation();
        stopPlay();
        setFrame(i);
      });
      dot.addEventListener("mouseenter", (ev)=>{
        const ids = fr.affectedIds.length
          ? fr.affectedIds.join(", ") + (fr.affectedTotal > fr.affectedIds.length ? " +" + (fr.affectedTotal - fr.affectedIds.length) + " more" : "")
          : "—";
        showTip(ev, fr.dotLabel, (fr.istFull || fr.ist) + " | +" + fr.dOpen + " open / -" + fr.dClose + " booked", "Seats: " + ids);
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
      const x = P + (frames.length === 1 ? (W - P * 2) / 2 : (i / denom) * (W - P * 2));
      const y = (H - P) - fill * (H - P * 2);
      return [x, y, fill];
    });
    curvePts = pts;
    for(const pct of [0, 50, 90, 100]){
      const y = (H - P) - (pct / 100) * (H - P * 2);
      els.curveSvg.appendChild(svgEl("line", {x1:P, y1:y, x2:W-P, y2:y, stroke:"#1f2937", "stroke-dasharray":pct===50||pct===90?"4 4":"none"}));
      const lbl = svgEl("text", {x:4, y:y+4, "font-size":"9", fill:"#64748b"});
      lbl.textContent = pct + "%";
      els.curveSvg.appendChild(lbl);
    }
    const dPath = pts.map((p, i)=>(i === 0 ? "M" : "L") + p[0].toFixed(1) + "," + p[1].toFixed(1)).join(" ");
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
      const rel = Math.max(0, Math.min(1, (ev.clientX - rect.left - P * (rect.width / W)) / Math.max(1, (W - P * 2) * (rect.width / W))));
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

  function tabShows(){ return activeTab === "ended" ? ENDED_SHOWS : UPCOMING_SHOWS; }

  function renderTabButtons(){
    els.tabUpcoming.textContent = "Upcoming (" + UPCOMING_SHOWS.length + ")";
    els.tabEnded.textContent = "Ended (" + ENDED_SHOWS.length + ")";
    const isEnded = activeTab === "ended";
    els.tabUpcoming.classList.toggle("active", !isEnded);
    els.tabUpcoming.setAttribute("aria-selected", String(!isEnded));
    els.tabEnded.classList.toggle("active", isEnded);
    els.tabEnded.setAttribute("aria-selected", String(isEnded));
  }

  function renderCascadingSelectors(preferredShowKey){
    renderTabButtons();
    const list = tabShows();
    const theatres = Array.from(new Set(list.map(s => s.theatre_name))).sort();
    clearEl(els.theatreSelect);
    if(theatres.length === 0){
      const opt = document.createElement("option"); opt.value = ""; opt.disabled = true;
      opt.textContent = activeTab === "ended" ? "No ended shows" : "No upcoming shows";
      els.theatreSelect.appendChild(opt);
      els.theatreSelect.disabled = true;
      clearEl(els.dateSelect); els.dateSelect.disabled = true;
      clearEl(els.showSelect); els.showSelect.disabled = true;
      return null;
    }
    els.theatreSelect.disabled = false;
    if(preferredShowKey){
      const pShow = list.find(s => s.show_key === preferredShowKey);
      if(pShow){ selTheatre = pShow.theatre_name; selDate = pShow.show_date; }
    }
    if(!theatres.includes(selTheatre)) selTheatre = theatres[0];
    for(const t of theatres){
      const opt = document.createElement("option"); opt.value = t; opt.textContent = t;
      els.theatreSelect.appendChild(opt);
    }
    els.theatreSelect.value = selTheatre;

    const byTheatre = list.filter(s => s.theatre_name === selTheatre);
    const dates = Array.from(new Set(byTheatre.map(s => s.show_date))).sort();
    clearEl(els.dateSelect);
    els.dateSelect.disabled = false;
    if(!dates.includes(selDate)) selDate = dates[0];
    for(const d of dates){
      const opt = document.createElement("option"); opt.value = d; opt.textContent = fmtShortDate(d) + " (" + d + ")";
      els.dateSelect.appendChild(opt);
    }
    els.dateSelect.value = selDate;

    const byDate = byTheatre.filter(s => s.show_date === selDate);
    clearEl(els.showSelect);
    els.showSelect.disabled = false;
    for(const s of byDate){
      const opt = document.createElement("option");
      opt.value = s.show_key;
      const sa = s.analytics || {};
      const tot = (sa.latest_open_count || 0) + (sa.latest_booked_count || 0);
      const inc = s.incomplete_data ? " • " + (s.incomplete_label || "ended, incomplete data") : "";
      opt.textContent = fmtShortTime(s.show_time) + " · " + s.format_label + " · Open " + (sa.latest_open_count || 0) + "/" + tot + inc;
      els.showSelect.appendChild(opt);
    }
    const chosen = byDate.find(s => s.show_key === preferredShowKey) || byDate[0];
    if(chosen) els.showSelect.value = chosen.show_key;
    return chosen || null;
  }

  function renderShowFlags(){
    clearEl(els.showFlags);
    if(!curShow) return;
    if(curShow.incomplete_data){
      const b = document.createElement("span");
      b.className = "badge badge-incomplete";
      b.textContent = curShow.incomplete_label || "ended, incomplete data";
      if(curShow.incomplete_reason) b.title = curShow.incomplete_reason;
      els.showFlags.appendChild(b);
    }
  }

  function renderShowsTable(){
    clearEl(els.showsThead);
    const survRows = WANTED_ROWS.slice(0, 3);
    const headers = [
      "Theatre", "Date", "Showtime", "Format", "Open/Total", "t50", "t90",
      survRows.length ? (survRows.join(" / ") + " Survival") : "Snapshots",
      "Reopens", "Score", "Notes"
    ];
    for(const h of headers){
      const th = document.createElement("th"); th.textContent = h; els.showsThead.appendChild(th);
    }
    clearEl(els.showsTbody);
    const list = tabShows();
    for(const s of list){
      const sa = s.analytics || {};
      const rs = sa.row_survival_ms || {};
      const tr = document.createElement("tr");
      tr.className = "show-row" + (curShow && s.show_key === curShow.show_key ? " selected" : "");
      const tot = (sa.latest_open_count || 0) + (sa.latest_booked_count || 0);
      const survCell = survRows.length
        ? survRows.map(rl => fmtDur(rs[rl])).join(" / ")
        : String(sa.snapshot_count || 0);
      const cols = [
        s.theatre_name,
        fmtShortDate(s.show_date),
        fmtShortTime(s.show_time),
        s.format_label,
        (sa.latest_open_count || 0) + "/" + tot,
        fmtDur(sa.t50_ms),
        fmtDur(sa.t90_ms),
        survCell,
        String(sa.total_reopens || 0),
        (sa.best_time_score ?? 0) + "/100",
        s.incomplete_data ? (s.incomplete_label || "ended, incomplete data") : "—"
      ];
      for(const val of cols){
        const td = document.createElement("td"); td.textContent = val; tr.appendChild(td);
      }
      tr.addEventListener("click", ()=>{
        selTheatre = s.theatre_name;
        selDate = s.show_date;
        renderCascadingSelectors(s.show_key);
        selectShow(s.show_key);
      });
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
      ["t90 Fill Time", fmtDur(an.t90_ms)]
    ];
    for(const rl of WANTED_ROWS.slice(0, 3)){
      items.push(["Row " + rl + " Survival", fmtDur(surv[rl])]);
    }
    items.push(["Reopens (H/C/W)", (an.hold_releases || 0) + " / " + (an.cancel_reopens || 0) + " / " + (an.block_opens || 0)]);
    items.push(["Best-Time Score", (an.best_time_score ?? 0) + "/100"]);
    for(const [k, v] of items){
      const c = document.createElement("div"); c.className = "stat";
      const ke = document.createElement("div"); ke.className = "k"; ke.textContent = k;
      const ve = document.createElement("div"); ve.className = "v"; ve.style.fontSize = "15px"; ve.textContent = String(v);
      c.appendChild(ke); c.appendChild(ve); els.trendCards.appendChild(c);
    }
    els.recLine.textContent = "Verdict: " + (an.recommendation || "—");
    renderShowFlags();
    renderShowsTable();
  }

  function setFrame(idx){
    if(!curShow) return;
    if(curShow.frames.length === 0){
      els.frameIst.textContent = "No snapshots";
      els.frameCounter.textContent = "0 / 0";
      els.frameNote.textContent = "";
      els.frameNote.classList.remove("gap-note");
      clearEl(els.seatSvg);
      renderedLayoutHash = "";
      saveViewState();
      return;
    }
    curIdx = Math.max(0, Math.min(curShow.frames.length - 1, idx));
    const fr = curShow.frames[curIdx];
    const denom = Math.max(1, curShow.frames.length - 1);
    const pct = curShow.frames.length === 1 ? 100 : (curIdx / denom) * 100;
    els.slider.max = String(curShow.frames.length - 1);
    els.slider.value = String(curIdx);
    els.progress.style.width = pct.toFixed(3) + "%";
    els.thumb.style.left = pct.toFixed(3) + "%";
    els.frameIst.textContent = fr.istFull || fr.ist;
    els.frameCounter.textContent = "Frame " + (curIdx + 1) + " / " + curShow.frames.length;
    els.frameNote.classList.remove("gap-note");
    const baseNote = fr.dotLabel
      ? (fr.dotLabel + " • +" + fr.dOpen + " open / -" + fr.dClose + " booked")
      : ("+" + fr.dOpen + " open / -" + fr.dClose + " booked");
    const prevGap = curIdx > 0 ? findGapBetween(curShow.frames[curIdx - 1].ts, fr.ts) : null;
    if(prevGap){
      els.frameNote.textContent = String(prevGap.label || "") + " • " + baseNote;
      els.frameNote.classList.add("gap-note");
    } else {
      els.frameNote.textContent = fr.pausedGapLabel ? (fr.pausedGapLabel + " • " + baseNote) : baseNote;
    }

    if(renderedLayoutHash !== fr.lh){ buildSeatGrid(fr.lh); }
    const states = decodeOcc(fr.occ, seatRects.length);
    const changedSet = new Set(fr.changedIds || []);
    for(let i = 0; i < seatRects.length; i++){
      const {el, meta, isWanted} = seatRects[i];
      const st = states[i];
      el.setAttribute("fill", STATE_COLOR[st] || STATE_COLOR[3]);
      el.dataset.stateLabel = STATE_LABEL[st] || "UNKNOWN";
      if(changedSet.has(meta.id)){
        el.classList.add("seat-changed");
      } else {
        el.classList.remove("seat-changed");
        el.setAttribute("stroke", isWanted && st === 0 ? "#86efac" : (isWanted ? "#3b82f6" : "#0f172a"));
      }
    }

    els.stOpen.textContent = String(fr.open);
    els.stBooked.textContent = String(fr.booked);
    els.stBlocked.textContent = String(fr.blocked);
    els.stDelta.textContent = "+" + fr.dOpen + " / -" + fr.dClose;

    clearEl(els.wantedBars);
    const wanted = fr.wanted || {};
    if(WANTED_ROWS.length === 0){
      const none = document.createElement("span");
      none.style.color = "var(--muted)"; none.style.fontSize = "12px";
      none.textContent = "No wanted rows configured.";
      els.wantedBars.appendChild(none);
    } else {
      for(const rl of WANTED_ROWS){
        const info = wanted[rl];
        if(!info) continue;
        const rowDiv = document.createElement("div"); rowDiv.className = "row-bar";
        const pill = document.createElement("span"); pill.className = "row-pill"; pill.textContent = rl;
        const bg = document.createElement("div"); bg.className = "bar-bg";
        const fill = document.createElement("div"); fill.className = "bar-fill";
        const ratio = info.total > 0 ? Math.round((info.open / info.total) * 100) : 0;
        fill.style.width = ratio + "%"; bg.appendChild(fill);
        const txt = document.createElement("span"); txt.style.minWidth = "72px"; txt.style.textAlign = "right";
        txt.textContent = info.open + "/" + info.total + " (r" + info.maxRun + ")";
        rowDiv.appendChild(pill); rowDiv.appendChild(bg); rowDiv.appendChild(txt);
        els.wantedBars.appendChild(rowDiv);
      }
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
    saveViewState();
  }

  function jumpEvent(dir){
    if(!curShow || curShow.frames.length === 0) return;
    stopPlay();
    let i = curIdx + dir;
    while(i >= 0 && i < curShow.frames.length){
      if(curShow.frames[i].dot){ setFrame(i); return; }
      i += dir;
    }
    setFrame(dir > 0 ? curShow.frames.length - 1 : 0);
  }

  function selectShow(showKey, restoreIdx, restoreTs){
    stopPlay();
    const list = tabShows();
    const found = list.find(s => s.show_key === showKey) || SHOWS.find(s => s.show_key === showKey) || list[0] || SHOWS[0];
    if(!found) return;
    curShow = found;
    selTheatre = found.theatre_name;
    selDate = found.show_date;
    if(els.showSelect.value !== found.show_key) els.showSelect.value = found.show_key;
    renderedLayoutHash = "";
    let startIdx = Math.max(0, found.frames.length - 1);
    if(typeof restoreTs === "number" && restoreTs > 0 && found.frames.length > 0){
      const exactIdx = found.frames.findIndex(f => f.ts === restoreTs);
      if(exactIdx >= 0) startIdx = exactIdx;
      else if(typeof restoreIdx === "number") startIdx = Math.max(0, Math.min(found.frames.length - 1, restoreIdx));
    } else if(typeof restoreIdx === "number" && found.frames.length > 0){
      startIdx = Math.max(0, Math.min(found.frames.length - 1, restoreIdx));
    }
    curIdx = startIdx;
    renderAnalytics();
    renderGapOverlay();
    renderMarkers();
    renderCurve();
    setFrame(curIdx);
  }

  function switchTab(tab){
    stopPlay();
    activeTab = tab === "ended" ? "ended" : "upcoming";
    selTheatre = "";
    selDate = "";
    const chosen = renderCascadingSelectors("");
    if(chosen){ selectShow(chosen.show_key); }
    else { curShow = null; renderShowsTable(); saveViewState(); }
  }

  function init(){
    checkStaleWarning();
    renderSplitParts();
    renderGapsPanel();
    if(els.btnRefresh){
      els.btnRefresh.addEventListener("click", ()=>{
        saveViewState();
        window.location.reload();
      });
    }
    const labelText = WANTED_ROWS.length ? ("Wanted Rows (" + WANTED_ROWS.join(" / ") + ")") : "Wanted Rows";
    if(els.wantedHeading) els.wantedHeading.textContent = labelText;
    if(els.wantedLegend) els.wantedLegend.textContent = WANTED_ROWS.length ? ("Wanted Row (" + WANTED_ROWS.join("/") + ")") : "Wanted Row";

    if(SHOWS.length === 0){
      els.empty.style.display = SPLIT_PARTS.length > 0 ? "none" : "block";
      els.body.style.display = "none";
      return;
    }
    els.empty.style.display = "none";
    els.body.style.display = "flex";

    const saved = loadViewState();
    if(saved && (saved.tab === "upcoming" || saved.tab === "ended")){
      activeTab = saved.tab;
    } else if(UPCOMING_SHOWS.length === 0 && ENDED_SHOWS.length > 0){
      activeTab = "ended";
    } else {
      activeTab = "upcoming";
    }
    if(activeTab === "upcoming" && UPCOMING_SHOWS.length === 0 && ENDED_SHOWS.length > 0) activeTab = "ended";
    if(activeTab === "ended" && ENDED_SHOWS.length === 0 && UPCOMING_SHOWS.length > 0) activeTab = "upcoming";

    const prefKey = (saved && saved.show) ? String(saved.show) : String(DATA.selected_show_key || "");
    const chosen = renderCascadingSelectors(prefKey);

    els.tabUpcoming.addEventListener("click", ()=>switchTab("upcoming"));
    els.tabEnded.addEventListener("click", ()=>switchTab("ended"));
    els.theatreSelect.addEventListener("change", ()=>{
      selTheatre = els.theatreSelect.value;
      selDate = "";
      const next = renderCascadingSelectors("");
      if(next) selectShow(next.show_key);
    });
    els.dateSelect.addEventListener("change", ()=>{
      selDate = els.dateSelect.value;
      const next = renderCascadingSelectors("");
      if(next) selectShow(next.show_key);
    });
    els.showSelect.addEventListener("change", ()=>selectShow(els.showSelect.value));
    els.slider.addEventListener("input", ()=>{ stopPlay(); setFrame(parseInt(els.slider.value, 10) || 0); });
    els.btnPlay.addEventListener("click", ()=>{ if(isPlaying) stopPlay(); else startPlay(); });
    els.btnStepBack.addEventListener("click", ()=>{ stopPlay(); setFrame(curIdx - 1); });
    els.btnStepFwd.addEventListener("click", ()=>{ stopPlay(); setFrame(curIdx + 1); });
    els.btnPrevEvent.addEventListener("click", ()=>jumpEvent(-1));
    els.btnNextEvent.addEventListener("click", ()=>jumpEvent(1));
    els.speed.addEventListener("change", ()=>{ if(isPlaying) startPlay(); });
    document.addEventListener("keydown", (ev)=>{
      if(ev.target && ["INPUT","SELECT","TEXTAREA"].includes(ev.target.tagName)) return;
      if(ev.code === "Space"){ ev.preventDefault(); if(isPlaying) stopPlay(); else startPlay(); }
      else if(ev.key === "ArrowLeft"){ stopPlay(); setFrame(curIdx - 1); }
      else if(ev.key === "ArrowRight"){ stopPlay(); setFrame(curIdx + 1); }
    });

    if(chosen){
      const restoreIdx = (saved && saved.show === chosen.show_key) ? saved.idx : undefined;
      const restoreTs = (saved && saved.show === chosen.show_key) ? saved.ts : undefined;
      selectShow(chosen.show_key, restoreIdx, restoreTs);
    }
  }
  init();
})();
"""


def render_run_page_html(payload: Mapping[str, Any]) -> str:
    """Render a self-contained offline HTML player page for one movie run (or split part)."""
    base_css = get_report_css()
    title_raw = str(payload.get("title") or "Movie Seat Timeline")
    part_label = str(payload.get("part_label") or "").strip()
    page_title = f"{title_raw} — {part_label}" if part_label else f"{title_raw} — Seat Timeline"
    status_key = _safe_filename_part(str(payload.get("status_key") or "interrupted"), fallback="interrupted", max_len=24).lower()
    status_label = str(payload.get("status_label") or "Interrupted")
    status_reason = str(payload.get("status_reason") or "").strip()
    release_label = str(payload.get("release_label") or "").strip()
    city = str(payload.get("city") or "")
    last_updated_ist = str(payload.get("last_updated_ist") or "—")
    back_href = str(payload.get("back_href") or "../index.html")
    main_run_href = str(payload.get("main_run_href") or "")
    related_runs = list(payload.get("related_runs") or ())
    wanted_rows = list(payload.get("wanted_rows") or ())
    wanted_label = f"Wanted Rows ({' / '.join(wanted_rows)})" if wanted_rows else "Wanted Rows"
    wanted_legend = f"Wanted Row ({'/'.join(wanted_rows)})" if wanted_rows else "Wanted Row"

    nav_bits: list[str] = [f'<a class="nav-link" href="{_esc(back_href)}">&#8592; Back to Index</a>']
    if main_run_href:
        nav_bits.append(f'<a class="nav-link" href="{_esc(main_run_href)}">All Parts Overview</a>')
    for rel in related_runs:
        rel_href = str(rel.get("href") or "")
        rel_text = str(rel.get("release_label") or rel.get("title") or rel.get("run_id") or "")
        if rel_href and rel_text:
            nav_bits.append(f'<a class="nav-link" href="{_esc(rel_href)}">Related: {_esc(rel_text)}</a>')

    badges_html: list[str] = [f'<span class="badge badge-{_esc(status_key)}">{_esc(status_label)}</span>']
    if release_label:
        badges_html.append(f'<span class="badge badge-release">{_esc(release_label)}</span>')
    if part_label:
        badges_html.append(f'<span class="badge badge-release">{_esc(part_label)}</span>')

    reason_html = f" &bull; Reason: {_esc(status_reason)}" if (status_reason and status_key != "archived") else ""
    safe_json = _safe_json_for_script(payload)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{REPORT_CSP_CONTENT}">
<title>{_esc(page_title)}</title>
<style>{base_css}{_EXTRA_VIEWER_CSS}</style>
</head>
<body>
<div class="wrap">
  <header class="topbar">
    <div class="brand">
      <div class="nav-row">{"".join(nav_bits)}</div>
      <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center">
        <h1>{_esc(title_raw)}</h1>
        {"".join(badges_html)}
      </div>
      <p id="subtitle">{_esc(city)} &bull; {int(payload.get("show_count") or 0)} show(s) &bull; {int(payload.get("snapshot_count") or 0)} snapshot(s) &bull; DB {_esc(payload.get("db_size_label") or "0 B")}{reason_html}</p>
      <p class="updated-meta" id="last-updated-text">Last updated: {_esc(last_updated_ist)}</p>
    </div>
    <div class="select-row">
      <button id="btn-refresh" type="button">Refresh</button>
      <div class="tab-group" role="tablist" aria-label="Show status filter">
        <button id="tab-upcoming" type="button" class="tab-btn active" role="tab" aria-selected="true">Upcoming (0)</button>
        <button id="tab-ended" type="button" class="tab-btn" role="tab" aria-selected="false">Ended (0)</button>
      </div>
    </div>
  </header>

  <div id="stale-banner" class="stale-banner" role="alert"></div>

  <section id="gaps-panel" class="gaps-panel">
    <strong>Recorded Data Gaps</strong>
    <ul id="gaps-list" class="gaps-list"></ul>
  </section>

  <section id="parts-section" class="card" style="display:none">
    <h2 style="margin:0 0 6px;font-size:15px">Split Report Parts</h2>
    <p style="margin:0;color:var(--muted);font-size:12px">This run exceeded 25 MB and was split losslessly so every snapshot is preserved.</p>
    <div id="parts-grid" class="parts-grid"></div>
  </section>

  <section id="empty-state" class="card empty" style="display:none">
    No seat snapshots recorded yet for {_esc(title_raw)}.
  </section>

  <section id="app-body" style="display:none;flex-direction:column;gap:14px">
    <div class="card">
      <div class="select-row">
        <label for="theatre-select" style="color:var(--muted);font-size:12px">Theatre:</label>
        <select id="theatre-select" aria-label="Select theatre"></select>
        <label for="date-select" style="color:var(--muted);font-size:12px">Date:</label>
        <select id="date-select" aria-label="Select date"></select>
        <label for="show-select" style="color:var(--muted);font-size:12px">Show:</label>
        <select id="show-select" aria-label="Select showtime"></select>
        <span id="show-flags"></span>
      </div>
    </div>

    <div class="card scrubber-card">
      <div class="scrubber-meta">
        <div><span class="ts-badge" id="frame-ist">—</span> <span id="frame-counter" style="color:var(--muted);font-size:12px;margin-left:6px"></span></div>
        <div id="frame-event-note" style="font-size:12px;color:#cbd5e1"></div>
      </div>
      <div class="scrubber-wrap" id="scrubber-wrap">
        <div class="scrubber-track" id="scrubber-track">
          <div class="scrubber-progress" id="scrubber-progress"></div>
          <div id="gap-layer"></div>
        </div>
        <div class="marker-layer" id="marker-layer"></div>
        <input type="range" id="timeline-slider" min="0" max="0" value="0" step="1" aria-label="Timeline scrubber">
        <div class="scrubber-thumb" id="scrubber-thumb"></div>
      </div>
      <div class="controls">
        <div class="ctrl-left">
          <button id="btn-prev-event" type="button">Prev Event</button>
          <button id="btn-step-back" type="button" aria-label="Step back one frame">&#9664; Back</button>
          <button id="btn-play" type="button" class="primary">Play</button>
          <button id="btn-step-fwd" type="button" aria-label="Step forward one frame">Next &#9654;</button>
          <button id="btn-next-event" type="button">Next Event</button>
          <select id="speed-select" aria-label="Playback speed">
            <option value="0.5">0.5x</option>
            <option value="1" selected>1x</option>
            <option value="2">2x</option>
            <option value="4">4x</option>
          </select>
        </div>
        <div class="legend">
          <span class="leg"><i style="background:var(--dot-prime)"></i><span id="wanted-legend">{_esc(wanted_legend)}</span></span>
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
        <svg id="seat-svg" role="img" aria-label="Auditorium seat map"></svg>
      </div>
      <aside class="card">
        <div class="stats-grid">
          <div class="stat"><div class="k">Open</div><div class="v" id="st-open" style="color:var(--open)">0</div></div>
          <div class="stat"><div class="k">Booked</div><div class="v" id="st-booked">0</div></div>
          <div class="stat"><div class="k">Blocked</div><div class="v" id="st-blocked" style="color:var(--muted)">0</div></div>
          <div class="stat"><div class="k">Changed Now</div><div class="v" id="st-delta" style="color:var(--accent)">0</div></div>
        </div>
        <div id="wanted-heading" style="font-size:12px;color:var(--muted);margin-bottom:6px;font-weight:600">{_esc(wanted_label)}</div>
        <div class="row-list" id="wanted-row-bars"></div>
        <div style="font-size:12px;color:var(--muted);margin:10px 0 6px;font-weight:600">Changed Seats This Frame</div>
        <div class="chips" id="changed-chips"></div>
      </aside>
    </div>

    <section class="card">
      <h2 style="margin:0 0 10px;font-size:15px">Best-Time-to-Book &amp; Show Trends — {_esc(title_raw)}</h2>
      <div class="trend-grid" id="trend-cards"></div>
      <div class="chart-wrap">
        <svg id="curve-svg" viewBox="0 0 900 150" preserveAspectRatio="none" aria-label="Occupancy fill curve"></svg>
      </div>
      <div style="margin-top:8px;font-size:12px;color:#cbd5e1" id="recommendation-line"></div>
      <div style="overflow-x:auto">
        <table id="shows-table">
          <thead><tr id="shows-thead-row"></tr></thead>
          <tbody id="shows-tbody"></tbody>
        </table>
      </div>
    </section>
  </section>
</div>
<div class="tooltip" id="tooltip" role="tooltip"></div>
<script type="application/json" id="timeline-data">{safe_json}</script>
<script>{_RUN_PAGE_JS}</script>
</body>
</html>
"""


_INDEX_PAGE_JS = r"""
(function(){
  "use strict";
  const DATA = JSON.parse(document.getElementById("index-data").textContent || "{}");
  const RUNS = Array.isArray(DATA.runs) ? DATA.runs : [];
  const STALE_MS = typeof DATA.stale_warning_ms === "number" ? DATA.stale_warning_ms : (30 * 60 * 1000);
  const BUILT_MS = Number(DATA.last_updated_ms || 0);

  const els = {
    tabLive: document.getElementById("tab-live"),
    tabArchive: document.getElementById("tab-archive"),
    search: document.getElementById("search-input"),
    grid: document.getElementById("cards-grid"),
    empty: document.getElementById("empty-state"),
    countLine: document.getElementById("count-line")
  };

  let activeTab = "live";
  let query = "";

  function clearEl(node){ while(node.firstChild){ node.removeChild(node.firstChild); } }

  function matchesQuery(run, q){
    if(!q) return true;
    const hay = [
      run.title, run.city, run.release_label, run.status_label,
      run.status_reason, run.release_dates_label,
      (run.theatres || []).join(" "),
      (run.formats || []).join(" ")
    ].join(" ").toLowerCase();
    return hay.includes(q);
  }

  function addMeta(grid, label, value){
    const box = document.createElement("div");
    const k = document.createElement("div"); k.className = "meta-k"; k.textContent = label;
    const v = document.createElement("div"); v.className = "meta-v"; v.textContent = value;
    box.appendChild(k); box.appendChild(v);
    grid.appendChild(box);
  }

  function render(){
    const liveAll = RUNS.filter(r => r.section === "live");
    const archAll = RUNS.filter(r => r.section === "archive");
    els.tabLive.textContent = "Live (" + liveAll.length + ")";
    els.tabArchive.textContent = "Archive (" + archAll.length + ")";
    const isArch = activeTab === "archive";
    els.tabLive.classList.toggle("active", !isArch);
    els.tabLive.setAttribute("aria-selected", String(!isArch));
    els.tabArchive.classList.toggle("active", isArch);
    els.tabArchive.setAttribute("aria-selected", String(isArch));

    const source = isArch ? archAll : liveAll;
    const q = query.trim().toLowerCase();
    const filtered = source.filter(r => matchesQuery(r, q));
    els.countLine.textContent = "Showing " + filtered.length + " of " + source.length + (isArch ? " archived" : " live") + " run(s)";

    clearEl(els.grid);
    if(filtered.length === 0){
      els.empty.style.display = "block";
      els.empty.textContent = source.length === 0
        ? (isArch ? "No archived runs yet." : "No live runs yet.")
        : "No runs match your search.";
      return;
    }
    els.empty.style.display = "none";

    const nowMs = Date.now();
    const globalStale = BUILT_MS > 0 && (nowMs - BUILT_MS) > STALE_MS;

    for(const r of filtered){
      const card = document.createElement("article");
      card.className = "run-card";
      card.dataset.runId = String(r.run_id || "");

      const head = document.createElement("div");
      head.className = "run-card-head";
      const leftHead = document.createElement("div");
      const titleLink = document.createElement("a");
      titleLink.className = "run-title-link";
      titleLink.href = String(r.report_href || "#");
      titleLink.textContent = String(r.title || r.run_id || "");
      leftHead.appendChild(titleLink);
      if(r.release_label){
        const rel = document.createElement("span");
        rel.className = "badge badge-release";
        rel.style.marginLeft = "6px";
        rel.textContent = String(r.release_label);
        leftHead.appendChild(rel);
      }
      const badge = document.createElement("span");
      badge.className = "badge badge-" + String(r.status_key || "interrupted");
      badge.textContent = String(r.status_label || "");
      head.appendChild(leftHead);
      head.appendChild(badge);
      card.appendChild(head);

      if(r.section === "live" && r.status_reason){
        const reason = document.createElement("div");
        reason.className = "card-reason";
        reason.textContent = "Reason: " + String(r.status_reason);
        card.appendChild(reason);
      }

      if(r.section === "live" && r.user_choice === "ACTIVE" && globalStale){
        const stale = document.createElement("div");
        stale.className = "card-stale show";
        stale.textContent = "May be interrupted — Last updated " + String(DATA.last_updated_ist || "");
        card.appendChild(stale);
      }

      const mg = document.createElement("div");
      mg.className = "meta-grid";
      addMeta(mg, "City", String(r.city || "—"));
      addMeta(mg, "Formats", (r.formats || []).length ? r.formats.join(", ") : "—");
      addMeta(mg, "Theatres", (r.theatres || []).length ? r.theatres.join(", ") : "—");
      addMeta(mg, "Release Dates", String(r.release_dates_label || "—"));
      addMeta(mg, "First Scan", String(r.first_scan_ist || "—"));
      addMeta(mg, "Last Scan", String(r.last_scan_ist || "—"));
      addMeta(mg, "Shows / Snapshots", String(r.show_count || 0) + " / " + String(r.snapshot_count || 0));
      addMeta(mg, "Database Size", String(r.db_size_label || "0 B"));
      card.appendChild(mg);

      const runHref = String(r.report_href || "");
      const rels = Array.isArray(r.related_runs) ? r.related_runs : [];
      const rlWrap = document.createElement("div");
      rlWrap.className = "rel-links";
      if(runHref){
        const openLink = document.createElement("a");
        openLink.className = "nav-link";
        openLink.href = runHref;
        openLink.textContent = "Open seat timeline \u2192";
        rlWrap.appendChild(openLink);
        card.addEventListener("click", (ev)=>{
          if(ev.target && ev.target.closest && ev.target.closest("a,button")) return;
          window.location.href = runHref;
        });
      }
      for(const rel of rels){
        const a = document.createElement("a");
        a.className = "nav-link";
        a.href = String(rel.href || "#");
        a.textContent = "Related: " + String(rel.release_label || rel.title || rel.run_id || "");
        rlWrap.appendChild(a);
      }
      if(rlWrap.childNodes.length > 0){
        card.appendChild(rlWrap);
      }

      els.grid.appendChild(card);
    }
  }

  els.tabLive.addEventListener("click", ()=>{ activeTab = "live"; render(); });
  els.tabArchive.addEventListener("click", ()=>{ activeTab = "archive"; render(); });
  els.search.addEventListener("input", ()=>{ query = els.search.value || ""; render(); });
  const btnRefresh = document.getElementById("btn-refresh");
  if(btnRefresh){ btnRefresh.addEventListener("click", ()=>window.location.reload()); }

  const liveCount = RUNS.filter(r => r.section === "live").length;
  const archCount = RUNS.filter(r => r.section === "archive").length;
  if(liveCount === 0 && archCount > 0) activeTab = "archive";
  render();
})();
"""


def render_index_html(
    summaries: Sequence[Mapping[str, Any]],
    *,
    now_ms: int | None = None,
) -> str:
    """Render the summary-only offline ``index.html`` dashboard."""
    ref_ms = _now_ms() if now_ms is None else int(now_ms)
    last_updated_ist = format_ist_full_ms(ref_ms)
    base_css = get_report_css()
    payload = {
        "last_updated_ms": ref_ms,
        "last_updated_ist": last_updated_ist,
        "stale_warning_ms": STALE_WARNING_MS,
        "runs": list(summaries),
    }
    safe_json = _safe_json_for_script(payload)
    live_count = sum(1 for s in summaries if s.get("section") == "live")
    arch_count = sum(1 for s in summaries if s.get("section") == "archive")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{REPORT_CSP_CONTENT}">
<title>Multi-Movie Seat Tracker Index</title>
<style>{base_css}{_EXTRA_VIEWER_CSS}</style>
</head>
<body>
<div class="wrap">
  <header class="topbar">
    <div class="brand">
      <h1>Multi-Movie Seat Tracker</h1>
      <p id="count-line">{len(summaries)} run(s) tracked offline</p>
      <p class="updated-meta" id="last-updated-text">Last updated: {_esc(last_updated_ist)}</p>
    </div>
    <div class="select-row">
      <input id="search-input" class="search-input" type="search" placeholder="Search title, city, theatre, format, release, status..." aria-label="Search tracked runs">
      <button id="btn-refresh" type="button">Refresh</button>
      <div class="tab-group" role="tablist" aria-label="Run section tabs">
        <button id="tab-live" type="button" class="tab-btn active" role="tab" aria-selected="true">Live ({live_count})</button>
        <button id="tab-archive" type="button" class="tab-btn" role="tab" aria-selected="false">Archive ({arch_count})</button>
      </div>
    </div>
  </header>

  <section id="empty-state" class="card empty" style="display:none">No runs tracked yet.</section>
  <main id="cards-grid" class="cards-grid"></main>
</div>
<script type="application/json" id="index-data">{safe_json}</script>
<script>{_INDEX_PAGE_JS}</script>
</body>
</html>
"""


def _write_run_payload_with_split(
    payload: Mapping[str, Any],
    output_path: Path,
    *,
    run_id: str,
    max_run_page_bytes: int = MAX_RUN_PAGE_BYTES,
) -> tuple[Path, tuple[Path, ...], int]:
    """Write ``output_path`` directly, or split by theatre/month if it exceeds ``max_run_page_bytes``."""
    safe_run_id = _safe_filename_part(run_id, fallback="run", max_len=128)
    out_dir = output_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    main_filename = output_path.name
    main_target = _resolve_within(out_dir, main_filename)

    full_html = render_run_page_html(payload)
    full_bytes = len(full_html.encode("utf-8"))
    if full_bytes <= max_run_page_bytes or not payload.get("shows"):
        _atomic_write_text(main_target, full_html)
        _cleanup_stale_parts(out_dir, safe_run_id, keep=set())
        return main_target, (), full_bytes

    # Group shows losslessly by theatre first, then by month if a single theatre exceeds max bytes.
    by_theatre: dict[str, list[dict[str, Any]]] = {}
    for show in payload["shows"]:
        t_name = str(show.get("theatre_name") or "Unknown Theatre")
        by_theatre.setdefault(t_name, []).append(show)

    part_specs: list[tuple[str, str, list[dict[str, Any]]]] = []
    for t_name in sorted(by_theatre):
        t_shows = by_theatre[t_name]
        t_payload = _subset_payload(
            payload,
            t_shows,
            part_label=t_name,
            main_run_href=main_filename,
        )
        t_html = render_run_page_html(t_payload)
        if len(t_html.encode("utf-8")) <= max_run_page_bytes:
            part_specs.append((t_name, t_name, t_shows))
            continue

        by_month: dict[str, list[dict[str, Any]]] = {}
        for show in t_shows:
            d_str = str(show.get("show_date") or "")
            m_key = d_str[:7] if _MONTH_KEY_RE.match(d_str) else "unknown"
            by_month.setdefault(m_key, []).append(show)
        for m_key in sorted(by_month):
            m_label = _format_month_from_iso(m_key) or m_key
            part_specs.append((f"{t_name}_{m_key}", f"{t_name} ({m_label})", by_month[m_key]))

    used_slugs: set[str] = set()
    written_parts: list[Path] = []
    parts_meta: list[dict[str, Any]] = []
    total_bytes = 0
    keep_names: set[str] = set()

    for raw_slug, label, slice_shows in part_specs:
        base_slug = _safe_filename_part(raw_slug, fallback="part", max_len=60)
        slug = base_slug
        counter = 2
        while slug in used_slugs:
            suffix = f"_{counter}"
            slug = f"{base_slug[: max(1, 60 - len(suffix))]}{suffix}"
            counter += 1
        used_slugs.add(slug)

        part_filename = f"{safe_run_id}_part_{slug}.html"
        part_path = _resolve_within(out_dir, part_filename)
        part_payload = _subset_payload(
            payload,
            slice_shows,
            part_label=label,
            main_run_href=main_filename,
        )
        part_html = render_run_page_html(part_payload)
        part_size = len(part_html.encode("utf-8"))
        _atomic_write_text(part_path, part_html)
        written_parts.append(part_path)
        keep_names.add(part_filename)
        total_bytes += part_size
        parts_meta.append(
            {
                "filename": part_filename,
                "href": part_filename,
                "label": label,
                "show_count": len(slice_shows),
                "snapshot_count": sum(len(s.get("frames", ())) for s in slice_shows),
                "size_bytes": part_size,
                "size_label": format_bytes(part_size),
            }
        )

    overview_payload = dict(payload)
    overview_payload["shows"] = []
    overview_payload["layouts"] = {}
    overview_payload["selected_show_key"] = ""
    overview_payload["split_parts"] = parts_meta
    overview_html = render_run_page_html(overview_payload)
    overview_size = len(overview_html.encode("utf-8"))
    _atomic_write_text(main_target, overview_html)
    _cleanup_stale_parts(out_dir, safe_run_id, keep=keep_names)
    return main_target, tuple(written_parts), total_bytes + overview_size


def _cleanup_stale_parts(out_dir: Path, safe_run_id: str, *, keep: set[str]) -> None:
    prefix = f"{safe_run_id}_part_"
    try:
        for entry in out_dir.iterdir():
            if (
                entry.is_file()
                and entry.name.startswith(prefix)
                and entry.name.endswith(".html")
                and entry.name not in keep
            ):
                entry.unlink(missing_ok=True)
    except OSError as exc:
        logger.debug("[VIEWER] Could not clean stale split parts for %s: %s", safe_run_id, exc)


def build_archive_report(
    run: RunRecord,
    db_path: Path,
    target_report: Path,
    *,
    catalog: RunCatalog | None = None,
    watchlist_entry: WatchlistEntry | None = None,
    wanted_rows: Sequence[str] | None = None,
    max_run_page_bytes: int = MAX_RUN_PAGE_BYTES,
    now_ms: int | None = None,
    release_label: str = "",
    related_runs: Sequence[Mapping[str, Any]] = (),
) -> Path:
    """Standalone ``RunCatalog.archive_run(..., report_builder=...)`` callback."""
    # Archive phase 5 runs just before user_choice flips to ARCHIVED in SQLite;
    # render the final snapshot with Archived status so it never shows stale/live warnings.
    effective_run = RunRecord(
        **{
            **run.__dict__,
            "db_path": Path(db_path),
            "user_choice": USER_CHOICE_ARCHIVED,
        }
    )
    eff_wanted = wanted_rows if wanted_rows is not None else (watchlist_entry.wanted_rows if watchlist_entry else ())
    gaps = catalog.list_gaps(run.run_id) if catalog is not None else []
    flags = {f["show_key"]: f for f in catalog.get_show_flags(run.run_id)} if catalog is not None else {}
    payload = read_run_detail_payload(
        effective_run,
        wanted_rows=eff_wanted,
        gaps=gaps,
        show_flags=flags,
        release_label=release_label,
        related_runs=related_runs,
        now_ms=now_ms,
        back_href="../index.html",
    )
    main_path, _parts, _size = _write_run_payload_with_split(
        payload,
        Path(target_report),
        run_id=run.run_id,
        max_run_page_bytes=max_run_page_bytes,
    )
    return main_path


class MultiViewer:
    """Incremental, throttled, atomic offline HTML generator for a ``RunCatalog``."""

    def __init__(
        self,
        catalog: RunCatalog,
        *,
        report_dir: str | Path = DEFAULT_REPORT_DIR,
        watchlist: Sequence[WatchlistEntry] | Mapping[str, WatchlistEntry] | None = None,
        max_run_page_bytes: int = MAX_RUN_PAGE_BYTES,
        rebuild_min_interval_ms: int = REBUILD_MIN_INTERVAL_MS,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self.catalog = catalog
        self.report_dir = Path(report_dir)
        self.runs_dir = self.report_dir / RUNS_SUBDIR
        self.max_run_page_bytes = max(1, int(max_run_page_bytes))
        self.rebuild_min_interval_ms = max(0, int(rebuild_min_interval_ms))
        self._clock_ms = clock_ms or _now_ms

        self.set_watchlist(watchlist)

        self._state_path = self.report_dir / _VIEWER_STATE_FILENAME
        self._run_state: dict[str, dict[str, Any]] = {}
        self._index_sig: str = ""
        self._load_state()

    def set_watchlist(
        self, watchlist: Sequence[WatchlistEntry] | Mapping[str, WatchlistEntry] | None
    ) -> None:
        """Use a new set of watchlist entries for the next rebuild."""
        if isinstance(watchlist, Mapping):
            self.watchlist_by_run: dict[str, WatchlistEntry] = dict(watchlist)
        else:
            self.watchlist_by_run = {e.run_id: e for e in watchlist or ()}

    def _load_state(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(raw, Mapping):
                runs = raw.get("runs")
                if isinstance(runs, Mapping):
                    self._run_state = {str(k): dict(v) for k, v in runs.items() if isinstance(v, Mapping)}
                self._index_sig = str(raw.get("index_sig") or "")
        except (OSError, json.JSONDecodeError) as exc:
            logger.debug("[VIEWER] Ignoring unreadable viewer state %s: %s", self._state_path, exc)

    def _save_state(self) -> None:
        payload = {"runs": self._run_state, "index_sig": self._index_sig}
        try:
            _atomic_write_text(self._state_path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
        except OSError as exc:
            logger.warning("[VIEWER] Could not persist viewer state %s: %s", self._state_path, exc)

    def index_path(self) -> Path:
        return self.report_dir / "index.html"

    def run_page_path(self, run_id: str) -> Path:
        safe_id = _safe_filename_part(run_id, fallback="run", max_len=128)
        return _resolve_within(self.runs_dir, f"{safe_id}.html")

    def _wanted_rows_for(self, run_id: str) -> tuple[str, ...]:
        entry = self.watchlist_by_run.get(run_id)
        if entry is None:
            return ()
        return _normalize_wanted_rows(entry.wanted_rows)

    def _gather_catalog_context(
        self,
        *,
        now_ms: int,
    ) -> tuple[
        list[RunRecord],
        dict[str, dict[str, Any]],
        dict[str, str],
        dict[str, list[dict[str, str]]],
        list[dict[str, Any]],
    ]:
        runs = self.catalog.list_runs()
        stats_by_id = {r.run_id: _read_run_quick_stats(r.db_path) for r in runs}
        release_labels = _compute_release_labels(runs, stats_by_id)
        related_index = _collect_related_map(self.catalog, runs, release_labels, href_prefix=f"{RUNS_SUBDIR}/")
        summaries = [
            read_run_summary(
                r,
                stats=stats_by_id[r.run_id],
                release_label=release_labels.get(r.run_id, ""),
                related_runs=related_index.get(r.run_id, ()),
                now_ms=now_ms,
            )
            for r in runs
        ]
        return runs, stats_by_id, release_labels, related_index, summaries

    def build_run_page(
        self,
        run_id: str,
        *,
        force: bool = False,
        include_archived: bool = False,
        now_ms: int | None = None,
        _ctx: tuple[list[RunRecord], dict[str, dict[str, Any]], dict[str, str]] | None = None,
    ) -> RunPageBuildResult:
        """Build (or skip) a single run's HTML page(s) atomically with throttling."""
        ref_ms = self._clock_ms() if now_ms is None else int(now_ms)
        if _ctx is not None:
            runs, stats_by_id, release_labels = _ctx
            run = next((r for r in runs if r.run_id == run_id), None)
        else:
            runs = self.catalog.list_runs()
            run = next((r for r in runs if r.run_id == run_id), None)
            stats_by_id = {r.run_id: _read_run_quick_stats(r.db_path) for r in runs}
            release_labels = _compute_release_labels(runs, stats_by_id)

        if run is None:
            raise KeyError(f"Unknown run_id: {run_id!r}")

        target_path = self.run_page_path(run.run_id)
        if run.user_choice == USER_CHOICE_ARCHIVED and not (force or include_archived):
            return RunPageBuildResult(
                run_id=run.run_id,
                status="skipped_archived",
                main_path=target_path if target_path.exists() else None,
                reason="archived_run_skipped",
            )

        related_run_links = _collect_related_map(self.catalog, runs, release_labels, href_prefix="").get(run.run_id, [])
        wanted_rows = self._wanted_rows_for(run.run_id)
        gaps = self.catalog.list_gaps(run.run_id)
        show_flags = {f["show_key"]: f for f in self.catalog.get_show_flags(run.run_id)}
        stats = stats_by_id[run.run_id]
        release_label = release_labels.get(run.run_id, "")
        sig = _run_signature(
            run,
            stats,
            wanted_rows=wanted_rows,
            gaps=gaps,
            show_flags=show_flags,
            release_label=release_label,
            related_runs=related_run_links,
        )

        prev = self._run_state.get(run.run_id) or {}
        if not force and target_path.is_file():
            if prev.get("signature") == sig:
                return RunPageBuildResult(
                    run_id=run.run_id,
                    status="skipped_unchanged",
                    main_path=target_path,
                    reason="unchanged",
                )
            last_ms = int(prev.get("last_rebuild_ms") or 0)
            if last_ms > 0 and (ref_ms - last_ms) < self.rebuild_min_interval_ms:
                return RunPageBuildResult(
                    run_id=run.run_id,
                    status="skipped_throttled",
                    main_path=target_path,
                    reason=f"throttled_wait_{self.rebuild_min_interval_ms - (ref_ms - last_ms)}ms",
                )

        payload = read_run_detail_payload(
            run,
            wanted_rows=wanted_rows,
            gaps=gaps,
            show_flags=show_flags,
            release_label=release_label,
            related_runs=related_run_links,
            db_size_bytes=int(stats.get("db_size_bytes") or 0),
            now_ms=ref_ms,
            back_href="../index.html",
        )
        main_path, part_paths, total_bytes = _write_run_payload_with_split(
            payload,
            target_path,
            run_id=run.run_id,
            max_run_page_bytes=self.max_run_page_bytes,
        )
        self._run_state[run.run_id] = {
            "signature": sig,
            "last_rebuild_ms": ref_ms,
        }
        self._save_state()
        return RunPageBuildResult(
            run_id=run.run_id,
            status="built",
            main_path=main_path,
            part_paths=part_paths,
            byte_size=total_bytes,
        )

    def build_index(
        self,
        *,
        force: bool = False,
        now_ms: int | None = None,
        _summaries: Sequence[Mapping[str, Any]] | None = None,
    ) -> IndexBuildResult:
        """Build (or skip if unchanged) the summary-only ``index.html`` atomically."""
        ref_ms = self._clock_ms() if now_ms is None else int(now_ms)
        if _summaries is not None:
            summaries = list(_summaries)
        else:
            _, _, _, _, summaries = self._gather_catalog_context(now_ms=ref_ms)

        combined_sig = hashlib.sha256(
            json.dumps([_summary_signature(s) for s in summaries], separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        target = self.index_path()
        if not force and target.is_file() and self._index_sig == combined_sig:
            return IndexBuildResult(
                status="skipped_unchanged",
                path=target,
                run_count=len(summaries),
                reason="unchanged",
            )

        html_doc = render_index_html(summaries, now_ms=ref_ms)
        _atomic_write_text(target, html_doc)
        self._index_sig = combined_sig
        self._save_state()
        return IndexBuildResult(
            status="built",
            path=target,
            run_count=len(summaries),
            byte_size=len(html_doc.encode("utf-8")),
        )

    def rebuild_changed(
        self,
        *,
        force: bool = False,
        include_archived: bool = False,
        run_ids: Iterable[str] | None = None,
        now_ms: int | None = None,
    ) -> RebuildReport:
        """Selectively rebuild changed run pages (throttled) and ``index.html``."""
        ref_ms = self._clock_ms() if now_ms is None else int(now_ms)
        runs, stats_by_id, release_labels, _rel, summaries = self._gather_catalog_context(now_ms=ref_ms)
        report = RebuildReport()
        wanted_set = set(run_ids) if run_ids is not None else None
        ctx = (runs, stats_by_id, release_labels)

        for run in runs:
            if wanted_set is not None and run.run_id not in wanted_set:
                continue
            report.runs[run.run_id] = self.build_run_page(
                run.run_id,
                force=force,
                include_archived=include_archived,
                now_ms=ref_ms,
                _ctx=ctx,
            )

        report.index = self.build_index(force=force, now_ms=ref_ms, _summaries=summaries)
        return report

    def safe_rebuild_after_sweep(
        self,
        *,
        force: bool = False,
        include_archived: bool = False,
        run_ids: Iterable[str] | None = None,
        now_ms: int | None = None,
    ) -> RebuildReport:
        """Safe sweep hook: logs and returns viewer errors without EVER raising."""
        ref_ms = self._clock_ms() if now_ms is None else int(now_ms)
        report = RebuildReport()
        try:
            runs, stats_by_id, release_labels, _rel, summaries = self._gather_catalog_context(now_ms=ref_ms)
        except Exception as exc:  # noqa: BLE001
            msg = f"catalog_context_failed: {type(exc).__name__}: {exc}"
            logger.warning("[VIEWER] %s", msg)
            report.errors.append(msg)
            return report

        wanted_set = set(run_ids) if run_ids is not None else None
        ctx = (runs, stats_by_id, release_labels)
        for run in runs:
            if wanted_set is not None and run.run_id not in wanted_set:
                continue
            try:
                report.runs[run.run_id] = self.build_run_page(
                    run.run_id,
                    force=force,
                    include_archived=include_archived,
                    now_ms=ref_ms,
                    _ctx=ctx,
                )
            except Exception as exc:  # noqa: BLE001
                msg = f"run_page_failed[{run.run_id}]: {type(exc).__name__}: {exc}"
                logger.warning("[VIEWER] %s", msg)
                report.errors.append(msg)
                report.runs[run.run_id] = RunPageBuildResult(
                    run_id=run.run_id,
                    status="error",
                    reason=msg,
                )

        try:
            report.index = self.build_index(force=force, now_ms=ref_ms, _summaries=summaries)
        except Exception as exc:  # noqa: BLE001
            msg = f"index_failed: {type(exc).__name__}: {exc}"
            logger.warning("[VIEWER] %s", msg)
            report.errors.append(msg)
            report.index = IndexBuildResult(status="error", reason=msg)
        return report

    def archive_report_builder(self, run: RunRecord, db_path: Path, _target_report: Path) -> Path:
        """Callback compatible with ``RunCatalog.archive_run(..., report_builder=...)``."""
        ref_ms = self._clock_ms()
        runs = self.catalog.list_runs()
        stats_by_id = {r.run_id: _read_run_quick_stats(r.db_path) for r in runs}
        release_labels = _compute_release_labels(runs, stats_by_id)
        related_run_links = _collect_related_map(
            self.catalog, runs, release_labels, href_prefix=""
        ).get(run.run_id, [])
        wanted_rows = self._wanted_rows_for(run.run_id)
        gaps = self.catalog.list_gaps(run.run_id)
        show_flags = {f["show_key"]: f for f in self.catalog.get_show_flags(run.run_id)}
        release_label = release_labels.get(run.run_id, "")
        target_path = self.run_page_path(run.run_id)

        archived_view = RunRecord(
            **{
                **run.__dict__,
                "db_path": Path(db_path),
                "user_choice": USER_CHOICE_ARCHIVED,
            }
        )
        main_path = build_archive_report(
            run,
            db_path,
            target_path,
            catalog=self.catalog,
            wanted_rows=wanted_rows,
            max_run_page_bytes=self.max_run_page_bytes,
            now_ms=ref_ms,
            release_label=release_label,
            related_runs=related_run_links,
        )
        sig = _run_signature(
            archived_view,
            stats_by_id.get(run.run_id, _read_run_quick_stats(Path(db_path))),
            wanted_rows=wanted_rows,
            gaps=gaps,
            show_flags=show_flags,
            release_label=release_label,
            related_runs=related_run_links,
        )
        self._run_state[run.run_id] = {
            "signature": sig,
            "last_rebuild_ms": ref_ms,
        }
        self._save_state()
        return main_path
