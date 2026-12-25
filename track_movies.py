"""Interactive launcher, shared lock, and backoff supervisor for the multi-movie seat tracker.

Read-only invariants:
- Never selects a seat, clicks Proceed, books, pays, or bypasses a CAPTCHA.
- Uses a separate Firefox profile folder (``ff_profile_multi``) from the single-movie bot.
- Shares the exact exclusive lock file ``logs/seat_tracker.lock`` with ``start_seat_tracker.bat``.
- Enforces persistent rolling 1h page-load budgets in ``logs/multi/catalog.db``.
"""

from __future__ import annotations

import _thread
import argparse
import asyncio
import contextlib
import dataclasses
from collections.abc import Callable, Mapping, Sequence
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import webbrowser

from src.app_server import load_app_options
from src.app_window import LIGHT_PREFS
from src.connections import AlertSettings
from src.config import BotConfig, is_district_https_url, load_config
from src.district_bot import (
    _EXTRACT_DATES_JS,
    _EXTRACT_SESSIONS_JS,
    _get_primary_page,
    _launch_firefox_context,
)
from src.multi_sweep import (
    MULTI_FIREFOX_PROFILE_DIR,
    MultiStepResult,
    MultiSweepRunner,
    DateGotoGate,
    _effective_caps,
    page_load_wait_ms,
    read_all_show_listings,
)
from src.multi_sweep import matches_watchlist_entry
from src.multi_viewer import DEFAULT_REPORT_DIR, MultiViewer
from src.picker_server import PickerService, run_picker
from src.pattern_tracker import (
    IST,
    _CaptchaBlockError,
    _check_page_block_or_transient,
    _dedupe_format_label,
)
from src.run_catalog import (
    DEFAULT_CATALOG_PATH,
    DEFAULT_MULTI_DIR,
    HEALTH_BLOCKED,
    RunCatalog,
    RunCatalogError,
    RunRecord,
    USER_CHOICE_ACTIVE,
    USER_CHOICE_ARCHIVED,
    USER_CHOICE_PAUSED,
)
from src.scan_planner import (
    MAX_SEAT_READS_PER_HOUR,
    MAX_TOTAL_PAGE_LOADS_PER_HOUR,
    PlannedShow,
    SCAN_MODES,
    ScanModeSpec,
    ScanPlan,
    plan_scans,
    resolve_scan_mode,
)
from src.seat_timeline import SeatTimelineStore, _parse_show_start_ms, _read_seat_map_readonly, is_show_past
from src.watchlist import (
    ALLOWED_ALERT_STYLES,
    DEFAULT_WATCHLIST_PATH,
    FollowRule,
    ParsedMovieLink,
    WatchlistEntry,
    WatchlistError,
    WatchlistWatcher,
    build_watchlist_entry,
    load_watchlist,
    parse_movie_link,
    save_watchlist,
    WatchlistLockError,
    watchlist_lock,
)


ALERT_SETTINGS_PATH = Path("logs") / "alerts.vault"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BLOCKED = 2
EXIT_LOCKED = 3
EXIT_SIGINT = 130
NO_RESTART_EXIT_CODES = frozenset({EXIT_OK, EXIT_BLOCKED, EXIT_LOCKED, EXIT_SIGINT})

DEFAULT_LOCK_PATH = Path("logs") / "seat_tracker.lock"
DEFAULT_SETTINGS_PATH = DEFAULT_MULTI_DIR / "settings.json"
DEFAULT_MODE_SLUG = "balanced"
SETTINGS_SCHEMA_VERSION = 1

BACKOFF_INITIAL_SECONDS = 15
BACKOFF_MAX_SECONDS = 120
STABLE_RUN_RESET_SECONDS = 300

PLAN_DISCLAIMER = "District does not publish its limits, so a block is still possible."
WINDOW_CLOSE_NOTE = (
    "Note: Closing this window only interrupts scanning; runs stay in Live "
    "and can resume with a gap recorded."
)

_DEFAULT_TIME_RANGE = {"start": "09:00", "end": "23:59"}
_DEFAULT_WANTED_ROWS = ("E", "F", "G", "H", "I", "J")
_DEFAULT_SEAT_RANGE = {"min": 1, "max": 30}
_DEFAULT_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_DEFAULT_ALERT_STYLE = "silent"

_DATE_RANGE_RE = re.compile(r"^(\d{1,2})\s*-\s*(\d{1,2})$")
_TIME_RANGE_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)\s*-\s*([01]\d|2[0-3]):([0-5]\d)$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_WEEKDAY_INPUT_MAP: dict[str, str] = {
    "mon": "Mon",
    "monday": "Mon",
    "tue": "Tue",
    "tues": "Tue",
    "tuesday": "Tue",
    "wed": "Wed",
    "wednesday": "Wed",
    "thu": "Thu",
    "thur": "Thu",
    "thurs": "Thu",
    "thursday": "Thu",
    "fri": "Fri",
    "friday": "Fri",
    "sat": "Sat",
    "saturday": "Sat",
    "sun": "Sun",
    "sunday": "Sun",
}

_ALERT_STYLE_CHOICES = ("off", "silent", "ring")

InputFn = Callable[[str], str]
PrintFn = Callable[[str], None]
OpenFn = Callable[[str], Any]
PageLoaderFn = Callable[[ParsedMovieLink, int], "MoviePageInfo | Mapping[str, Any]"]
ShowsProviderFn = Callable[[Sequence[RunRecord], Sequence[WatchlistEntry], int], list[PlannedShow]]
SweepWorkerFn = Callable[[], int]


@dataclass(frozen=True)
class MoviePageInfo:
    """Read-only movie discovery summary returned by a single counted movie-page load."""

    title: str
    theatres: tuple[str, ...]
    formats: tuple[str, ...]
    dates: tuple[str, ...] = ()
    shows: tuple[dict[str, Any], ...] = ()
    listing: Any = None  # the MovieListing to save, when read from a real page


@dataclass(frozen=True)
class TrackerPaths:
    """Grouped filesystem paths so CLI and tests share identical wiring."""

    multi_dir: Path = DEFAULT_MULTI_DIR
    watchlist_path: Path = DEFAULT_WATCHLIST_PATH
    catalog_path: Path = DEFAULT_CATALOG_PATH
    report_dir: Path = DEFAULT_REPORT_DIR
    settings_path: Path = DEFAULT_SETTINGS_PATH
    lock_path: Path = DEFAULT_LOCK_PATH

    @classmethod
    def under(cls, base_dir: Path) -> TrackerPaths:
        logs = base_dir / "logs"
        multi = logs / "multi"
        return cls(
            multi_dir=multi,
            watchlist_path=multi / "watchlist.json",
            catalog_path=multi / "catalog.db",
            report_dir=multi / "report",
            settings_path=multi / "settings.json",
            lock_path=logs / "seat_tracker.lock",
        )


# ---------------------------------------------------------------------------
# Shared single-instance exclusive lock (matches start_seat_tracker.bat)
# ---------------------------------------------------------------------------

class ExclusiveFileLock:
    """Cross-platform non-blocking exclusive lock compatible with .NET FileShare.None."""

    def __init__(self, path: str | Path = DEFAULT_LOCK_PATH) -> None:
        self.path = Path(path)
        self._handle: int | None = None
        self._file_obj: Any = None
        self.held = False

    def acquire(self) -> bool:
        """Attempt to acquire the lock without blocking. Returns True on success."""
        if self.held:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            return self._acquire_windows()
        return self._acquire_posix()

    def _acquire_windows(self) -> bool:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.CreateFileW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        kernel32.CreateFileW.restype = ctypes.c_void_p

        generic_read = 0x80000000
        generic_write = 0x40000000
        open_always = 4
        file_attribute_normal = 0x80
        invalid_handle = ctypes.c_void_p(-1).value

        handle = kernel32.CreateFileW(
            str(self.path.resolve()),
            generic_read | generic_write,
            0,  # dwShareMode = 0 == System.IO.FileShare.None
            None,
            open_always,
            file_attribute_normal,
            None,
        )
        if handle is None or handle == invalid_handle or handle == 0:
            return False

        self._handle = int(handle)
        self.held = True
        try:
            payload = str(os.getpid()).encode("utf-8")
            written = ctypes.c_uint32(0)
            kernel32.SetFilePointer.argtypes = [
                ctypes.c_void_p,
                ctypes.c_long,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            kernel32.SetFilePointer.restype = ctypes.c_uint32
            kernel32.SetEndOfFile.argtypes = [ctypes.c_void_p]
            kernel32.SetEndOfFile.restype = ctypes.c_int
            kernel32.WriteFile.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.c_void_p,
            ]
            kernel32.WriteFile.restype = ctypes.c_int
            kernel32.FlushFileBuffers.argtypes = [ctypes.c_void_p]
            kernel32.FlushFileBuffers.restype = ctypes.c_int

            kernel32.SetFilePointer(ctypes.c_void_p(self._handle), 0, None, 0)
            kernel32.SetEndOfFile(ctypes.c_void_p(self._handle))
            kernel32.WriteFile(
                ctypes.c_void_p(self._handle),
                payload,
                len(payload),
                ctypes.byref(written),
                None,
            )
            kernel32.FlushFileBuffers(ctypes.c_void_p(self._handle))
        except Exception:  # noqa: BLE001
            pass
        return True

    def _acquire_posix(self) -> bool:
        import fcntl  # noqa: PLC0415

        fh = open(self.path, "a+b")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(str(os.getpid()).encode("utf-8"))
            fh.flush()
        except OSError:
            pass
        self._file_obj = fh
        self.held = True
        return True

    def release(self) -> None:
        """Release the lock cleanly if currently held."""
        if not self.held:
            return
        if sys.platform == "win32":
            handle = self._handle
            self._handle = None
            if handle is not None:
                try:
                    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                    kernel32.CloseHandle.restype = ctypes.c_int
                    kernel32.CloseHandle(ctypes.c_void_p(handle))
                except Exception:  # noqa: BLE001
                    pass
        else:
            fh = self._file_obj
            self._file_obj = None
            if fh is not None:
                try:
                    import fcntl  # noqa: PLC0415

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    fh.close()
                except OSError:
                    pass
        self.held = False

    def __enter__(self) -> ExclusiveFileLock:
        if not self.acquire():
            raise RuntimeError(f"Another tracker is already running (lock held: {self.path}).")
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


# ---------------------------------------------------------------------------
# Settings persistence (atomic JSON write)
# ---------------------------------------------------------------------------

def _atomic_write_json(target_path: Path, payload: Mapping[str, Any]) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target_path.parent),
            prefix=".settings_",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(raw)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, target_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def load_settings(path: str | Path = DEFAULT_SETTINGS_PATH) -> dict[str, Any]:
    """Load persisted launcher settings, defaulting safely to Balanced mode."""
    target = Path(path)
    if not target.is_file():
        return {"version": SETTINGS_SCHEMA_VERSION, "mode": DEFAULT_MODE_SLUG}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, Mapping):
            mode_spec = resolve_scan_mode(str(raw.get("mode") or DEFAULT_MODE_SLUG))
            return {"version": SETTINGS_SCHEMA_VERSION, "mode": mode_spec.slug}
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return {"version": SETTINGS_SCHEMA_VERSION, "mode": DEFAULT_MODE_SLUG}


def save_settings(mode: str | ScanModeSpec, path: str | Path = DEFAULT_SETTINGS_PATH) -> ScanModeSpec:
    """Validate and atomically persist the chosen scan mode."""
    spec = resolve_scan_mode(mode)
    _atomic_write_json(
        Path(path),
        {"version": SETTINGS_SCHEMA_VERSION, "mode": spec.slug},
    )
    return spec


# ---------------------------------------------------------------------------
# Formatting & input parsing helpers
# ---------------------------------------------------------------------------

def _now_ms() -> int:
    return int(time.time() * 1000)


def _format_ts(epoch_ms: int | None) -> str:
    if epoch_ms is None:
        return "—"
    dt = datetime.fromtimestamp(int(epoch_ms) / 1000.0, tz=timezone.utc).astimezone(IST)
    return dt.strftime("%Y-%m-%d %H:%M IST")


def _coerce_page_info(raw: MoviePageInfo | Mapping[str, Any], fallback_title: str) -> MoviePageInfo:
    if isinstance(raw, MoviePageInfo):
        return raw
    title = str(raw.get("title") or fallback_title).strip() or fallback_title
    theatres = tuple(dict.fromkeys(str(t).strip() for t in (raw.get("theatres") or ()) if str(t).strip()))
    formats = tuple(dict.fromkeys(str(f).strip() for f in (raw.get("formats") or ()) if str(f).strip()))
    dates = tuple(dict.fromkeys(str(d).strip() for d in (raw.get("dates") or ()) if str(d).strip()))
    shows = tuple(dict(s) for s in (raw.get("shows") or ()) if isinstance(s, Mapping))
    return MoviePageInfo(title=title, theatres=theatres, formats=formats, dates=dates, shows=shows)


def _parse_number_selection(
    raw: str,
    options: Sequence[str],
    *,
    default_indices: Sequence[int] | None = None,
) -> list[str]:
    text = raw.strip()
    if not text:
        if default_indices is not None:
            return [options[i] for i in default_indices if 0 <= i < len(options)]
        return list(options)
    if text.lower() in {"all", "*"}:
        return list(options)

    tokens = [tok.strip() for tok in re.split(r"[,;\s]+", text) if tok.strip()]
    chosen: list[str] = []
    seen: set[int] = set()
    for tok in tokens:
        if not tok.isdigit():
            raise ValueError(f"Expected number(s) from 1 to {len(options)}, got {tok!r}.")
        idx = int(tok) - 1
        if idx < 0 or idx >= len(options):
            raise ValueError(f"Number {tok} is out of range (1..{len(options)}).")
        if idx not in seen:
            seen.add(idx)
            chosen.append(options[idx])
    if not chosen:
        raise ValueError("Select at least one option.")
    return chosen


def _parse_days_input(
    raw: str,
    *,
    default_dates: Sequence[str] = (),
    default_weekdays: Sequence[str] = _DEFAULT_WEEKDAYS,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    text = raw.strip()
    if not text:
        if default_dates:
            return (tuple(default_dates), ())
        return ((), tuple(default_weekdays))

    dates: list[str] = []
    weekdays: list[str] = []
    for tok in re.split(r"[,;]+", text):
        cleaned = tok.strip()
        if not cleaned:
            continue
        if _ISO_DATE_RE.match(cleaned):
            if cleaned not in dates:
                dates.append(cleaned)
        else:
            canonical = _WEEKDAY_INPUT_MAP.get(cleaned.lower())
            if canonical is None:
                raise ValueError(
                    f"Unrecognized date/weekday {cleaned!r}. Use YYYY-MM-DD or Mon..Sun."
                )
            if canonical not in weekdays:
                weekdays.append(canonical)
    if not dates and not weekdays:
        raise ValueError("Enter at least one date (YYYY-MM-DD) or weekday (Mon..Sun).")
    return (tuple(dates), tuple(weekdays))


def _parse_time_range(raw: str, default: Mapping[str, str] = _DEFAULT_TIME_RANGE) -> dict[str, str]:
    text = raw.strip()
    if not text:
        return {"start": str(default["start"]), "end": str(default["end"])}
    match = _TIME_RANGE_RE.match(text)
    if not match:
        raise ValueError("Time range must be HH:MM-HH:MM (24-hour), e.g. 18:00-23:00.")
    start = f"{match.group(1)}:{match.group(2)}"
    end = f"{match.group(3)}:{match.group(4)}"
    if start >= end:
        raise ValueError(f"Start time ({start}) must be before end time ({end}).")
    return {"start": start, "end": end}


def _parse_wanted_rows(raw: str, default: Sequence[str] = _DEFAULT_WANTED_ROWS) -> tuple[str, ...]:
    text = raw.strip()
    if not text:
        return tuple(default)
    rows: list[str] = []
    for tok in re.split(r"[,;\s]+", text):
        cleaned = tok.strip().upper()
        if cleaned and cleaned not in rows:
            rows.append(cleaned)
    if not rows:
        raise ValueError("Enter at least one row label (e.g. F, G, H).")
    return tuple(rows)


def _parse_seat_range(raw: str, default: Mapping[str, int] = _DEFAULT_SEAT_RANGE) -> dict[str, int]:
    text = raw.strip()
    if not text:
        return {"min": int(default["min"]), "max": int(default["max"])}
    match = _DATE_RANGE_RE.match(text)
    if not match:
        raise ValueError("Seat number range must be min-max (e.g. 5-20).")
    low, high = int(match.group(1)), int(match.group(2))
    if low < 1 or high < low:
        raise ValueError(f"Invalid seat range {low}-{high}; require 1 <= min <= max.")
    return {"min": low, "max": high}


def _parse_seats_together(
    raw: str,
    seat_range: Mapping[str, int],
    default: int = 1,
) -> int:
    text = raw.strip()
    span = int(seat_range["max"]) - int(seat_range["min"]) + 1
    eff_default = min(max(1, default), span)
    if not text:
        return eff_default
    if not text.isdigit():
        raise ValueError("Seats together must be a positive integer.")
    count = int(text)
    if count < 1 or count > span:
        raise ValueError(f"Seats together must be between 1 and {span}.")
    return count


def _parse_alert_style(raw: str, default: str = _DEFAULT_ALERT_STYLE) -> str:
    text = raw.strip().lower()
    if not text:
        return default
    if text in {"1", "off"}:
        return "off"
    if text in {"2", "silent"}:
        return "silent"
    if text in {"3", "ring"}:
        return "ring"
    raise ValueError(f"Alert style must be one of: {', '.join(sorted(ALLOWED_ALERT_STYLES))}.")


def _prompt_with_retry(
    input_fn: InputFn,
    print_fn: PrintFn,
    prompt: str,
    parser: Callable[[str], Any],
) -> Any:
    while True:
        raw = input_fn(prompt)
        try:
            return parser(raw)
        except ValueError as exc:
            print_fn(f"  Invalid input: {exc}")


# ---------------------------------------------------------------------------
# Pre-start plan display & confirmation
# ---------------------------------------------------------------------------

def collect_planned_shows_from_db(
    active_runs: Sequence[RunRecord],
    entries: Sequence[WatchlistEntry],
    now_ms: int,
    *,
    catalog: RunCatalog | None = None,
) -> list[PlannedShow]:
    """Read upcoming shows from active run DBs (read-only) for pre-start planning."""
    entries_by_run = {e.run_id: e for e in entries}
    planned: list[PlannedShow] = []
    for run in active_runs:
        entry = entries_by_run.get(run.run_id)
        if entry is None:
            continue
        listed = catalog.get_listed_shows(run.run_id) if catalog is not None else {}
        if catalog is not None and catalog.get_listing_dates(entry.key):
            rows: list[Any] = [s for s in catalog.get_listing(entry.key) if s["listed_now"]]
        else:
            if not run.db_path.is_file():
                continue
            try:
                with SeatTimelineStore(run.db_path) as store:
                    rows = store._conn.execute(  # noqa: SLF001
                        """
                        SELECT show_key, theatre_name, movie_name, format_label,
                               show_date, show_time
                        FROM show_meta
                        """
                    ).fetchall()
            except Exception:  # noqa: BLE001
                continue
        for row in rows:
            show_date = str(row["show_date"] or "")
            show_time = str(row["show_time"] or "")
            if is_show_past(show_date, show_time, now_ms):
                continue
            show_dict = {
                "show_key": str(row["show_key"]),
                "theatre_name": str(row["theatre_name"] or ""),
                "format_label": str(row["format_label"] or ""),
                "show_date": show_date,
                "show_time": show_time,
            }
            if not matches_watchlist_entry(show_dict, entry):
                continue
            start_ms = _parse_show_start_ms(show_date, show_time)
            if start_ms is None:
                continue
            sk = str(row["show_key"])
            # Only a saved listing record can make a show "new".
            first_listed_ms, exempt_new = listed.get(sk, (None, True))
            planned.append(
                PlannedShow(
                    show_key=sk,
                    run_id=run.run_id,
                    title=str(dict(row).get("movie_name") or entry.title),
                    theatre_name=show_dict["theatre_name"],
                    start_ms=start_ms,
                    first_seen_ms=first_listed_ms,
                    seen_on_first_scan=exempt_new,
                    is_must_have=(entry.must_have_show == sk),
                    date_label=show_date,
                    show_time_label=show_time,
                    format_label=show_dict["format_label"],
                )
            )
    return planned


def format_plan_summary(
    plan: ScanPlan,
    active_entries: Sequence[WatchlistEntry],
) -> str:
    """Format the required pre-start plan summary, limits, suggestions, and disclaimer."""
    titles = [e.title for e in active_entries]
    titles_str = ", ".join(titles) if titles else "none"
    gaps = [
        sp.expected_gap_min
        for sp in plan.show_plans
        if sp.tier != "started" and sp.expected_gap_min is not None
    ]
    if not gaps:
        gap_line = "Expected gap: — (no upcoming shows discovered yet)"
    elif min(gaps) == max(gaps):
        gap_line = f"Expected gap: {min(gaps):.1f} min per show"
    else:
        gap_line = f"Expected gap: {min(gaps):.1f}–{max(gaps):.1f} min per show"

    lines = [
        f"=== Pre-Start Plan ({plan.mode.name}) ===",
        f"Active movies ({plan.movie_count}): {titles_str}",
        f"Shows count: {plan.active_show_count}",
        gap_line,
        (
            f"Estimated loads/hr: {plan.loads.seat_reads_per_hour:.1f}/{MAX_SEAT_READS_PER_HOUR} seat reads, "
            f"{plan.loads.total_loads_per_hour:.1f}/{MAX_TOTAL_PAGE_LOADS_PER_HOUR} total page loads"
        ),
        f"Plan status: {plan.status}",
    ]
    for reason in plan.reasons:
        lines.append(f"  - Reason: {reason}")
    if plan.status in {"TIGHT", "TOO MUCH"} and plan.suggestions:
        lines.append("Suggestions:")
        for sug in plan.suggestions:
            lines.append(
                f"  - Drop {sug.kind}: {sug.label} (~{sug.estimated_loads_saved_per_hour:.1f} loads/hr saved) — {sug.reason}"
            )
    lines.append(PLAN_DISCLAIMER)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Default live Playwright movie-page discovery (strictly read-only)
# ---------------------------------------------------------------------------

def default_load_movie_page(
    parsed: ParsedMovieLink,
    _now_ms_val: int,
    *,
    date_gate: DateGotoGate | None = None,
) -> MoviePageInfo:
    """Read every show on every visible date, read-only, via ``ff_profile_multi``."""
    from playwright.async_api import async_playwright  # noqa: PLC0415

    if not is_district_https_url(parsed.canonical_url):
        raise ValueError(f"Refusing non-District or insecure URL: {parsed.canonical_url!r}")

    cfg = _load_multi_bot_config(headless=True)

    async def _run() -> MoviePageInfo:
        async with async_playwright() as p:
            context = await _launch_firefox_context(p, cfg)
            try:
                page = await _get_primary_page(context, cfg)
                listing = await read_all_show_listings(
                    page, cfg, parsed.canonical_url, parsed.key, date_gate=date_gate
                )

                def _unique(key: str) -> tuple[str, ...]:
                    return tuple(dict.fromkeys(str(s[key]) for s in listing.shows if s.get(key)))

                return MoviePageInfo(
                    title=listing.title,
                    theatres=_unique("theatre_name"),
                    formats=_unique("format_label"),
                    dates=_unique("date_label"),
                    listing=listing,
                )
            finally:
                try:
                    await context.close()
                except Exception:  # noqa: BLE001
                    pass

    return asyncio.run(_run())


def _load_multi_bot_config(*, headless: bool = True) -> BotConfig:
    """Load BotConfig using safe defaults and force the isolated ``ff_profile_multi`` folder."""
    config_candidate = Path("config.prod.json")
    if not config_candidate.is_file():
        config_candidate = Path("config.demo.json")
    cfg = load_config(config_candidate, headless_override=headless)
    cfg.browser.profile_dir = MULTI_FIREFOX_PROFILE_DIR
    try:
        AlertSettings(ALERT_SETTINGS_PATH).apply(cfg.notifications)
    except Exception as exc:  # noqa: BLE001 - tracking and ntfy alerts must go on without them
        print(f"[WARN] The saved alert settings could not be read ({type(exc).__name__}).")
    return cfg


def _tracker_browser_prefs(paths: TrackerPaths) -> dict[str, Any]:
    """Light Firefox settings for the tracker; pictures are blocked only if the user chose that."""
    prefs: dict[str, Any] = {**LIGHT_PREFS, "media.autoplay.default": 5}
    if load_app_options(paths.multi_dir / "app_settings.json")["block_images"]:
        prefs["permissions.default.image"] = 2
    return prefs


async def wait_for_block_end(
    until_ms: int,
    *,
    clock_ms: Callable[[], int] = _now_ms,
    sleep_fn: Callable[[float], Any] = asyncio.sleep,
) -> None:
    """Sleep in short slices until ``until_ms`` so Ctrl+C stays responsive."""
    while (remaining_ms := until_ms - clock_ms()) > 0:
        await sleep_fn(min(30.0, remaining_ms / 1000.0))


async def run_sweep_sessions(
    open_session: Callable[[], Any],
    *,
    catalog: RunCatalog,
    once: bool = False,
    sleep_seconds: float = 60.0,
    clock_ms: Callable[[], int] = _now_ms,
    sleep_fn: Callable[[float], Any] = asyncio.sleep,
    print_fn: PrintFn = print,
    after_step: Callable[[], Any] | None = None,
) -> int:
    """Step the sweep, waiting out block pauses with the browser closed.

    ``open_session`` returns an async context manager that launches the browser and
    yields a runner; leaving it closes the browser. Nothing is loaded while blocked.
    """
    while True:
        state = catalog.get_global_block_state()
        if state.is_blocked(clock_ms()):
            if once:
                print_fn(f"[BLOCKED] Pause active until {_format_ts(state.block_until_ms)}.")
                return EXIT_BLOCKED
            print_fn(
                f"[BLOCKED] {state.last_block_reason}. Browser closed; resuming automatically at "
                f"{_format_ts(state.block_until_ms)}. Press Ctrl+C to exit."
            )
            await wait_for_block_end(state.block_until_ms, clock_ms=clock_ms, sleep_fn=sleep_fn)
            continue

        async with open_session() as runner:
            while True:
                result = await runner.step()
                if after_step is not None:
                    after_step()
                if result.status in {"BLOCKED", "BLOCKED_PAUSE"}:
                    break
                if result.status == "CRASH":
                    print_fn(f"[CRASH] {result.reason}")
                    return EXIT_ERROR
                if once:
                    return EXIT_OK
                await sleep_fn(max(1.0, float(sleep_seconds)))
        if once:
            print_fn(f"[BLOCKED] {result.reason}")
            return EXIT_BLOCKED


def _build_default_sweep_worker(
    paths: TrackerPaths,
    *,
    mode: str | ScanModeSpec,
    headless: bool = True,
    once: bool = False,
    sleep_seconds: float = 60.0,
) -> SweepWorkerFn:
    """Build a single-process sweep worker returning EXIT_OK / EXIT_BLOCKED / EXIT_ERROR."""

    def _worker() -> int:
        from playwright.async_api import async_playwright  # noqa: PLC0415

        cfg = _load_multi_bot_config(headless=headless)
        watcher = WatchlistWatcher(paths.watchlist_path)
        watcher.poll()

        async def _loop() -> int:
            with RunCatalog(
                paths.catalog_path,
                reports_dir=paths.report_dir / "runs",
            ) as catalog:
                viewer = MultiViewer(
                    catalog,
                    report_dir=paths.report_dir,
                    watchlist=watcher.entries,
                )

                def _after_step() -> None:
                    viewer.set_watchlist(watcher.entries)
                    viewer.safe_rebuild_after_sweep()

                async with async_playwright() as p:

                    @contextlib.asynccontextmanager
                    async def _session():
                        context = await _launch_firefox_context(
                            p, cfg, user_prefs=_tracker_browser_prefs(paths)
                        )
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

                            from src.multi_sweep import _read_seat_map_by_click_readonly_entry  # noqa: PLC0415

                            async def _click_reader(
                                entry: WatchlistEntry,
                                show: Mapping[str, Any],
                                _ts: int,
                            ) -> tuple[list[dict[str, Any]], str, str]:
                                return await _read_seat_map_by_click_readonly_entry(
                                    page, cfg, entry, show, pause=runner.wait_between_loads,
                                    date_gate=runner.date_goto_gate(entry.key),
                                )

                            runner = MultiSweepRunner(
                                catalog,
                                watcher.entries,
                                cfg,
                                watchlist_watcher=watcher,
                                mode=mode,
                                movie_loader=_movie_loader,
                                seat_reader=_seat_reader,
                                click_reader=_click_reader,
                                max_movie_refreshes_per_step=max(1, resolve_scan_mode(mode).max_movie_pages),
                                max_seat_reads_per_step=6,
                            )
                            yield runner
                        finally:
                            try:
                                await context.close()
                            except Exception:  # noqa: BLE001
                                pass

                    return await run_sweep_sessions(
                        _session,
                        catalog=catalog,
                        once=once,
                        sleep_seconds=sleep_seconds,
                        after_step=_after_step,
                    )

        return asyncio.run(_loop())

    return _worker


# ---------------------------------------------------------------------------
# Crash restart supervisor with exponential backoff (no menu, no block loop)
# ---------------------------------------------------------------------------

def supervise_worker(
    worker_fn: SweepWorkerFn,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    print_fn: PrintFn = print,
    initial_backoff: int = BACKOFF_INITIAL_SECONDS,
    max_backoff: int = BACKOFF_MAX_SECONDS,
    stable_reset_seconds: int = STABLE_RUN_RESET_SECONDS,
    max_restarts: int | None = None,
) -> int:
    """Supervise a sweep worker with exponential backoff (15 -> 30 -> 60 -> 120s).

    - Never shows the interactive menu on restart.
    - Resets backoff to ``initial_backoff`` if the run lasted >= ``stable_reset_seconds``.
    - Never restarts on clean exit (``0``/``130``), lock held (``3``), or block pause (``2``).
    """
    backoff = int(initial_backoff)
    restarts = 0
    while True:
        started = clock_fn()
        try:
            exit_code = int(worker_fn())
        except KeyboardInterrupt:
            print_fn(f"[EXIT] Interrupted by user. {WINDOW_CLOSE_NOTE}")
            return EXIT_SIGINT
        except Exception as exc:  # noqa: BLE001
            print_fn(f"[CRASH] Worker raised {type(exc).__name__}: {exc}")
            exit_code = EXIT_ERROR

        if exit_code in NO_RESTART_EXIT_CODES:
            if exit_code == EXIT_BLOCKED:
                print_fn("[PAUSE] Global block pause active; supervisor exiting without restart.")
            elif exit_code == EXIT_LOCKED:
                print_fn("[SKIP] Another tracker holds the lock; exiting without restart.")
            else:
                print_fn(f"[EXIT] Tracker stopped cleanly (code={exit_code}).")
            return exit_code

        elapsed = max(0.0, clock_fn() - started)
        if elapsed >= stable_reset_seconds:
            backoff = int(initial_backoff)

        if max_restarts is not None and restarts >= max_restarts:
            print_fn(f"[STOP] Reached max restarts ({max_restarts}); exiting (code={exit_code}).")
            return exit_code

        print_fn(
            f"[CRASH] Tracker exited (code={exit_code}) after {elapsed:.0f}s. "
            f"Restarting in {backoff}s..."
        )
        sleep_fn(backoff)
        backoff = min(int(max_backoff), backoff * 2)
        restarts += 1


def worker_command(
    *,
    paths: TrackerPaths,
    mode: ScanModeSpec,
    headless: bool = True,
    once: bool = False,
) -> list[str]:
    """Command line of one sweep worker; the caller must hold the tracker lock."""
    cmd = [
        sys.executable,
        "-u",
        str(Path(__file__).resolve()),
        "--worker",
        "--mode",
        mode.slug,
        "--watchlist",
        str(paths.watchlist_path),
        "--catalog",
        str(paths.catalog_path),
        "--report-dir",
        str(paths.report_dir),
        "--settings",
        str(paths.settings_path),
        "--lock-file",
        str(paths.lock_path),
    ]
    if headless:
        cmd.append("--headless")
    if once:
        cmd.append("--once")
    return cmd


def interrupt_when_stdin_closes() -> None:
    """Turn the end of stdin into Ctrl+C, so a parent without a console can stop us cleanly.

    It also stops the worker when the parent dies, because the pipe then closes by itself.
    """

    def _wait() -> None:
        try:
            while os.read(0, 1024):
                pass
        except OSError:
            pass
        _thread.interrupt_main()

    threading.Thread(target=_wait, name="stop-with-stdin", daemon=True).start()


def _run_subprocess_worker(
    *,
    paths: TrackerPaths,
    mode: ScanModeSpec,
    headless: bool = True,
    once: bool = False,
) -> int:
    cmd = worker_command(paths=paths, mode=mode, headless=headless, once=once)
    env = dict(os.environ)
    env["TRACK_MOVIES_LOCK_OWNER"] = str(os.getpid())
    completed = subprocess.run(cmd, env=env, check=False)
    return int(completed.returncode)


# ---------------------------------------------------------------------------
# Interactive multi-movie launcher
# ---------------------------------------------------------------------------

class MultiMovieLauncher:
    """Interactive menu controller reusing watchlist, planner, catalog, sweep, and viewer."""

    def __init__(
        self,
        paths: TrackerPaths | None = None,
        *,
        input_fn: InputFn = input,
        print_fn: PrintFn = print,
        open_fn: OpenFn | None = None,
        page_loader: PageLoaderFn | None = None,
        shows_provider: ShowsProviderFn | None = None,
        sweep_worker_factory: Callable[[ScanModeSpec], SweepWorkerFn] | None = None,
        clock_ms: Callable[[], int] = _now_ms,
        sleep_fn: Callable[[float], None] = time.sleep,
        mono_clock_fn: Callable[[], float] = time.monotonic,
        headless: bool = True,
        once: bool = False,
    ) -> None:
        self.paths = paths or TrackerPaths()
        self.input_fn = input_fn
        self.print_fn = print_fn
        self.open_fn = open_fn or (lambda url: webbrowser.open(url))
        self.page_loader = page_loader or default_load_movie_page
        self.shows_provider = shows_provider
        self.sweep_worker_factory = sweep_worker_factory
        self.clock_ms = clock_ms
        self.sleep_fn = sleep_fn
        self.mono_clock_fn = mono_clock_fn
        self.headless = headless
        self.once = once

    def _open_catalog(self) -> RunCatalog:
        return RunCatalog(
            self.paths.catalog_path,
            reports_dir=self.paths.report_dir / "runs",
        )

    def _build_viewer(
        self,
        catalog: RunCatalog,
        entries: Sequence[WatchlistEntry] | None = None,
    ) -> MultiViewer:
        wl = list(entries) if entries is not None else load_watchlist(self.paths.watchlist_path)
        return MultiViewer(
            catalog,
            report_dir=self.paths.report_dir,
            watchlist=wl,
            clock_ms=self.clock_ms,
        )

    def _current_mode(self) -> ScanModeSpec:
        settings = load_settings(self.paths.settings_path)
        return resolve_scan_mode(settings["mode"])

    def _date_gate(self, catalog: RunCatalog, note: str) -> DateGotoGate:
        async def _paced_load_ms() -> int:
            wait_ms = page_load_wait_ms(catalog.get_last_page_load_ms(), self.clock_ms(), random.Random())
            if wait_ms > 0:
                self.sleep_fn(wait_ms / 1000.0)
            return self.clock_ms()

        return DateGotoGate(catalog, note=note, pace=_paced_load_ms)

    def _load_counted_movie_page(
        self,
        catalog: RunCatalog,
        parsed: ParsedMovieLink,
    ) -> MoviePageInfo | None:
        now_ms = self.clock_ms()
        block_state = catalog.get_global_block_state()
        if block_state.is_blocked(now_ms):
            self.print_fn(
                f"Cannot load movie page: global block pause active until "
                f"{_format_ts(block_state.block_until_ms)} ({block_state.last_block_reason})."
            )
            return None
        pause_until_ms = catalog.get_failure_pause_until_ms()
        if now_ms < pause_until_ms:
            self.print_fn(
                f"Cannot load movie page: paused after repeated load failures until "
                f"{_format_ts(pause_until_ms)}."
            )
            return None

        wait_ms = page_load_wait_ms(catalog.get_last_page_load_ms(), now_ms, random.Random())
        if wait_ms > 0:
            self.sleep_fn(wait_ms / 1000.0)
            now_ms = self.clock_ms()

        # Half speed applies here too in the 24h after a block.
        seat_cap, total_cap, _scale, _half = _effective_caps(catalog.get_global_block_state(), now_ms)
        load_id = catalog.reserve_page_load(
            None,
            kind="movie_page",
            now_ms=now_ms,
            max_seat_reads_per_hour=seat_cap,
            max_total_loads_per_hour=total_cap,
            note=parsed.key,
        )
        if load_id is None:
            self.print_fn(
                "Cannot load movie page right now: hourly page-load budget reached "
                f"({total_cap}/hr limit)."
            )
            return None

        def _save(listing: Any) -> None:
            if listing is not None:
                catalog.save_listing(
                    parsed.key,
                    listing.shows,
                    read_dates=listing.read_dates,
                    unread_dates=listing.unread_dates,
                    all_visible_known=listing.all_visible_known,
                    now_ms=now_ms,
                )

        try:
            if self.page_loader is default_load_movie_page:
                raw_info = default_load_movie_page(
                    parsed, now_ms, date_gate=self._date_gate(catalog, parsed.key)
                )
            else:
                raw_info = self.page_loader(parsed, now_ms)
            catalog.update_page_load_outcome(load_id, outcome="ok", status_code=200)
            info = _coerce_page_info(raw_info, fallback_title=parsed.key)
            _save(info.listing)
            catalog.record_load_success()
            return info
        except _CaptchaBlockError as exc:
            _save(getattr(exc, "partial_listing", None))
            catalog.update_page_load_outcome(
                load_id, outcome="blocked", status_code=exc.http_status, note=exc.reason
            )
            state = catalog.record_global_block(
                exc.reason,
                now_ms=now_ms,
                alert_sent_ms=now_ms,
            )
            self.print_fn(
                f"[BLOCKED] District challenged/blocked the page ({exc.reason}). "
                f"Never bypassing. Cooldown active until {_format_ts(state.block_until_ms)}."
            )
            return None
        except Exception as exc:  # noqa: BLE001
            catalog.update_page_load_outcome(load_id, outcome="failed", note=type(exc).__name__)
            _save(getattr(exc, "partial_listing", None))
            catalog.record_load_failure(now_ms)  # 3 in a row pause all loads
            self.print_fn(f"Failed to load movie page: {exc}")
            return None

    def _prompt_movie_preferences(
        self,
        *,
        page_info: MoviePageInfo | None = None,
        existing: WatchlistEntry | None = None,
        known_theatres: Sequence[str] = (),
        known_formats: Sequence[str] = (),
        known_shows: Sequence[tuple[str, str, str, str]] = (),
    ) -> dict[str, Any]:
        if page_info is not None and page_info.theatres:
            self.print_fn("Discovered theatres:")
            for idx, name in enumerate(page_info.theatres, start=1):
                self.print_fn(f"  {idx}. {name}")
            chosen_theatres = _prompt_with_retry(
                self.input_fn,
                self.print_fn,
                "Select theatre number(s) (comma-separated, Enter for all): ",
                lambda s: _parse_number_selection(s, page_info.theatres),
            )
        elif existing is not None:
            theatre_choices: list[str] = []
            for name in (*known_theatres, *existing.chosen_theatres):
                clean = name.strip()
                if clean and clean not in theatre_choices and not clean.isdigit():
                    theatre_choices.append(clean)
            if not theatre_choices:
                theatre_choices = list(existing.chosen_theatres)
            self.print_fn("Available theatres:")
            for idx, name in enumerate(theatre_choices, start=1):
                self.print_fn(f"  {idx}. {name}")
            default_t = ", ".join(existing.chosen_theatres) or "any"

            def _parse_edit_theatres(s: str) -> list[str]:
                raw = s.strip()
                if not raw:
                    return list(existing.chosen_theatres)
                if raw in theatre_choices:
                    return [raw]
                tokens = [t.strip() for t in raw.split(",") if t.strip()]
                if all(t.isdigit() for t in tokens):
                    return _parse_number_selection(raw, theatre_choices)
                return tokens

            chosen_theatres = _prompt_with_retry(
                self.input_fn,
                self.print_fn,
                f"Select theatre number(s) or exact name (Enter keeps [{default_t}]): ",
                _parse_edit_theatres,
            )
        else:
            chosen_theatres = _prompt_with_retry(
                self.input_fn,
                self.print_fn,
                "Theatre name(s) (comma-separated, Enter for PVR Palazzo): ",
                lambda s: (
                    [t.strip() for t in s.split(",") if t.strip()]
                    if s.strip()
                    else ["PVR Palazzo"]
                ),
            )

        if page_info is not None and page_info.formats:
            self.print_fn("Discovered formats:")
            for idx, fmt in enumerate(page_info.formats, start=1):
                self.print_fn(f"  {idx}. {fmt}")
            formats = _prompt_with_retry(
                self.input_fn,
                self.print_fn,
                "Select format number(s) (comma-separated, Enter for all): ",
                lambda s: _parse_number_selection(s, page_info.formats),
            )
        elif existing is not None:
            format_choices: list[str] = []
            for fmt in (*known_formats, *existing.formats):
                clean = fmt.strip()
                if clean and clean not in format_choices:
                    format_choices.append(clean)
            self.print_fn("Available formats:")
            for idx, fmt in enumerate(format_choices, start=1):
                self.print_fn(f"  {idx}. {fmt}")
            default_f = ", ".join(existing.formats) or "any"

            def _parse_edit_formats(s: str) -> list[str]:
                raw = s.strip()
                if not raw:
                    return list(existing.formats)
                if raw in format_choices:
                    return [raw]
                tokens = [f.strip() for f in raw.split(",") if f.strip()]
                if all(f.isdigit() for f in tokens):
                    return _parse_number_selection(raw, format_choices)
                return tokens

            formats = _prompt_with_retry(
                self.input_fn,
                self.print_fn,
                f"Select format number(s) or comma-separated names (Enter keeps [{default_f}]): ",
                _parse_edit_formats,
            )
        else:
            formats = _prompt_with_retry(
                self.input_fn,
                self.print_fn,
                "Format(s) (comma-separated, Enter for 2D): ",
                lambda s: (
                    [f.strip() for f in s.split(",") if f.strip()]
                    if s.strip()
                    else ["2D"]
                ),
            )

        discovered_iso_dates = (
            tuple(d for d in page_info.dates if _ISO_DATE_RE.match(d))
            if page_info is not None
            else ()
        )
        # Filter known upcoming shows from DB by chosen theatres & formats.
        theatre_set = {t.strip().lower() for t in chosen_theatres}
        format_set = {f.strip().lower() for f in formats}
        shows_by_date: dict[str, list[str]] = {}
        for show_date, show_time, theatre_name, format_label in known_shows:
            if theatre_set and theatre_name.strip().lower() not in theatre_set:
                continue
            if format_set and format_label.strip().lower() not in format_set:
                continue
            shows_by_date.setdefault(show_date, [])
            if show_time not in shows_by_date[show_date]:
                shows_by_date[show_date].append(show_time)
        available_dates = sorted(shows_by_date.keys())
        if available_dates:
            from datetime import date as _date  # noqa: PLC0415

            self.print_fn("Available upcoming dates & show timings:")
            for idx, d_str in enumerate(available_dates, start=1):
                try:
                    wd = _date.fromisoformat(d_str).strftime("%a")
                except ValueError:
                    wd = ""
                times_list = shows_by_date[d_str]
                wd_lbl = f" ({wd})" if wd else ""
                self.print_fn(
                    f"  {idx}. {d_str}{wd_lbl} — {len(times_list)} show(s): {', '.join(times_list)}"
                )

        def_dates = existing.dates if existing is not None else discovered_iso_dates
        def_weekdays = existing.weekdays if existing is not None else _DEFAULT_WEEKDAYS
        days_hint = ",".join((*def_dates, *def_weekdays)) if existing is not None else (
            ",".join(def_dates) if def_dates else ",".join(def_weekdays)
        )
        days_hint = days_hint or "any"

        def _parse_days_with_numbers(raw: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
            clean = raw.strip()
            if not clean and existing is not None:
                return existing.dates, existing.weekdays
            if clean and available_dates:
                tokens = [t.strip() for t in clean.split(",") if t.strip()]
                if all(t.isdigit() for t in tokens):
                    picked = _parse_number_selection(clean, available_dates)
                    return tuple(picked), ()
            return _parse_days_input(raw, default_dates=def_dates, default_weekdays=def_weekdays)

        days_prompt = (
            f"Days/dates (date number(s), YYYY-MM-DD, or Mon..Sun; Enter keeps [{days_hint}]): "
            if available_dates
            else f"Days/dates (YYYY-MM-DD or Mon..Sun, comma-separated; Enter keeps [{days_hint}]): "
        )
        dates, weekdays = _prompt_with_retry(
            self.input_fn,
            self.print_fn,
            days_prompt,
            _parse_days_with_numbers,
        )

        if available_dates:
            selected_date_keys = list(dates) if dates else available_dates
            matching_times: list[str] = []
            for d_str in selected_date_keys:
                for tm_str in shows_by_date.get(d_str, ()):
                    if tm_str not in matching_times:
                        matching_times.append(tm_str)
            if matching_times:
                self.print_fn(
                    f"Show timings on selected date(s): {', '.join(matching_times)}"
                )

        def_tr = existing.time_range if existing is not None else _DEFAULT_TIME_RANGE
        time_range = _prompt_with_retry(
            self.input_fn,
            self.print_fn,
            f"Time range HH:MM-HH:MM (Enter keeps [{def_tr['start']}-{def_tr['end']}]): ",
            lambda s: _parse_time_range(s, default=def_tr),
        )

        def_rows = existing.wanted_rows if existing is not None else _DEFAULT_WANTED_ROWS
        wanted_rows = _prompt_with_retry(
            self.input_fn,
            self.print_fn,
            f"Wanted rows (comma-separated, Enter keeps [{','.join(def_rows)}]): ",
            lambda s: _parse_wanted_rows(s, default=def_rows),
        )

        def_sr = existing.seat_number_range if existing is not None else _DEFAULT_SEAT_RANGE
        seat_number_range = _prompt_with_retry(
            self.input_fn,
            self.print_fn,
            f"Seat number range min-max (Enter keeps [{def_sr['min']}-{def_sr['max']}]): ",
            lambda s: _parse_seat_range(s, default=def_sr),
        )

        def_together = existing.seats_together if existing is not None else 1
        seats_together = _prompt_with_retry(
            self.input_fn,
            self.print_fn,
            f"Seats together (Enter keeps [{def_together}]): ",
            lambda s: _parse_seats_together(s, seat_number_range, default=def_together),
        )

        def_alert = existing.alert_style if existing is not None else _DEFAULT_ALERT_STYLE
        alert_style = _prompt_with_retry(
            self.input_fn,
            self.print_fn,
            f"Alert style (off/silent/ring, Enter keeps [{def_alert}]): ",
            lambda s: _parse_alert_style(s, default=def_alert),
        )

        return {
            "chosen_theatres": chosen_theatres,
            "formats": formats,
            "dates": dates,
            "weekdays": weekdays,
            "time_range": time_range,
            "wanted_rows": wanted_rows,
            "seat_number_range": seat_number_range,
            "seats_together": seats_together,
            "alert_style": alert_style,
        }

    def _upsert_watchlist_entry(self, entry: WatchlistEntry) -> bool:
        """Save a newly set up entry, unless one for this run appeared meanwhile."""
        try:
            return self._upsert_locked(entry)
        except WatchlistLockError as exc:
            self.print_fn(f"Nothing was saved: {exc}")
            return False

    def _upsert_locked(self, entry: WatchlistEntry) -> bool:
        with watchlist_lock(self.paths.watchlist_path):
            entries = load_watchlist(self.paths.watchlist_path)
            if any(item.run_id == entry.run_id for item in entries):
                self.print_fn(
                    f"'{entry.title}' was set up elsewhere while you were answering; "
                    "that entry was kept and your answers were not saved."
                )
                return False
            updated = [entry if item.key == entry.key else item for item in entries]
            if not any(item.key == entry.key for item in entries):
                updated.append(entry)
            save_watchlist(updated, self.paths.watchlist_path)
        return True

    def _create_new_release_from_link(
        self,
        catalog: RunCatalog,
        parsed: ParsedMovieLink,
        *,
        previous_run_id: str | None = None,
    ) -> RunRecord | None:
        page_info = self._load_counted_movie_page(catalog, parsed)
        if page_info is None:
            return None

        now_ms = self.clock_ms()
        title_decision = catalog.plan_add_movie(
            title=page_info.title,
            link=parsed.canonical_url,
            now_ms=now_ms,
        )
        if title_decision.action == "open_existing" and title_decision.existing_run is not None:
            existing = title_decision.existing_run
            self.print_fn(
                f"Existing live run found for {parsed.key}: {existing.title} "
                f"({existing.run_id}, {existing.user_choice}/{existing.health}). Opening it instead."
            )
            return existing

        link_related_ids: list[str] = []
        if title_decision.possible_rerelease and title_decision.related_candidates:
            self.print_fn(
                f"Notice: Found existing run(s) with the same title '{page_info.title}' "
                "but a different MV id — this may be a re-release."
            )
            for cand in title_decision.related_candidates:
                self.print_fn(
                    f"  - {cand.title} ({cand.run_id}, MV{cand.movie_id}, {cand.user_choice})"
                )
            self.print_fn("Defaulting to a new separate run (data is never merged).")
            link_ans = self.input_fn("Link to those run(s) as related? (y/N): ").strip().lower()
            if link_ans in {"y", "yes"}:
                link_related_ids = [cand.run_id for cand in title_decision.related_candidates]

        prefs = self._prompt_movie_preferences(page_info=page_info)
        new_run = catalog.start_new_release(
            title=page_info.title,
            link=parsed.canonical_url,
            previous_run_id=previous_run_id,
            now_ms=now_ms,
        )
        for rel_id in link_related_ids:
            if rel_id != previous_run_id:
                catalog.link_related_runs(new_run.run_id, rel_id, relation="rerelease", now_ms=now_ms)

        entry = build_watchlist_entry(
            link=parsed.canonical_url,
            run_id=new_run.run_id,
            title=page_info.title,
            chosen_theatres=prefs["chosen_theatres"],
            formats=prefs["formats"],
            dates=prefs["dates"],
            weekdays=prefs["weekdays"],
            time_range=prefs["time_range"],
            wanted_rows=prefs["wanted_rows"],
            seat_number_range=prefs["seat_number_range"],
            seats_together=prefs["seats_together"],
            alert_style=prefs["alert_style"],
        )
        if self._upsert_watchlist_entry(entry):
            self.print_fn(f"Saved movie '{entry.title}' as run {new_run.run_id}.")
        return new_run

    def add_movie_action(self) -> RunRecord | None:
        """Execute Task 5b Add Movie flow."""
        raw_link = self.input_fn("Paste District movie link (blank to cancel): ").strip()
        if not raw_link:
            self.print_fn("Add movie cancelled.")
            return None
        try:
            parsed = parse_movie_link(raw_link)
        except WatchlistError as exc:
            self.print_fn(f"Invalid movie link: {exc}")
            return None

        with self._open_catalog() as catalog:
            now_ms = self.clock_ms()
            decision = catalog.plan_add_movie(
                title="",
                link=parsed.canonical_url,
                now_ms=now_ms,
            )
            if decision.action == "open_existing" and decision.existing_run is not None:
                run = decision.existing_run
                self.print_fn(
                    f"Existing {run.user_choice} run selected (no duplicate created): "
                    f"{run.title} [{run.run_id}] ({run.health})."
                )
                existing_entries = load_watchlist(self.paths.watchlist_path)
                if any(e.run_id == run.run_id for e in existing_entries):
                    return run
                self.print_fn(
                    "This run is not in watchlist.json yet. "
                    "Loading its movie page once to configure tracking filters..."
                )
                page_info = self._load_counted_movie_page(catalog, parsed)
                if page_info is None:
                    return run
                prefs = self._prompt_movie_preferences(page_info=page_info)
                entry = build_watchlist_entry(
                    link=parsed.canonical_url,
                    run_id=run.run_id,
                    title=run.title or page_info.title,
                    chosen_theatres=prefs["chosen_theatres"],
                    formats=prefs["formats"],
                    dates=prefs["dates"],
                    weekdays=prefs["weekdays"],
                    time_range=prefs["time_range"],
                    wanted_rows=prefs["wanted_rows"],
                    seat_number_range=prefs["seat_number_range"],
                    seats_together=prefs["seats_together"],
                    alert_style=prefs["alert_style"],
                )
                if self._upsert_watchlist_entry(entry):
                    self.print_fn(f"Added watchlist entry for existing run {run.run_id}.")
                return run

            if decision.action == "prompt_archived" and decision.archived_runs:
                self.print_fn(f"Archived run(s) found for {parsed.key}:")
                for idx, arch in enumerate(decision.archived_runs, start=1):
                    self.print_fn(
                        f"  {idx}. {arch.title} [{arch.run_id}] | "
                        f"first_scan={_format_ts(arch.first_scan_ms)} | "
                        f"last_show={arch.last_show_date or '—'} | "
                        f"archived={_format_ts(arch.archived_at_ms)}"
                    )
                if decision.suggested_choice == "continue":
                    self.print_fn(
                        "Catalog suggestion: Continue this run (<= 21 days since last activity)."
                    )
                else:
                    self.print_fn(
                        "Catalog suggestion: Start a new release (> 21 days since last activity)."
                    )
                choice = self.input_fn(
                    "Choose: [1] Continue this run / [2] Start a new release (blank to cancel): "
                ).strip().lower()
                if choice in {"1", "continue"}:
                    target = decision.archived_runs[0]
                    continued = catalog.continue_run(target.run_id, now_ms=now_ms)
                    self.print_fn(f"Continued archived run: {continued.title} [{continued.run_id}].")
                    return continued
                if choice in {"2", "new", "new release", "start a new release"}:
                    previous_id = decision.archived_runs[0].run_id
                    return self._create_new_release_from_link(
                        catalog, parsed, previous_run_id=previous_id
                    )
                self.print_fn("Cancelled — no changes made.")
                return None

            return self._create_new_release_from_link(catalog, parsed)

    def _load_known_options_from_run_db(
        self, run_id: str
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[str, str, str, str], ...]]:
        """Read distinct theatres, formats, and upcoming shows recorded in a run's SQLite DB."""
        try:
            with self._open_catalog() as catalog:
                run = catalog.get_run(run_id)
        except Exception:  # noqa: BLE001
            return (), (), ()
        if run is None or not run.db_path.is_file():
            return (), (), ()
        now_ms = self.clock_ms()
        try:
            with SeatTimelineStore(run.db_path) as store:
                theatres = tuple(
                    str(r[0])
                    for r in store._conn.execute(  # noqa: SLF001
                        "SELECT DISTINCT theatre_name FROM show_meta "
                        "WHERE theatre_name != '' ORDER BY theatre_name"
                    ).fetchall()
                )
                formats = tuple(
                    str(r[0])
                    for r in store._conn.execute(  # noqa: SLF001
                        "SELECT DISTINCT format_label FROM show_meta "
                        "WHERE format_label != '' ORDER BY format_label"
                    ).fetchall()
                )
                raw_shows = store._conn.execute(  # noqa: SLF001
                    "SELECT show_date, show_time, theatre_name, format_label "
                    "FROM show_meta ORDER BY show_date, show_time"
                ).fetchall()
            upcoming: list[tuple[str, str, str, str]] = []
            for r in raw_shows:
                sd, st_lbl, th, fm = str(r[0] or ""), str(r[1] or ""), str(r[2] or ""), str(r[3] or "")
                if not sd or not st_lbl or is_show_past(sd, st_lbl, now_ms):
                    continue
                upcoming.append((sd, st_lbl, th, fm))
            upcoming.sort(
                key=lambda item: (item[0], _parse_show_start_ms(item[0], item[1]) or 0, item[1])
            )
            return theatres, formats, tuple(upcoming)
        except Exception:  # noqa: BLE001
            return (), (), ()

    def _load_known_options(
        self, entry: WatchlistEntry
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[str, str, str, str], ...]]:
        """Options from the saved full listing, falling back to the run DB."""
        with self._open_catalog() as catalog:
            listing = [s for s in catalog.get_listing(entry.key) if s["listed_now"]]
        if not listing:
            return self._load_known_options_from_run_db(entry.run_id)
        now_ms = self.clock_ms()
        rows = [
            tuple(str(s.get(k) or "") for k in ("show_date", "show_time", "theatre_name", "format_label"))
            for s in listing
        ]
        upcoming = sorted(
            (r for r in rows if r[0] and r[1] and not is_show_past(r[0], r[1], now_ms)),
            key=lambda r: (r[0], _parse_show_start_ms(r[0], r[1]) or 0, r[1]),
        )
        theatres = tuple(sorted({r[2] for r in rows if r[2]}))
        formats = tuple(sorted({r[3] for r in rows if r[3]}))
        return theatres, formats, tuple(upcoming)

    def _pick_follow(self, entry: WatchlistEntry) -> int | None:
        """Index of the follow rule to edit (``len(follows)`` adds one); None cancels."""
        if len(entry.follows) == 1:
            return 0
        if not entry.follows:
            answer = self.input_fn("This movie has no follow rule. Add one? (y/N): ").strip().lower()
            return 0 if answer in {"y", "yes"} else None
        self.print_fn("Follow rules:")
        for idx, rule in enumerate(entry.follows, start=1):
            time_range = rule.time_range
            self.print_fn(
                f"  {idx}. theatres={', '.join(rule.theatres) or 'any'} | "
                f"formats={', '.join(rule.formats) or 'any'} | "
                f"days={', '.join((*rule.dates, *rule.weekdays)) or 'any'} | "
                f"time={time_range['start'] + '-' + time_range['end'] if time_range else 'any'}"
            )
        pick = self.input_fn("Select follow rule number to edit (blank to cancel): ").strip()
        if not pick.isdigit() or not (1 <= int(pick) <= len(entry.follows)):
            return None
        return int(pick) - 1

    def _still_tracked(self, entry: WatchlistEntry, updated: WatchlistEntry, key: str) -> bool:
        if key in updated.skips:
            return False
        with self._open_catalog() as catalog:
            show = next((s for s in catalog.get_listing(entry.key) if s["show_key"] == key), None)
        if show is not None:
            return matches_watchlist_entry(show, updated)
        return bool(updated.follows) or key in updated.picks

    def edit_movie_action(self) -> WatchlistEntry | None:
        """Edit filter/alert preferences of an existing watchlist entry."""
        entries = load_watchlist(self.paths.watchlist_path)
        if not entries:
            self.print_fn("No movies in watchlist yet.")
            return None
        self.print_fn("Movies in watchlist:")
        for idx, entry in enumerate(entries, start=1):
            self.print_fn(
                f"  {idx}. {entry.title} [{entry.run_id}] | "
                f"theatres={', '.join(entry.chosen_theatres) or 'any'} | "
                f"formats={', '.join(entry.formats) or 'any'} | alert={entry.alert_style}"
                + (f" | follows={len(entry.follows)}" if len(entry.follows) != 1 else "")
                + (f" | picks={len(entry.picks)} skips={len(entry.skips)}" if entry.picks or entry.skips else "")
            )
        pick = self.input_fn("Select movie number to edit (blank to cancel): ").strip()
        if not pick:
            return None
        if not pick.isdigit() or not (1 <= int(pick) <= len(entries)):
            self.print_fn("Invalid selection.")
            return None
        existing = entries[int(pick) - 1]
        follow_idx = self._pick_follow(existing)
        if follow_idx is None:
            self.print_fn("Edit cancelled.")
            return None
        rules = list(existing.follows)
        old_rule = rules[follow_idx] if follow_idx < len(rules) else None
        view = dataclasses.replace(existing, follows=(old_rule,) if old_rule else ())
        known_theatres, known_formats, known_shows = self._load_known_options(existing)
        prefs = self._prompt_movie_preferences(
            existing=view,
            known_theatres=known_theatres,
            known_formats=known_formats,
            known_shows=known_shows,
        )
        time_range: dict[str, str] | None = prefs["time_range"]
        if (old_rule is None or old_rule.time_range is None) and time_range == view.time_range:
            time_range = None
        rule = FollowRule(
            theatres=tuple(prefs["chosen_theatres"]),
            formats=tuple(prefs["formats"]),
            dates=tuple(prefs["dates"]),
            weekdays=tuple(prefs["weekdays"]),
            time_range=time_range,
        )
        if old_rule is None:
            rules.append(rule)
        else:
            rules[follow_idx] = rule

        def _build(must_have: str | None, starred: Sequence[str] = ()) -> WatchlistEntry:
            return build_watchlist_entry(
                link=existing.link,
                run_id=existing.run_id,
                title=existing.title,
                picks=existing.picks,
                skips=existing.skips,
                follows=rules,
                wanted_rows=prefs["wanted_rows"],
                seat_number_range=prefs["seat_number_range"],
                seats_together=prefs["seats_together"],
                alert_style=prefs["alert_style"],
                must_have_show=must_have,
                starred=starred,
            )

        try:
            updated = _build(None)
            if existing.stars:
                kept = [key for key in existing.stars if self._still_tracked(existing, updated, key)]
                must_have = existing.must_have_show if existing.must_have_show in kept else None
                updated = _build(must_have, [key for key in existing.starred if key in kept])
                if existing.must_have_show and must_have is None:
                    self.print_fn("The must-have show is no longer tracked, so that mark was removed.")
                elif len(kept) < len(existing.stars):
                    self.print_fn("A starred show is no longer tracked, so that star was removed.")
        except WatchlistError as exc:
            self.print_fn(f"Not saved: {exc}")
            return None
        try:
            return self._save_edit(existing, updated)
        except WatchlistLockError as exc:
            self.print_fn(f"Nothing was saved: {exc}")
            return None

    def _save_edit(self, existing: WatchlistEntry, updated: WatchlistEntry) -> WatchlistEntry | None:
        # Prompts can take minutes, so the lock is taken only now and the file re-read.
        with watchlist_lock(self.paths.watchlist_path):
            current = load_watchlist(self.paths.watchlist_path)
            position = next((i for i, e in enumerate(current) if e.run_id == existing.run_id), None)
            if position is None or current[position] != existing:
                self.print_fn(
                    f"Not saved: '{existing.title}' was changed elsewhere while you were editing. "
                    "Nothing was overwritten; edit it again."
                )
                return None
            current[position] = updated
            save_watchlist(current, self.paths.watchlist_path)
        self.print_fn(f"Updated settings for '{updated.title}' [{updated.run_id}].")
        return updated

    def _safe_refresh_index(self, catalog: RunCatalog) -> None:
        """Best-effort rebuild of index.html after status changes (never fails menu actions)."""
        try:
            self._build_viewer(catalog).build_index(force=True)
        except Exception:  # noqa: BLE001
            pass

    def pause_action(self) -> RunRecord | None:
        """Pause an ACTIVE live run."""
        with self._open_catalog() as catalog:
            active_runs = [r for r in catalog.list_live_runs() if r.user_choice == USER_CHOICE_ACTIVE]
            if not active_runs:
                self.print_fn("No active runs to pause.")
                return None
            self.print_fn("Active runs:")
            for idx, run in enumerate(active_runs, start=1):
                self.print_fn(f"  {idx}. {run.title} [{run.run_id}] ({run.health})")
            pick = self.input_fn("Select run number to pause (blank to cancel): ").strip()
            if not pick or not pick.isdigit() or not (1 <= int(pick) <= len(active_runs)):
                self.print_fn("Pause cancelled.")
                return None
            paused = catalog.pause_run(active_runs[int(pick) - 1].run_id, now_ms=self.clock_ms())
            self._safe_refresh_index(catalog)
            self.print_fn(f"Paused run: {paused.title} [{paused.run_id}].")
            return paused

    def resume_action(self) -> RunRecord | None:
        """Resume a PAUSED live run."""
        with self._open_catalog() as catalog:
            paused_runs = [r for r in catalog.list_live_runs() if r.user_choice == USER_CHOICE_PAUSED]
            if not paused_runs:
                self.print_fn("No paused runs to resume.")
                return None
            self.print_fn("Paused runs:")
            for idx, run in enumerate(paused_runs, start=1):
                self.print_fn(f"  {idx}. {run.title} [{run.run_id}] ({run.health})")
            pick = self.input_fn("Select run number to resume (blank to cancel): ").strip()
            if not pick or not pick.isdigit() or not (1 <= int(pick) <= len(paused_runs)):
                self.print_fn("Resume cancelled.")
                return None
            resumed = catalog.resume_run(paused_runs[int(pick) - 1].run_id, now_ms=self.clock_ms())
            self._safe_refresh_index(catalog)
            self.print_fn(f"Resumed run: {resumed.title} [{resumed.run_id}].")
            return resumed

    def stop_and_archive_action(self) -> RunRecord | None:
        """Explicitly confirm and archive a live run using ``viewer.archive_report_builder``."""
        with self._open_catalog() as catalog:
            live_runs = catalog.list_live_runs()
            if not live_runs:
                self.print_fn("No live runs to archive.")
                return None
            self.print_fn("Live runs:")
            for idx, run in enumerate(live_runs, start=1):
                self.print_fn(f"  {idx}. {run.title} [{run.run_id}] ({run.user_choice}/{run.health})")
            pick = self.input_fn("Select run number to stop and archive (blank to cancel): ").strip()
            if not pick or not pick.isdigit() or not (1 <= int(pick) <= len(live_runs)):
                self.print_fn("Archive cancelled.")
                return None
            target = live_runs[int(pick) - 1]
            self.print_fn(
                f"WARNING: Archiving will stop tracking '{target.title}' [{target.run_id}], "
                "checkpoint/vacuum/verify its DB, build its final HTML report, and move it to Archive."
            )
            confirm = self.input_fn(
                f"Type 'yes' or 'archive' to confirm archiving {target.run_id}: "
            ).strip().lower()
            if confirm not in {"yes", "archive"}:
                self.print_fn("Archive cancelled — run remains in Live.")
                return None

            return self.archive_confirmed_run(catalog, target.run_id)

    def archive_confirmed_run(self, catalog: RunCatalog, run_id: str) -> RunRecord | None:
        """Archive a run the user has already confirmed; None (with a message) on refusal."""
        viewer = self._build_viewer(catalog)
        lock = ExclusiveFileLock(self.paths.lock_path)
        if not self._acquire_tracker_lock(lock):
            self.print_fn(
                "Cannot archive while a sweep is running or the picker is loading a page. "
                "Stop the tracker first."
            )
            return None
        try:
            archived = catalog.archive_run(
                run_id,
                report_builder=viewer.archive_report_builder,
                now_ms=self.clock_ms(),
            )
        except RunCatalogError as exc:
            self.print_fn(f"Archive failed: {exc}")
            return None
        finally:
            lock.release()
        viewer.safe_rebuild_after_sweep(force=False)
        self.print_fn(
            f"Archived '{archived.title}' [{archived.run_id}]. "
            f"Report: {archived.report_path}"
        )
        return archived

    def archive_list_action(self) -> RunRecord | None:
        """Browse archived runs and View, Continue, or Start a new release."""
        with self._open_catalog() as catalog:
            archived_runs = catalog.list_archived_runs()
            if not archived_runs:
                self.print_fn("Archive is empty.")
                return None
            self.print_fn("Archived runs:")
            for idx, run in enumerate(archived_runs, start=1):
                self.print_fn(
                    f"  {idx}. {run.title} [{run.run_id}] | "
                    f"last_show={run.last_show_date or '—'} | "
                    f"archived={_format_ts(run.archived_at_ms)} | "
                    f"report={run.report_path or '—'}"
                )
            pick = self.input_fn("Select archived run number (blank to go back): ").strip()
            if not pick or not pick.isdigit() or not (1 <= int(pick) <= len(archived_runs)):
                return None
            target = archived_runs[int(pick) - 1]
            action = self.input_fn(
                "Action: [1] View report / [2] Continue this run / [3] Start a new release (blank to cancel): "
            ).strip().lower()
            if action in {"1", "view", "view report"}:
                viewer = self._build_viewer(catalog)
                report_path = target.report_path or viewer.run_page_path(target.run_id)
                if not report_path.is_file():
                    res = viewer.build_run_page(target.run_id, force=True, include_archived=True)
                    if res.main_path is not None:
                        report_path = res.main_path
                url = report_path.resolve().as_uri()
                self.open_fn(url)
                self.print_fn(f"Opened report: {report_path}")
                return target
            if action in {"2", "continue"}:
                try:
                    continued = catalog.continue_run(target.run_id, now_ms=self.clock_ms())
                except RunCatalogError as exc:
                    self.print_fn(f"Could not continue run: {exc}")
                    return None
                self._safe_refresh_index(catalog)
                self.print_fn(f"Continued archived run: {continued.title} [{continued.run_id}].")
                return continued
            if action in {"3", "new", "new release", "start a new release"}:
                raw_link = target.link or self.input_fn("Paste District movie link for new release: ").strip()
                try:
                    parsed = parse_movie_link(raw_link)
                except WatchlistError as exc:
                    self.print_fn(f"Invalid movie link: {exc}")
                    return None
                return self._create_new_release_from_link(
                    catalog, parsed, previous_run_id=target.run_id
                )
            return None

    def change_mode_action(self) -> ScanModeSpec | None:
        """Select and persist scan mode: More snapshots / Balanced / More movies."""
        modes = list(SCAN_MODES.values())
        current = self._current_mode()
        self.print_fn(f"Current mode: {current.name}")
        for idx, spec in enumerate(modes, start=1):
            self.print_fn(
                f"  {idx}. {spec.name} (up to {spec.max_movie_pages} movie page(s), {spec.max_shows} show(s))"
            )
        pick = self.input_fn("Choose mode number (blank to cancel): ").strip()
        if not pick:
            return None
        if pick.isdigit() and 1 <= int(pick) <= len(modes):
            chosen = modes[int(pick) - 1]
        else:
            try:
                chosen = resolve_scan_mode(pick)
            except ValueError as exc:
                self.print_fn(f"Invalid mode: {exc}")
                return None
        saved = save_settings(chosen, self.paths.settings_path)
        self.print_fn(f"Mode updated to: {saved.name}")
        return saved

    def open_viewer_action(self) -> Path:
        """Open ``logs/multi/report/index.html``, rebuilding cleanly if missing."""
        with self._open_catalog() as catalog:
            viewer = self._build_viewer(catalog)
            index_path = viewer.index_path()
            if not index_path.is_file():
                self.print_fn("Viewer index missing — rebuilding cleanly...")
                viewer.safe_rebuild_after_sweep(force=True)
            url = index_path.resolve().as_uri()
            self.open_fn(url)
            self.print_fn(f"Opened viewer: {index_path}")
            return index_path

    def compute_start_plan(self) -> tuple[ScanPlan, list[WatchlistEntry]]:
        """Compute the pre-start ScanPlan for current ACTIVE runs and persisted mode."""
        return self.build_plan(load_watchlist(self.paths.watchlist_path))

    def build_plan(
        self,
        all_entries: Sequence[WatchlistEntry],
        *,
        include_run_id: str | None = None,
    ) -> tuple[ScanPlan, list[WatchlistEntry]]:
        """Plan ACTIVE runs (plus ``include_run_id``) without saving or loading anything."""
        mode = self._current_mode()
        entries_by_run = {e.run_id: e for e in all_entries}
        now_ms = self.clock_ms()
        with self._open_catalog() as catalog:
            active_runs = [
                r
                for r in catalog.list_live_runs()
                if (r.user_choice == USER_CHOICE_ACTIVE or r.run_id == include_run_id)
                and r.run_id in entries_by_run
            ]
            active_entries = [entries_by_run[r.run_id] for r in active_runs]
            if self.shows_provider is not None:
                planned_shows = self.shows_provider(active_runs, active_entries, now_ms)
            else:
                planned_shows = collect_planned_shows_from_db(
                    active_runs, active_entries, now_ms, catalog=catalog
                )
        plan = plan_scans(active_entries, planned_shows, mode, now_ms=now_ms)
        return plan, active_entries

    def build_picker_service(self, service_class: type[PickerService] = PickerService) -> PickerService:
        return service_class(
            open_catalog=self._open_catalog,
            watchlist_path=self.paths.watchlist_path,
            lock_factory=lambda: ExclusiveFileLock(self.paths.lock_path),
            load_page=self._load_counted_movie_page,
            build_plan=self.build_plan,
            default_settings={
                "wanted_rows": list(_DEFAULT_WANTED_ROWS),
                "seat_number_range": dict(_DEFAULT_SEAT_RANGE),
                "seats_together": 1,
                "alert_style": _DEFAULT_ALERT_STYLE,
            },
            clock_ms=self.clock_ms,
        )

    def open_picker_action(self, *, add: bool = False) -> int:
        """Run the local browser picker until it is closed or idle."""
        run_picker(self.build_picker_service(), open_fn=self.open_fn, print_fn=self.print_fn, add=add)
        return EXIT_OK

    def _acquire_tracker_lock(self, lock: ExclusiveFileLock) -> bool:
        """Retry briefly: the picker's status check holds the lock for an instant."""
        for attempt in range(5):
            if attempt:
                self.sleep_fn(0.4)
            if lock.acquire():
                return True
        return False

    def start_action(self, *, require_confirmation: bool = True) -> int:
        """Run pre-start plan check, acquire shared lock, and supervise sweep."""
        plan, active_entries = self.compute_start_plan()
        self.print_fn(format_plan_summary(plan, active_entries))

        if not plan.can_start:
            self.print_fn("Cannot start: plan status is TOO MUCH. Reduce movies/shows or switch mode.")
            return EXIT_ERROR

        if not active_entries:
            self.print_fn("No ACTIVE movies configured. Use 'Add movie' or 'Resume' first.")
            return EXIT_OK

        if require_confirmation:
            confirm = self.input_fn("Start scanning now? (y/N): ").strip().lower()
            if confirm not in {"y", "yes"}:
                self.print_fn("Start cancelled.")
                return EXIT_OK

        lock = ExclusiveFileLock(self.paths.lock_path)
        if not self._acquire_tracker_lock(lock):
            self.print_fn(
                f"Another tracker is already running, or the picker is loading a page "
                f"(lock held: {self.paths.lock_path}). "
                "Exiting cleanly without loading any page."
            )
            return EXIT_LOCKED

        self.print_fn(WINDOW_CLOSE_NOTE)
        try:
            mode = plan.mode
            if self.sweep_worker_factory is not None:
                worker_fn = self.sweep_worker_factory(mode)
            else:
                worker_fn = lambda: _run_subprocess_worker(  # noqa: E731
                    paths=self.paths,
                    mode=mode,
                    headless=self.headless,
                    once=self.once,
                )
            return supervise_worker(
                worker_fn,
                sleep_fn=self.sleep_fn,
                clock_fn=self.mono_clock_fn,
                print_fn=self.print_fn,
            )
        finally:
            lock.release()

    def run_menu(self) -> int:
        """Display the interactive menu loop."""
        self.print_fn("=== Multi-Movie Seat Tracker ===")
        self.print_fn(WINDOW_CLOSE_NOTE)
        while True:
            mode = self._current_mode()
            self.print_fn("")
            self.print_fn(f"Mode: {mode.name}")
            self.print_fn("1. Start")
            self.print_fn("2. Add movie")
            self.print_fn("3. Edit")
            self.print_fn("4. Pause")
            self.print_fn("5. Resume")
            self.print_fn("6. Stop and archive")
            self.print_fn("7. Archive list")
            self.print_fn("8. Change mode")
            self.print_fn("9. Open viewer")
            self.print_fn("10. Edit in terminal")
            self.print_fn("0. Exit")
            choice = self.input_fn("Select option: ").strip()

            if choice == "1":
                rc = self.start_action(require_confirmation=True)
                if rc in {EXIT_LOCKED, EXIT_BLOCKED, EXIT_SIGINT}:
                    return rc
            elif choice == "2":
                self.open_picker_action(add=True)
            elif choice == "3":
                self.open_picker_action()
            elif choice == "4":
                self.pause_action()
            elif choice == "5":
                self.resume_action()
            elif choice == "6":
                self.stop_and_archive_action()
            elif choice == "7":
                self.archive_list_action()
            elif choice == "8":
                self.change_mode_action()
            elif choice == "9":
                self.open_viewer_action()
            elif choice == "10":
                self.edit_movie_action()
            elif choice == "0":
                self.print_fn(f"Exiting. {WINDOW_CLOSE_NOTE}")
                return EXIT_OK
            else:
                self.print_fn("Unknown option. Enter a number from 0 to 10.")


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Multi-movie seat tracker launcher.")
    parser.add_argument(
        "--run",
        "--sweep",
        dest="run_direct",
        action="store_true",
        help="Bypass interactive menu and start supervised scanning directly.",
    )
    parser.add_argument(
        "--worker",
        action="store_true",
        help="Internal single sweep worker invoked by supervisor (expects parent lock).",
    )
    parser.add_argument(
        "--stop-with-stdin",
        action="store_true",
        help="Internal, with --worker: stop cleanly when stdin is closed (used by the desktop app).",
    )
    parser.add_argument("--picker", action="store_true", help="Open the local browser picker.")
    parser.add_argument("--mode", default=None, help="Scan mode override (more_snapshots/balanced/more_movies).")
    parser.add_argument("--watchlist", default=str(DEFAULT_WATCHLIST_PATH))
    parser.add_argument("--catalog", default=str(DEFAULT_CATALOG_PATH))
    parser.add_argument("--report-dir", default=str(DEFAULT_REPORT_DIR))
    parser.add_argument("--settings", default=str(DEFAULT_SETTINGS_PATH))
    parser.add_argument("--lock-file", default=str(DEFAULT_LOCK_PATH))
    parser.add_argument("--headless", action="store_true", default=True)
    parser.add_argument("--headed", dest="headless", action="store_false")
    parser.add_argument("--once", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    paths = TrackerPaths(
        multi_dir=Path(args.catalog).parent,
        watchlist_path=Path(args.watchlist),
        catalog_path=Path(args.catalog),
        report_dir=Path(args.report_dir),
        settings_path=Path(args.settings),
        lock_path=Path(args.lock_file),
    )
    if args.mode:
        save_settings(args.mode, paths.settings_path)

    if args.worker:
        mode = resolve_scan_mode(load_settings(paths.settings_path)["mode"])
        worker = _build_default_sweep_worker(
            paths,
            mode=mode,
            headless=args.headless,
            once=args.once,
        )
        if not args.stop_with_stdin:
            return worker()
        try:
            interrupt_when_stdin_closes()
            return worker()
        except KeyboardInterrupt:
            return EXIT_SIGINT

    launcher = MultiMovieLauncher(
        paths,
        headless=args.headless,
        once=args.once,
    )
    if args.picker:
        return launcher.open_picker_action()
    if args.run_direct:
        return launcher.start_action(require_confirmation=False)
    return launcher.run_menu()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
