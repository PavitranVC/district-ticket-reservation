"""Run catalog for the multi-movie read-only seat tracker.

Manages isolated per-release SQLite databases (reusing ``SeatTimelineStore``),
separate ``user_choice`` vs ``health`` tracking, heartbeats and offline gaps,
archive suggestions, re-release detection/linking, safe resumable archiving,
and strictly read-only import of existing seat history databases.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
import hashlib
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import tempfile
import time
from typing import Collection, Any, Callable, Iterable, Mapping, Sequence

from .scan_planner import (
    HOUR_MS,
    MAX_SEAT_READS_PER_HOUR,
    MAX_TOTAL_PAGE_LOADS_PER_HOUR,
)
from .seat_timeline import IST, PAST_GRACE_MS, SeatTimelineStore, _parse_show_start_ms
from .watchlist import make_movie_key, parse_movie_link


DEFAULT_MULTI_DIR = Path("logs") / "multi"
DEFAULT_CATALOG_PATH = DEFAULT_MULTI_DIR / "catalog.db"
DEFAULT_RUNS_DIR = DEFAULT_MULTI_DIR / "runs"
DEFAULT_REPORTS_DIR = DEFAULT_MULTI_DIR / "reports"
CATALOG_SCHEMA_VERSION = 1

USER_CHOICE_ACTIVE = "ACTIVE"
USER_CHOICE_PAUSED = "PAUSED"
USER_CHOICE_ARCHIVED = "ARCHIVED"
USER_CHOICES = (USER_CHOICE_ACTIVE, USER_CHOICE_PAUSED, USER_CHOICE_ARCHIVED)
LIVE_USER_CHOICES = (USER_CHOICE_ACTIVE, USER_CHOICE_PAUSED)

HEALTH_SCANNING = "SCANNING"
HEALTH_INTERRUPTED = "INTERRUPTED"
HEALTH_BLOCKED = "BLOCKED"
HEALTH_STATES = (HEALTH_SCANNING, HEALTH_INTERRUPTED, HEALTH_BLOCKED)

ARCHIVE_NONE = "NONE"
ARCHIVE_PENDING = "PENDING"
ARCHIVE_CHECKPOINTED = "CHECKPOINTED"
ARCHIVE_VACUUMED = "VACUUMED"
ARCHIVE_VERIFIED = "VERIFIED"
ARCHIVE_REPORT_BUILT = "REPORT_BUILT"
ARCHIVE_DONE = "DONE"
ARCHIVE_PHASES = (
    ARCHIVE_NONE,
    ARCHIVE_PENDING,
    ARCHIVE_CHECKPOINTED,
    ARCHIVE_VACUUMED,
    ARCHIVE_VERIFIED,
    ARCHIVE_REPORT_BUILT,
    ARCHIVE_DONE,
)
_ARCHIVE_PHASE_ORDER = {phase: idx for idx, phase in enumerate(ARCHIVE_PHASES)}

DEFAULT_HEARTBEAT_TIMEOUT_MS = 10 * 60 * 1000
EMPTY_SCAN_MIN_COUNT = 3
EMPTY_SCAN_MIN_SPAN_MS = 24 * 60 * 60 * 1000
CONTINUE_SUGGESTION_WINDOW_MS = 21 * 24 * 60 * 60 * 1000

INCOMPLETE_SHOW_LABEL = "ended, incomplete data"

# Outage (non-block) backoff, separate from the block escalation ladder.
FAILURE_BACKOFF_SEQUENCE_MS: tuple[int, ...] = tuple(m * 60_000 for m in (2, 4, 8, 16, 30))
FAILURE_PAUSE_THRESHOLD = 3

BLOCK_BACKOFF_SEQUENCE_MS: tuple[int, ...] = (
    30 * 60_000,   # 1st block: 30 minutes
    2 * HOUR_MS,   # 2nd block: 2 hours
    6 * HOUR_MS,   # 3rd+ block: 6 hours
)
HALF_SPEED_DURATION_MS = 24 * HOUR_MS

CORE_SEAT_TABLES = (
    "seat_layouts",
    "show_meta",
    "seat_keyframes",
    "seat_transitions",
    "sweep_runs",
    "fetch_log",
    "show_rollups",
)

_SAFE_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
_SAFE_CITY_RE = re.compile(r"[^a-z0-9]+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_DATE_COMPACT_RE = re.compile(r"^\d{8}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class RunCatalogError(RuntimeError):
    """Raised on invalid catalog operations, safety violations, or failed archiving."""


@dataclass(frozen=True)
class RunRecord:
    """Snapshot of a single movie release run row in ``catalog.db``."""

    run_id: str
    movie_key: str
    movie_id: str
    city: str
    title: str
    normalized_title: str
    link: str
    db_path: Path
    user_choice: str
    health: str
    health_reason: str
    health_updated_at_ms: int
    last_heartbeat_ms: int | None
    last_successful_scan_ms: int | None
    first_scan_ms: int | None
    last_show_date: str | None
    empty_scans_count: int
    empty_since_ms: int | None
    last_empty_scan_ms: int | None
    archive_state: str
    archive_error: str
    report_path: Path | None
    archived_at_ms: int | None
    cooldown_until_ms: int | None
    created_at_ms: int
    updated_at_ms: int

    @property
    def section(self) -> str:
        """Return ``'archive'`` for archived runs and ``'live'`` otherwise."""
        return "archive" if self.user_choice == USER_CHOICE_ARCHIVED else "live"

    def to_dict(self) -> dict[str, Any]:
        """Serialize this record to a JSON-compatible dictionary."""
        return {
            "run_id": self.run_id,
            "movie_key": self.movie_key,
            "movie_id": self.movie_id,
            "city": self.city,
            "title": self.title,
            "normalized_title": self.normalized_title,
            "link": self.link,
            "db_path": str(self.db_path),
            "user_choice": self.user_choice,
            "section": self.section,
            "health": self.health,
            "health_reason": self.health_reason,
            "health_updated_at_ms": self.health_updated_at_ms,
            "last_heartbeat_ms": self.last_heartbeat_ms,
            "last_successful_scan_ms": self.last_successful_scan_ms,
            "first_scan_ms": self.first_scan_ms,
            "last_show_date": self.last_show_date,
            "empty_scans_count": self.empty_scans_count,
            "empty_since_ms": self.empty_since_ms,
            "last_empty_scan_ms": self.last_empty_scan_ms,
            "archive_state": self.archive_state,
            "archive_error": self.archive_error,
            "report_path": str(self.report_path) if self.report_path is not None else None,
            "archived_at_ms": self.archived_at_ms,
            "cooldown_until_ms": self.cooldown_until_ms,
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
        }


@dataclass(frozen=True)
class ArchiveSuggestion:
    """Result of evaluating whether to suggest archiving a live run."""

    suggest: bool
    empty_scans_count: int
    empty_since_ms: int | None
    last_empty_scan_ms: int | None
    span_ms: int
    reason: str


@dataclass(frozen=True)
class AddMovieDecision:
    """Decision metadata returned when planning to add a movie to the catalog."""

    action: str  # "open_existing" | "prompt_archived" | "create_new"
    movie_key: str
    existing_run: RunRecord | None
    archived_runs: tuple[RunRecord, ...]
    suggested_choice: str | None  # "continue" | "new_release" | None
    possible_rerelease: bool
    related_candidates: tuple[RunRecord, ...]


@dataclass(frozen=True)
class ImportResult:
    """Verification summary returned after read-only import of an existing DB."""

    run: RunRecord
    source_path: Path
    dest_path: Path
    source_counts: dict[str, int]
    dest_counts: dict[str, int]
    integrity_check: str
    first_scan_ms: int | None
    last_scan_ms: int | None
    first_show_date: str | None
    last_show_date: str | None
    verified: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize import result for CLI or logging."""
        return {
            "run_id": self.run.run_id,
            "movie_key": self.run.movie_key,
            "user_choice": self.run.user_choice,
            "source_path": str(self.source_path),
            "dest_path": str(self.dest_path),
            "source_counts": dict(self.source_counts),
            "dest_counts": dict(self.dest_counts),
            "integrity_check": self.integrity_check,
            "first_scan_ms": self.first_scan_ms,
            "last_scan_ms": self.last_scan_ms,
            "first_show_date": self.first_show_date,
            "last_show_date": self.last_show_date,
            "verified": self.verified,
        }


@dataclass(frozen=True)
class GlobalBlockState:
    """Persisted global anti-bot block pause and half-speed recovery state."""

    block_count: int
    block_until_ms: int
    half_speed_until_ms: int
    last_block_reason: str
    last_block_at_ms: int
    last_block_alert_ms: int

    def is_blocked(self, now_ms: int) -> bool:
        """Return True while the global block pause is active."""
        return self.block_until_ms > 0 and int(now_ms) < self.block_until_ms

    def is_half_speed(self, now_ms: int) -> bool:
        """Return True during the 24h half-speed window after a block pause expires."""
        ts = int(now_ms)
        return self.half_speed_until_ms > 0 and self.block_until_ms <= ts < self.half_speed_until_ms

    def recovery_completed(self, now_ms: int) -> bool:
        """Return True once the escalation streak's 24h half-speed window has finished."""
        return (
            self.block_count > 0
            and self.half_speed_until_ms > 0
            and int(now_ms) >= self.half_speed_until_ms
        )


def _now_ms() -> int:
    return int(time.time() * 1000)


def normalize_title(title: str) -> str:
    """Normalize a movie title for case/punctuation-insensitive re-release checks."""
    cleaned = _NON_ALNUM_RE.sub(" ", str(title or "").lower())
    return " ".join(cleaned.split())


def _normalize_city_slug(city: str) -> str:
    raw = str(city or "").strip().lower()
    cleaned = _SAFE_CITY_RE.sub("_", raw).strip("_")
    return cleaned or "unknown"


def _normalize_date_compact(start_date: str | None, *, now_ms: int | None = None) -> str:
    if start_date is None or not str(start_date).strip():
        ts_sec = (_now_ms() if now_ms is None else int(now_ms)) / 1000.0
        return datetime.fromtimestamp(ts_sec, tz=IST).strftime("%Y%m%d")
    raw = str(start_date).strip()
    if _DATE_COMPACT_RE.match(raw):
        date(int(raw[0:4]), int(raw[4:6]), int(raw[6:8]))
        return raw
    if _ISO_DATE_RE.match(raw):
        parsed = date.fromisoformat(raw)
        return parsed.strftime("%Y%m%d")
    raise RunCatalogError(f"Invalid start_date {start_date!r}; expected YYYY-MM-DD or YYYYMMDD.")


def _validate_run_id(run_id: str) -> str:
    cleaned = str(run_id or "").strip()
    if not _SAFE_RUN_ID_RE.match(cleaned):
        raise RunCatalogError(
            f"Unsafe run_id {run_id!r}; expected lowercase alphanumeric, '_' or '-' only."
        )
    return cleaned


def generate_run_id(
    movie_id: str,
    city: str,
    start_date: str | None = None,
    *,
    suffix: str | None = None,
    now_ms: int | None = None,
) -> str:
    """Build a filesystem-safe unique run ID: ``mv<id>_<city>_<YYYYMMDD>_<suffix>``."""
    clean_id = str(movie_id or "").strip()
    if not clean_id.isdigit():
        raise RunCatalogError(f"Invalid movie_id {movie_id!r}; expected digits only.")
    city_slug = _normalize_city_slug(city)
    date_part = _normalize_date_compact(start_date, now_ms=now_ms)
    if suffix is None:
        short_suffix = secrets.token_hex(3)
    else:
        short_suffix = _SAFE_CITY_RE.sub("", str(suffix).strip().lower())
        if not short_suffix or len(short_suffix) > 16:
            raise RunCatalogError(f"Invalid run_id suffix {suffix!r}.")
    # Keep total length safely inside _SAFE_RUN_ID_RE (<= 128 chars).
    max_city_len = max(1, 128 - len(f"mv{clean_id}__{date_part}_{short_suffix}"))
    city_part = city_slug[:max_city_len].rstrip("_") or "unknown"
    return _validate_run_id(f"mv{clean_id}_{city_part}_{date_part}_{short_suffix}")


def _sqlite_ro_uri(db_path: Path) -> str:
    """Return a strict read-only SQLite file URI that handles Windows paths and spaces."""
    return f"{db_path.resolve().as_uri()}?mode=ro"


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def _parse_iso_date_end_ms(raw_date: str | None) -> int | None:
    if not raw_date or not _ISO_DATE_RE.match(raw_date.strip()):
        return None
    try:
        d = date.fromisoformat(raw_date.strip())
    except ValueError:
        return None
    dt = datetime(d.year, d.month, d.day, 23, 59, 59, 999000, tzinfo=IST)
    return int(dt.timestamp() * 1000)


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _read_db_table_counts(conn: sqlite3.Connection, tables: Sequence[str] = CORE_SEAT_TABLES) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in tables:
        if _table_exists(conn, table):
            row = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
            counts[table] = int(row["c"]) if row is not None else 0
    return counts


def _extract_db_metadata(conn: sqlite3.Connection) -> dict[str, Any]:
    first_scan_ms: int | None = None
    last_scan_ms: int | None = None
    first_show_date: str | None = None
    last_show_date: str | None = None
    movie_name: str | None = None

    scan_mins: list[int] = []
    scan_maxs: list[int] = []

    if _table_exists(conn, "seat_keyframes"):
        row = conn.execute(
            "SELECT MIN(captured_at_ms) AS mn, MAX(captured_at_ms) AS mx FROM seat_keyframes"
        ).fetchone()
        if row and row["mn"] is not None:
            scan_mins.append(int(row["mn"]))
        if row and row["mx"] is not None:
            scan_maxs.append(int(row["mx"]))

    if _table_exists(conn, "sweep_runs"):
        row = conn.execute(
            """
            SELECT MIN(started_at_ms) AS mn,
                   MAX(COALESCE(finished_at_ms, started_at_ms)) AS mx
            FROM sweep_runs
            """
        ).fetchone()
        if row and row["mn"] is not None:
            scan_mins.append(int(row["mn"]))
        if row and row["mx"] is not None:
            scan_maxs.append(int(row["mx"]))

    if scan_mins:
        first_scan_ms = min(scan_mins)
    if scan_maxs:
        last_scan_ms = max(scan_maxs)

    if _table_exists(conn, "show_meta"):
        row = conn.execute(
            "SELECT MIN(show_date) AS mn_d, MAX(show_date) AS mx_d FROM show_meta WHERE show_date != ''"
        ).fetchone()
        if row and row["mn_d"]:
            first_show_date = str(row["mn_d"])
        if row and row["mx_d"]:
            last_show_date = str(row["mx_d"])
        name_row = conn.execute(
            "SELECT movie_name FROM show_meta WHERE movie_name != '' ORDER BY first_seen_ms ASC LIMIT 1"
        ).fetchone()
        if name_row and name_row["movie_name"]:
            movie_name = str(name_row["movie_name"])

    return {
        "first_scan_ms": first_scan_ms,
        "last_scan_ms": last_scan_ms,
        "first_show_date": first_show_date,
        "last_show_date": last_show_date,
        "movie_name": movie_name,
    }


def _row_to_run(row: sqlite3.Row) -> RunRecord:
    return RunRecord(
        run_id=str(row["run_id"]),
        movie_key=str(row["movie_key"]),
        movie_id=str(row["movie_id"]),
        city=str(row["city"]),
        title=str(row["title"]),
        normalized_title=str(row["normalized_title"]),
        link=str(row["link"]),
        db_path=Path(str(row["db_path"])),
        user_choice=str(row["user_choice"]),
        health=str(row["health"]),
        health_reason=str(row["health_reason"]),
        health_updated_at_ms=int(row["health_updated_at_ms"]),
        last_heartbeat_ms=int(row["last_heartbeat_ms"]) if row["last_heartbeat_ms"] is not None else None,
        last_successful_scan_ms=(
            int(row["last_successful_scan_ms"]) if row["last_successful_scan_ms"] is not None else None
        ),
        first_scan_ms=int(row["first_scan_ms"]) if row["first_scan_ms"] is not None else None,
        last_show_date=str(row["last_show_date"]) if row["last_show_date"] else None,
        empty_scans_count=int(row["empty_scans_count"]),
        empty_since_ms=int(row["empty_since_ms"]) if row["empty_since_ms"] is not None else None,
        last_empty_scan_ms=int(row["last_empty_scan_ms"]) if row["last_empty_scan_ms"] is not None else None,
        archive_state=str(row["archive_state"]),
        archive_error=str(row["archive_error"]),
        report_path=Path(str(row["report_path"])) if row["report_path"] else None,
        archived_at_ms=int(row["archived_at_ms"]) if row["archived_at_ms"] is not None else None,
        cooldown_until_ms=int(row["cooldown_until_ms"]) if row["cooldown_until_ms"] is not None else None,
        created_at_ms=int(row["created_at_ms"]),
        updated_at_ms=int(row["updated_at_ms"]),
    )


def _truncate_error(exc: BaseException, limit: int = 500) -> str:
    msg = f"{type(exc).__name__}: {exc}".strip()
    return msg if len(msg) <= limit else msg[: limit - 3] + "..."


class RunCatalog:
    """SQLite-backed catalog of isolated movie release runs."""

    def __init__(
        self,
        catalog_path: str | Path = DEFAULT_CATALOG_PATH,
        *,
        runs_dir: str | Path | None = None,
        reports_dir: str | Path | None = None,
    ) -> None:
        self.catalog_path = Path(catalog_path)
        self.catalog_path.parent.mkdir(parents=True, exist_ok=True)
        self.runs_dir = Path(runs_dir) if runs_dir is not None else (self.catalog_path.parent / "runs")
        self.reports_dir = (
            Path(reports_dir) if reports_dir is not None else (self.catalog_path.parent / "reports")
        )
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.catalog_path), timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def __enter__(self) -> RunCatalog:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the catalog SQLite connection cleanly."""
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
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runs (
                    run_id                  TEXT PRIMARY KEY,
                    movie_key               TEXT NOT NULL,
                    movie_id                TEXT NOT NULL,
                    city                    TEXT NOT NULL,
                    title                   TEXT NOT NULL,
                    normalized_title        TEXT NOT NULL,
                    link                    TEXT NOT NULL DEFAULT '',
                    db_path                 TEXT NOT NULL UNIQUE,
                    user_choice             TEXT NOT NULL
                        CHECK (user_choice IN ('ACTIVE', 'PAUSED', 'ARCHIVED')),
                    health                  TEXT NOT NULL
                        CHECK (health IN ('SCANNING', 'INTERRUPTED', 'BLOCKED')),
                    health_reason           TEXT NOT NULL DEFAULT '',
                    health_updated_at_ms    INTEGER NOT NULL,
                    last_heartbeat_ms       INTEGER,
                    last_successful_scan_ms INTEGER,
                    first_scan_ms           INTEGER,
                    last_show_date          TEXT,
                    empty_scans_count       INTEGER NOT NULL DEFAULT 0,
                    empty_since_ms          INTEGER,
                    last_empty_scan_ms      INTEGER,
                    archive_state           TEXT NOT NULL DEFAULT 'NONE'
                        CHECK (archive_state IN (
                            'NONE', 'PENDING', 'CHECKPOINTED', 'VACUUMED',
                            'VERIFIED', 'REPORT_BUILT', 'DONE'
                        )),
                    archive_error           TEXT NOT NULL DEFAULT '',
                    report_path             TEXT,
                    archived_at_ms          INTEGER,
                    cooldown_until_ms       INTEGER,
                    created_at_ms           INTEGER NOT NULL,
                    updated_at_ms           INTEGER NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_one_live_per_key
                    ON runs(movie_key)
                    WHERE user_choice IN ('ACTIVE', 'PAUSED');

                CREATE INDEX IF NOT EXISTS idx_runs_movie_key
                    ON runs(movie_key);
                CREATE INDEX IF NOT EXISTS idx_runs_normalized_title
                    ON runs(normalized_title);
                CREATE INDEX IF NOT EXISTS idx_runs_choice_health
                    ON runs(user_choice, health);

                CREATE TABLE IF NOT EXISTS run_gaps (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id        TEXT NOT NULL REFERENCES runs(run_id),
                    started_at_ms INTEGER NOT NULL,
                    ended_at_ms   INTEGER,
                    reason        TEXT NOT NULL DEFAULT 'unknown',
                    created_at_ms INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_run_gaps_run
                    ON run_gaps(run_id, started_at_ms);

                CREATE TABLE IF NOT EXISTS related_runs (
                    run_id_a      TEXT NOT NULL REFERENCES runs(run_id),
                    run_id_b      TEXT NOT NULL REFERENCES runs(run_id),
                    relation      TEXT NOT NULL DEFAULT 'rerelease',
                    note          TEXT NOT NULL DEFAULT '',
                    created_at_ms INTEGER NOT NULL,
                    PRIMARY KEY (run_id_a, run_id_b),
                    CHECK (run_id_a < run_id_b)
                );

                CREATE TABLE IF NOT EXISTS run_show_flags (
                    run_id          TEXT NOT NULL REFERENCES runs(run_id),
                    show_key        TEXT NOT NULL,
                    show_date       TEXT NOT NULL DEFAULT '',
                    show_time       TEXT NOT NULL DEFAULT '',
                    status_label    TEXT NOT NULL,
                    incomplete_data INTEGER NOT NULL DEFAULT 1,
                    reason          TEXT NOT NULL DEFAULT '',
                    gap_start_ms    INTEGER,
                    gap_end_ms      INTEGER,
                    flagged_at_ms   INTEGER NOT NULL,
                    PRIMARY KEY (run_id, show_key)
                );

                -- Schema hook for Task 3 page-load counters and rate/cooldown tracking.
                CREATE TABLE IF NOT EXISTS run_page_loads (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id       TEXT REFERENCES runs(run_id),
                    loaded_at_ms INTEGER NOT NULL,
                    kind         TEXT NOT NULL DEFAULT '',
                    outcome      TEXT NOT NULL DEFAULT '',
                    status_code  INTEGER,
                    note         TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_run_page_loads_ts
                    ON run_page_loads(loaded_at_ms);

                CREATE TABLE IF NOT EXISTS run_scan_state (
                    run_id               TEXT PRIMARY KEY REFERENCES runs(run_id),
                    baseline_done        INTEGER,
                    movie_failures       INTEGER NOT NULL DEFAULT 0,
                    movie_retry_after_ms INTEGER NOT NULL DEFAULT 0,
                    archive_fingerprint  TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS run_shows (
                    run_id          TEXT NOT NULL REFERENCES runs(run_id),
                    show_key        TEXT NOT NULL,
                    first_listed_ms INTEGER NOT NULL,
                    exempt_new      INTEGER NOT NULL,
                    PRIMARY KEY (run_id, show_key)
                );

                CREATE TABLE IF NOT EXISTS listed_shows (
                    movie_key     TEXT NOT NULL,
                    show_key      TEXT NOT NULL,
                    show_date     TEXT NOT NULL,
                    theatre       TEXT NOT NULL,
                    format        TEXT NOT NULL,
                    show_time     TEXT NOT NULL,
                    availability  TEXT NOT NULL,
                    payload       TEXT NOT NULL,
                    first_seen_ms INTEGER NOT NULL,
                    last_seen_ms  INTEGER NOT NULL,
                    listed_now    INTEGER NOT NULL,
                    PRIMARY KEY (movie_key, show_key)
                );

                CREATE TABLE IF NOT EXISTS refresh_requests (
                    movie_key       TEXT PRIMARY KEY,
                    run_id          TEXT NOT NULL,
                    requested_at_ms INTEGER NOT NULL,
                    status          TEXT NOT NULL,
                    finished_at_ms  INTEGER,
                    message         TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS listed_dates (
                    movie_key    TEXT NOT NULL,
                    show_date    TEXT NOT NULL,
                    last_read_ms INTEGER,
                    stale        INTEGER NOT NULL,
                    visible      INTEGER NOT NULL,
                    PRIMARY KEY (movie_key, show_date)
                );
                """
            )
            # Added after run_scan_state already existed in saved catalogs.
            columns = {r[1] for r in self._conn.execute("PRAGMA table_info(run_scan_state)")}
            if "listing_done" not in columns:
                self._conn.execute(
                    "ALTER TABLE run_scan_state ADD COLUMN listing_done INTEGER NOT NULL DEFAULT 0"
                )
            self._conn.execute(
                """
                INSERT INTO schema_meta (key, value)
                VALUES ('schema_version', ?)
                ON CONFLICT(key) DO NOTHING
                """,
                (str(CATALOG_SCHEMA_VERSION),),
            )

    # ------------------------------------------------------------------
    # Persisted scan state: listed shows, interruptions and failure backoff
    # ------------------------------------------------------------------

    def _set_scan_state(self, run_id: str, **values: Any) -> None:
        with self._conn:
            self._conn.execute("INSERT OR IGNORE INTO run_scan_state (run_id) VALUES (?)", (run_id,))
            for column, value in values.items():
                self._conn.execute(
                    f"UPDATE run_scan_state SET {column} = ? WHERE run_id = ?", (value, run_id)
                )

    def _get_scan_state(self, run_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM run_scan_state WHERE run_id = ?", (run_id,)
        ).fetchone()

    def is_new_show_baseline(self, run: RunRecord, now_ms: int, gap_threshold_ms: int) -> bool:
        """True when shows first listed by this scan must NOT count as new.

        That is the run's first successful scan, or the first one after an interruption.
        ``run`` must be read before the scan outcome is recorded.
        """
        state = self._get_scan_state(run.run_id)
        baseline_done = state["baseline_done"] if state is not None else None
        if baseline_done is None:
            baseline_done = run.health_reason == "imported"
        if not baseline_done:
            return True
        if (
            run.health != HEALTH_SCANNING
            and run.last_heartbeat_ms is not None
            and now_ms - run.last_heartbeat_ms >= gap_threshold_ms
        ):
            return True
        if run.last_successful_scan_ms is None:
            return False
        row = self._conn.execute(
            """
            SELECT 1 FROM run_gaps
            WHERE run_id = ?
              AND (ended_at_ms IS NULL OR ended_at_ms > ?)
              AND COALESCE(ended_at_ms, ?) - started_at_ms >= ?
            LIMIT 1
            """,
            (run.run_id, run.last_successful_scan_ms, int(now_ms), int(gap_threshold_ms)),
        ).fetchone()
        return row is not None

    def get_listed_shows(self, run_id: str) -> dict[str, tuple[int, bool]]:
        """Read-only: ``{show_key: (first_listed_ms, exempt_from_new)}``."""
        rows = self._conn.execute(
            "SELECT show_key, first_listed_ms, exempt_new FROM run_shows WHERE run_id = ?", (run_id,)
        ).fetchall()
        return {r["show_key"]: (int(r["first_listed_ms"]), bool(r["exempt_new"])) for r in rows}

    def record_listed_shows(
        self,
        run_id: str,
        known_first_seen: Mapping[str, int | None],
        *,
        now_ms: int,
        baseline: bool,
        exempt: Collection[str] = (),
    ) -> dict[str, tuple[int, bool]]:
        """Save when each show was first listed; never overwrites an existing record.

        ``known_first_seen`` maps show_key to the run DB's first-seen time (or ``None``).
        Returns ``{show_key: (first_listed_ms, exempt_from_new)}``.
        """
        with self._conn:
            for show_key, seen_ms in known_first_seen.items():
                self._conn.execute(
                    "INSERT OR IGNORE INTO run_shows VALUES (?, ?, ?, ?)",
                    (
                        run_id,
                        show_key,
                        int(now_ms if seen_ms is None else seen_ms),
                        1 if (baseline or seen_ms is not None or show_key in exempt) else 0,
                    ),
                )
        self._set_scan_state(run_id, baseline_done=1)
        return self.get_listed_shows(run_id)

    # ------------------------------------------------------------------
    # Full show listing per movie (every theatre and date, chosen or not)
    # ------------------------------------------------------------------

    def save_listing(
        self,
        movie_key: str,
        shows: Sequence[Mapping[str, Any]],
        *,
        read_dates: Collection[str],
        unread_dates: Collection[str] = (),
        all_visible_known: bool = True,
        now_ms: int,
    ) -> None:
        """Replace the list of each date read; other dates keep their old list."""
        with self._conn:
            for show_date in read_dates:
                self._conn.execute(
                    "UPDATE listed_shows SET listed_now = 0 WHERE movie_key = ? AND show_date = ?",
                    (movie_key, show_date),
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO listed_dates VALUES (?, ?, ?, 0, 1)",
                    (movie_key, show_date, int(now_ms)),
                )
            for show in shows:
                if str(show.get("show_date") or "") not in read_dates:
                    continue
                self._conn.execute(
                    """
                    INSERT INTO listed_shows VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    ON CONFLICT(movie_key, show_key) DO UPDATE SET
                        show_date = excluded.show_date, theatre = excluded.theatre,
                        format = excluded.format, show_time = excluded.show_time,
                        availability = excluded.availability, payload = excluded.payload,
                        last_seen_ms = excluded.last_seen_ms, listed_now = 1
                    """,
                    (
                        movie_key,
                        str(show["show_key"]),
                        str(show.get("show_date") or ""),
                        str(show.get("theatre_name") or ""),
                        str(show.get("format_label") or ""),
                        str(show.get("show_time") or ""),
                        str(show.get("is_available", "1")),
                        json.dumps(dict(show)),
                        int(now_ms),
                        int(now_ms),
                    ),
                )
            for show_date in unread_dates:
                self._conn.execute(
                    """
                    INSERT INTO listed_dates VALUES (?, ?, NULL, 1, 1)
                    ON CONFLICT(movie_key, show_date) DO UPDATE SET stale = 1, visible = 1
                    """,
                    (movie_key, show_date),
                )
            if all_visible_known and not unread_dates:
                for show_date in set(self.get_listing_dates(movie_key)) - set(read_dates):
                    for table, column in (("listed_dates", "visible"), ("listed_shows", "listed_now")):
                        self._conn.execute(
                            f"UPDATE {table} SET {column} = 0 WHERE movie_key = ? AND show_date = ?",
                            (movie_key, show_date),
                        )

    def mark_listing_stale(self, movie_key: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE listed_dates SET stale = 1 WHERE movie_key = ? AND visible = 1", (movie_key,)
            )

    def get_listing_dates(self, movie_key: str) -> dict[str, dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM listed_dates WHERE movie_key = ?", (movie_key,)
        ).fetchall()
        return {
            r["show_date"]: {
                "last_read_ms": r["last_read_ms"],
                "stale": bool(r["stale"]),
                "visible": bool(r["visible"]),
            }
            for r in rows
        }

    def get_listing(self, movie_key: str) -> list[dict[str, Any]]:
        """Every saved show of a movie, with ``listed_now``, ``stale`` and seen times."""
        dates = self.get_listing_dates(movie_key)
        rows = self._conn.execute(
            "SELECT * FROM listed_shows WHERE movie_key = ? ORDER BY show_date, show_time, show_key",
            (movie_key,),
        ).fetchall()
        return [
            {
                **json.loads(r["payload"]),
                "listed_now": bool(r["listed_now"]),
                "stale": dates.get(r["show_date"], {}).get("stale", False),
                "first_seen_ms": int(r["first_seen_ms"]),
                "last_seen_ms": int(r["last_seen_ms"]),
            }
            for r in rows
        ]

    def has_full_listing(self, run_id: str) -> bool:
        """True once the runner has saved a full show listing for this run."""
        state = self._get_scan_state(run_id)
        return state is not None and bool(state["listing_done"])

    def set_full_listing_done(self, run_id: str) -> None:
        self._set_scan_state(run_id, listing_done=1)

    # ------------------------------------------------------------------
    # Refresh requests from the local picker (one row per movie)
    # ------------------------------------------------------------------

    def accept_refresh(
        self, movie_key: str, run_id: str, *, status: str, now_ms: int, min_interval_ms: int
    ) -> bool:
        """Atomically record a request, refusing one within ``min_interval_ms`` of the last."""
        self._conn.execute("BEGIN IMMEDIATE;")
        try:
            row = self._conn.execute(
                "SELECT requested_at_ms FROM refresh_requests WHERE movie_key = ?", (movie_key,)
            ).fetchone()
            if row is not None and now_ms - int(row["requested_at_ms"]) < min_interval_ms:
                self._conn.execute("ROLLBACK;")
                return False
            self._conn.execute(
                "INSERT OR REPLACE INTO refresh_requests VALUES (?, ?, ?, ?, NULL, '')",
                (movie_key, run_id, int(now_ms), status),
            )
            self._conn.execute("COMMIT;")
            return True
        except Exception:
            self._conn.execute("ROLLBACK;")
            raise

    def get_refresh(self, movie_key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM refresh_requests WHERE movie_key = ?", (movie_key,)
        ).fetchone()
        return None if row is None else dict(row)

    def get_queued_refreshes(self) -> dict[str, str]:
        """``{run_id: movie_key}`` for requests the worker still has to serve."""
        rows = self._conn.execute(
            "SELECT run_id, movie_key FROM refresh_requests WHERE status = 'queued'"
        ).fetchall()
        return {r["run_id"]: r["movie_key"] for r in rows}

    def set_refresh_status(self, movie_key: str, status: str, *, now_ms: int, message: str = "") -> None:
        finished = int(now_ms) if status in {"done", "failed"} else None
        with self._conn:
            self._conn.execute(
                "UPDATE refresh_requests SET status = ?, finished_at_ms = ?, message = ? WHERE movie_key = ?",
                (status, finished, message, movie_key),
            )

    def get_movie_retry_after_ms(self, run_id: str) -> int:
        state = self._get_scan_state(run_id)
        return int(state["movie_retry_after_ms"]) if state is not None else 0

    def record_movie_load_result(self, run_id: str, *, ok: bool, now_ms: int) -> None:
        """Back off a failing movie page per run: 2, 4, 8, 16, then 30 minutes."""
        if ok:
            self._set_scan_state(run_id, movie_failures=0, movie_retry_after_ms=0)
            return
        state = self._get_scan_state(run_id)
        failures = (int(state["movie_failures"]) if state is not None else 0) + 1
        delay = FAILURE_BACKOFF_SEQUENCE_MS[min(failures, len(FAILURE_BACKOFF_SEQUENCE_MS)) - 1]
        self._set_scan_state(run_id, movie_failures=failures, movie_retry_after_ms=int(now_ms) + delay)

    def get_failure_pause_until_ms(self) -> int:
        return self._get_meta_int("global_failure_pause_until_ms", 0)

    def record_load_failure(self, now_ms: int) -> int | None:
        """Count a failed load; after 3 in a row pause all loads. Returns the pause end."""
        streak = self._get_meta_int("global_failure_streak", 0) + 1
        items = {"global_failure_streak": str(streak)}
        until: int | None = None
        if streak >= FAILURE_PAUSE_THRESHOLD:
            count = self._get_meta_int("global_failure_pause_count", 0)
            delay = FAILURE_BACKOFF_SEQUENCE_MS[min(count, len(FAILURE_BACKOFF_SEQUENCE_MS) - 1)]
            until = int(now_ms) + delay
            items["global_failure_pause_count"] = str(count + 1)
            items["global_failure_pause_until_ms"] = str(until)
        with self._conn:
            self._set_meta_items_tx(items)
        return until

    def record_load_success(self) -> None:
        with self._conn:
            self._set_meta_items_tx(
                {
                    "global_failure_streak": "0",
                    "global_failure_pause_count": "0",
                    "global_failure_pause_until_ms": "0",
                }
            )

    def get_last_page_load_ms(self) -> int | None:
        row = self._conn.execute("SELECT MAX(loaded_at_ms) AS mx FROM run_page_loads").fetchone()
        return int(row["mx"]) if row is not None and row["mx"] is not None else None

    def set_page_load_time(self, load_id: int, loaded_at_ms: int) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE run_page_loads SET loaded_at_ms = ? WHERE id = ?",
                (int(loaded_at_ms), int(load_id)),
            )

    def resolve_run_db_path(self, run_id: str) -> Path:
        """Return the validated, isolated SQLite path for ``run_id`` inside ``runs_dir``."""
        safe_id = _validate_run_id(run_id)
        runs_root = self.runs_dir.resolve()
        candidate = (runs_root / f"{safe_id}.db").resolve()
        try:
            candidate.relative_to(runs_root)
        except ValueError as exc:
            raise RunCatalogError(f"Run DB path escapes runs_dir for {run_id!r}.") from exc
        return candidate

    def resolve_run_report_path(self, run_id: str) -> Path:
        """Return the validated final report path for ``run_id`` inside ``reports_dir``."""
        safe_id = _validate_run_id(run_id)
        reports_root = self.reports_dir.resolve()
        candidate = (reports_root / f"{safe_id}.html").resolve()
        try:
            candidate.relative_to(reports_root)
        except ValueError as exc:
            raise RunCatalogError(f"Run report path escapes reports_dir for {run_id!r}.") from exc
        return candidate

    def _allocate_unique_run_id(
        self,
        movie_id: str,
        city: str,
        start_date: str | None = None,
        *,
        suffix: str | None = None,
        now_ms: int | None = None,
    ) -> tuple[str, Path]:
        if suffix is not None:
            run_id = generate_run_id(movie_id, city, start_date, suffix=suffix, now_ms=now_ms)
            db_path = self.resolve_run_db_path(run_id)
            if self.get_run(run_id) is not None or db_path.exists():
                raise RunCatalogError(f"Run ID or DB already exists: {run_id!r}.")
            return run_id, db_path

        for _ in range(16):
            run_id = generate_run_id(movie_id, city, start_date, now_ms=now_ms)
            db_path = self.resolve_run_db_path(run_id)
            if self.get_run(run_id) is None and not db_path.exists():
                return run_id, db_path
        raise RunCatalogError("Failed to allocate a unique run_id after 16 attempts.")

    def _init_empty_run_db(self, db_path: Path) -> None:
        with SeatTimelineStore(db_path):
            pass

    def get_run(self, run_id: str) -> RunRecord | None:
        """Fetch a single run by ID, or ``None`` if absent."""
        row = self._conn.execute("SELECT * FROM runs WHERE run_id = ?", (str(run_id),)).fetchone()
        return _row_to_run(row) if row is not None else None

    def _require_run(self, run_id: str) -> RunRecord:
        record = self.get_run(run_id)
        if record is None:
            raise RunCatalogError(f"Unknown run_id: {run_id!r}.")
        return record

    def list_runs(
        self,
        *,
        section: str | None = None,
        movie_key: str | None = None,
    ) -> list[RunRecord]:
        """List runs, optionally filtered by ``section`` (``'live'``/``'archive'``) and ``movie_key``."""
        clauses: list[str] = []
        params: list[Any] = []
        if section == "live":
            clauses.append("user_choice IN ('ACTIVE', 'PAUSED')")
        elif section == "archive":
            clauses.append("user_choice = 'ARCHIVED'")
        elif section is not None:
            raise RunCatalogError(f"Invalid section {section!r}; expected 'live', 'archive', or None.")

        if movie_key is not None:
            clauses.append("movie_key = ?")
            params.append(str(movie_key))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM runs {where_sql} ORDER BY created_at_ms DESC, run_id DESC",
            params,
        ).fetchall()
        return [_row_to_run(r) for r in rows]

    def list_live_runs(self) -> list[RunRecord]:
        """Return all runs in the Live section (``ACTIVE`` or ``PAUSED``)."""
        return self.list_runs(section="live")

    def list_archived_runs(self) -> list[RunRecord]:
        """Return all runs in the Archive section (``ARCHIVED``)."""
        return self.list_runs(section="archive")

    def _latest_reference_ms(self, run: RunRecord) -> int | None:
        candidates: list[int] = []
        if run.last_successful_scan_ms is not None:
            candidates.append(run.last_successful_scan_ms)
        show_end_ms = _parse_iso_date_end_ms(run.last_show_date)
        if show_end_ms is not None:
            candidates.append(show_end_ms)
        return max(candidates) if candidates else None

    def _sort_archived_newest(self, runs: Iterable[RunRecord]) -> list[RunRecord]:
        def _key(run: RunRecord) -> tuple[int, int, int, str]:
            ref = self._latest_reference_ms(run) or 0
            arch = run.archived_at_ms or 0
            return (ref, arch, run.created_at_ms, run.run_id)

        return sorted(runs, key=_key, reverse=True)

    def _resolve_movie_identity(
        self,
        *,
        movie_id: str | None = None,
        city: str | None = None,
        link: str | None = None,
    ) -> tuple[str, str, str, str]:
        canonical_link = ""
        if link:
            parsed = parse_movie_link(link)
            canonical_link = parsed.canonical_url
            resolved_id = parsed.movie_id
            resolved_city = parsed.city
            if movie_id is not None and str(movie_id).strip() != resolved_id:
                raise RunCatalogError(
                    f"movie_id {movie_id!r} does not match link MV id {resolved_id!r}."
                )
            if city is not None and str(city).strip().lower() != resolved_city:
                raise RunCatalogError(
                    f"city {city!r} does not match link city {resolved_city!r}."
                )
        else:
            if not movie_id or not str(movie_id).strip().isdigit():
                raise RunCatalogError(f"Invalid movie_id {movie_id!r}; expected digits.")
            resolved_id = str(movie_id).strip()
            resolved_city = str(city or "unknown").strip().lower() or "unknown"
        movie_key = make_movie_key(resolved_id, resolved_city)
        return resolved_id, resolved_city, movie_key, canonical_link

    def plan_add_movie(
        self,
        *,
        title: str,
        movie_id: str | None = None,
        city: str | None = None,
        link: str | None = None,
        now_ms: int | None = None,
    ) -> AddMovieDecision:
        """Inspect existing runs before adding a movie key.

        Never creates duplicates and never silently chooses between continuing
        an archived run and starting a new release.
        """
        resolved_id, _resolved_city, movie_key, _canonical_link = self._resolve_movie_identity(
            movie_id=movie_id, city=city, link=link
        )
        norm_title = normalize_title(title)
        ref_now = _now_ms() if now_ms is None else int(now_ms)

        same_key_runs = self.list_runs(movie_key=movie_key)
        live = [r for r in same_key_runs if r.user_choice in LIVE_USER_CHOICES]
        archived = self._sort_archived_newest(
            [r for r in same_key_runs if r.user_choice == USER_CHOICE_ARCHIVED]
        )

        related_rows = self._conn.execute(
            """
            SELECT * FROM runs
            WHERE normalized_title = ? AND movie_id != ?
            ORDER BY created_at_ms DESC, run_id DESC
            """,
            (norm_title, resolved_id),
        ).fetchall() if norm_title else []
        related_candidates = tuple(_row_to_run(r) for r in related_rows)
        possible_rerelease = bool(related_candidates)

        if live:
            return AddMovieDecision(
                action="open_existing",
                movie_key=movie_key,
                existing_run=live[0],
                archived_runs=tuple(archived),
                suggested_choice=None,
                possible_rerelease=possible_rerelease,
                related_candidates=related_candidates,
            )

        if archived:
            latest = archived[0]
            latest_ref_ms = self._latest_reference_ms(latest)
            if latest_ref_ms is not None and (ref_now - latest_ref_ms) <= CONTINUE_SUGGESTION_WINDOW_MS:
                suggested = "continue"
            else:
                suggested = "new_release"
            return AddMovieDecision(
                action="prompt_archived",
                movie_key=movie_key,
                existing_run=None,
                archived_runs=tuple(archived),
                suggested_choice=suggested,
                possible_rerelease=possible_rerelease,
                related_candidates=related_candidates,
            )

        return AddMovieDecision(
            action="create_new",
            movie_key=movie_key,
            existing_run=None,
            archived_runs=(),
            suggested_choice=None,
            possible_rerelease=possible_rerelease,
            related_candidates=related_candidates,
        )

    def create_run(
        self,
        *,
        title: str,
        movie_id: str | None = None,
        city: str | None = None,
        link: str | None = None,
        start_date: str | None = None,
        user_choice: str = USER_CHOICE_ACTIVE,
        health: str = HEALTH_INTERRUPTED,
        health_reason: str = "not_started",
        suffix: str | None = None,
        now_ms: int | None = None,
    ) -> RunRecord:
        """Create a brand new isolated run and initialize its dedicated ``SeatTimelineStore`` DB."""
        if user_choice not in USER_CHOICES:
            raise RunCatalogError(f"Invalid user_choice {user_choice!r}.")
        if health not in HEALTH_STATES:
            raise RunCatalogError(f"Invalid health {health!r}.")
        clean_title = str(title or "").strip()
        if not clean_title:
            raise RunCatalogError("title must not be empty.")

        resolved_id, resolved_city, movie_key, canonical_link = self._resolve_movie_identity(
            movie_id=movie_id, city=city, link=link
        )
        if user_choice in LIVE_USER_CHOICES:
            existing_live = self._conn.execute(
                """
                SELECT run_id FROM runs
                WHERE movie_key = ? AND user_choice IN ('ACTIVE', 'PAUSED')
                LIMIT 1
                """,
                (movie_key,),
            ).fetchone()
            if existing_live is not None:
                raise RunCatalogError(
                    f"Live run already exists for movie_key {movie_key!r}: {existing_live['run_id']!r}."
                )

        ref_now = _now_ms() if now_ms is None else int(now_ms)
        run_id, db_path = self._allocate_unique_run_id(
            resolved_id, resolved_city, start_date, suffix=suffix, now_ms=ref_now
        )
        self._init_empty_run_db(db_path)

        archive_state = ARCHIVE_DONE if user_choice == USER_CHOICE_ARCHIVED else ARCHIVE_NONE
        archived_at = ref_now if user_choice == USER_CHOICE_ARCHIVED else None
        norm_title = normalize_title(clean_title)

        try:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO runs (
                        run_id, movie_key, movie_id, city, title, normalized_title,
                        link, db_path, user_choice, health, health_reason,
                        health_updated_at_ms, archive_state, archived_at_ms,
                        created_at_ms, updated_at_ms
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        movie_key,
                        resolved_id,
                        resolved_city,
                        clean_title,
                        norm_title,
                        canonical_link,
                        str(db_path),
                        user_choice,
                        health,
                        str(health_reason or ""),
                        ref_now,
                        archive_state,
                        archived_at,
                        ref_now,
                        ref_now,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise RunCatalogError(f"Failed to register run {run_id!r}: {exc}") from exc

        return self._require_run(run_id)

    def start_new_release(
        self,
        *,
        title: str,
        movie_id: str | None = None,
        city: str | None = None,
        link: str | None = None,
        start_date: str | None = None,
        previous_run_id: str | None = None,
        relation: str = "rerelease",
        note: str = "",
        suffix: str | None = None,
        now_ms: int | None = None,
    ) -> RunRecord:
        """Create a brand new release run and separate DB, optionally linking ``previous_run_id``."""
        if previous_run_id is not None:
            self._require_run(previous_run_id)
        new_run = self.create_run(
            title=title,
            movie_id=movie_id,
            city=city,
            link=link,
            start_date=start_date,
            user_choice=USER_CHOICE_ACTIVE,
            health=HEALTH_INTERRUPTED,
            health_reason="not_started",
            suffix=suffix,
            now_ms=now_ms,
        )
        if previous_run_id is not None:
            self.link_related_runs(
                previous_run_id,
                new_run.run_id,
                relation=relation,
                note=note,
                now_ms=now_ms,
            )
        return new_run

    def link_related_runs(
        self,
        run_id_a: str,
        run_id_b: str,
        *,
        relation: str = "rerelease",
        note: str = "",
        now_ms: int | None = None,
    ) -> None:
        """Record a symmetric link between two runs without ever merging their data."""
        self._require_run(run_id_a)
        self._require_run(run_id_b)
        if run_id_a == run_id_b:
            raise RunCatalogError("Cannot link a run to itself.")
        first, second = sorted((run_id_a, run_id_b))
        ref_now = _now_ms() if now_ms is None else int(now_ms)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO related_runs (run_id_a, run_id_b, relation, note, created_at_ms)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(run_id_a, run_id_b) DO UPDATE SET
                    relation = excluded.relation,
                    note = excluded.note
                """,
                (first, second, str(relation or "rerelease"), str(note or ""), ref_now),
            )

    def get_related_runs(self, run_id: str) -> list[dict[str, Any]]:
        """Return all runs linked to ``run_id`` with relation metadata."""
        self._require_run(run_id)
        rows = self._conn.execute(
            """
            SELECT run_id_a, run_id_b, relation, note, created_at_ms
            FROM related_runs
            WHERE run_id_a = ? OR run_id_b = ?
            ORDER BY created_at_ms ASC
            """,
            (run_id, run_id),
        ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            other_id = str(row["run_id_b"]) if str(row["run_id_a"]) == run_id else str(row["run_id_a"])
            other = self.get_run(other_id)
            results.append(
                {
                    "run_id": other_id,
                    "relation": str(row["relation"]),
                    "note": str(row["note"]),
                    "created_at_ms": int(row["created_at_ms"]),
                    "run": other,
                }
            )
        return results

    # ------------------------------------------------------------------
    # Explicit user/menu actions (ONLY methods allowed to change user_choice)
    # ------------------------------------------------------------------

    def pause_run(self, run_id: str, *, now_ms: int | None = None, reason: str = "paused") -> RunRecord:
        """Explicit user action: pause a live run without archiving or changing DB."""
        run = self._require_run(run_id)
        if run.user_choice == USER_CHOICE_ARCHIVED:
            raise RunCatalogError(f"Cannot pause archived run {run_id!r}; use continue_run() first.")
        ref_now = _now_ms() if now_ms is None else int(now_ms)
        new_health = HEALTH_BLOCKED if run.health == HEALTH_BLOCKED else HEALTH_INTERRUPTED
        new_reason = run.health_reason if run.health == HEALTH_BLOCKED else (reason or "paused")
        with self._conn:
            self._conn.execute(
                """
                UPDATE runs
                SET user_choice = ?,
                    health = ?,
                    health_reason = ?,
                    health_updated_at_ms = ?,
                    updated_at_ms = ?
                WHERE run_id = ?
                """,
                (USER_CHOICE_PAUSED, new_health, new_reason, ref_now, ref_now, run_id),
            )
            self._open_gap_if_none_tx(run_id, ref_now, reason or "paused", ref_now)
        return self._require_run(run_id)

    def resume_run(self, run_id: str, *, now_ms: int | None = None) -> RunRecord:
        """Explicit user action: resume a paused run, keeping the same run_id and DB."""
        run = self._require_run(run_id)
        if run.user_choice == USER_CHOICE_ARCHIVED:
            raise RunCatalogError(f"Cannot resume archived run {run_id!r}; use continue_run() instead.")
        ref_now = _now_ms() if now_ms is None else int(now_ms)
        with self._conn:
            self._conn.execute(
                """
                UPDATE runs
                SET user_choice = ?,
                    updated_at_ms = ?
                WHERE run_id = ?
                """,
                (USER_CHOICE_ACTIVE, ref_now, run_id),
            )
            self._close_open_gaps_tx(run_id, ref_now)
        return self._require_run(run_id)

    def continue_run(
        self,
        run_id: str,
        *,
        now_ms: int | None = None,
        gap_reason: str = "archived_then_continued",
    ) -> RunRecord:
        """Explicit user action: reactivate an archived run with the SAME run_id and DB."""
        run = self._require_run(run_id)
        if run.user_choice != USER_CHOICE_ARCHIVED:
            raise RunCatalogError(f"Run {run_id!r} is not archived (user_choice={run.user_choice!r}).")

        existing_live = self._conn.execute(
            """
            SELECT run_id FROM runs
            WHERE movie_key = ? AND user_choice IN ('ACTIVE', 'PAUSED') AND run_id != ?
            LIMIT 1
            """,
            (run.movie_key, run_id),
        ).fetchone()
        if existing_live is not None:
            raise RunCatalogError(
                f"Cannot continue {run_id!r}: live run {existing_live['run_id']!r} already exists "
                f"for {run.movie_key!r}."
            )

        ref_now = _now_ms() if now_ms is None else int(now_ms)
        gap_start = max(
            x
            for x in (
                run.archived_at_ms,
                run.last_heartbeat_ms,
                run.last_successful_scan_ms,
                run.created_at_ms,
            )
            if x is not None
        )
        gap_end = max(ref_now, gap_start)
        with self._conn:
            self._conn.execute(
                """
                UPDATE runs
                SET user_choice = ?,
                    health = ?,
                    health_reason = 'continued',
                    health_updated_at_ms = ?,
                    empty_scans_count = 0,
                    empty_since_ms = NULL,
                    last_empty_scan_ms = NULL,
                    archive_state = ?,
                    archive_error = '',
                    archived_at_ms = NULL,
                    updated_at_ms = ?
                WHERE run_id = ?
                """,
                (USER_CHOICE_ACTIVE, HEALTH_INTERRUPTED, ref_now, ARCHIVE_NONE, ref_now, run_id),
            )
            self._conn.execute(
                """
                INSERT INTO run_gaps (run_id, started_at_ms, ended_at_ms, reason, created_at_ms)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, gap_start, gap_end, (gap_reason or "unknown"), ref_now),
            )
        return self._require_run(run_id)

    # ------------------------------------------------------------------
    # Program health, heartbeats, gaps (NEVER touch user_choice)
    # ------------------------------------------------------------------

    def _open_gap_if_none_tx(
        self,
        run_id: str,
        started_at_ms: int,
        reason: str | None,
        created_at_ms: int,
    ) -> None:
        existing = self._conn.execute(
            "SELECT id FROM run_gaps WHERE run_id = ? AND ended_at_ms IS NULL LIMIT 1",
            (run_id,),
        ).fetchone()
        if existing is not None:
            return
        clean_reason = str(reason).strip() if reason and str(reason).strip() else "unknown"
        self._conn.execute(
            """
            INSERT INTO run_gaps (run_id, started_at_ms, ended_at_ms, reason, created_at_ms)
            VALUES (?, ?, NULL, ?, ?)
            """,
            (run_id, int(started_at_ms), clean_reason, int(created_at_ms)),
        )

    def _close_open_gaps_tx(self, run_id: str, ended_at_ms: int) -> int:
        cur = self._conn.execute(
            """
            UPDATE run_gaps
            SET ended_at_ms = CASE WHEN ? < started_at_ms THEN started_at_ms ELSE ? END
            WHERE run_id = ? AND ended_at_ms IS NULL
            """,
            (int(ended_at_ms), int(ended_at_ms), run_id),
        )
        return int(cur.rowcount)

    def record_gap(
        self,
        run_id: str,
        *,
        started_at_ms: int,
        ended_at_ms: int | None = None,
        reason: str | None = "unknown",
        now_ms: int | None = None,
    ) -> int:
        """Record an explicit scanning gap in ``run_gaps`` (defaults reason to ``'unknown'``)."""
        self._require_run(run_id)
        ref_now = _now_ms() if now_ms is None else int(now_ms)
        start_val = int(started_at_ms)
        end_val = None if ended_at_ms is None else max(start_val, int(ended_at_ms))
        clean_reason = str(reason).strip() if reason and str(reason).strip() else "unknown"
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO run_gaps (run_id, started_at_ms, ended_at_ms, reason, created_at_ms)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, start_val, end_val, clean_reason, ref_now),
            )
        return int(cur.lastrowid)

    def list_gaps(self, run_id: str) -> list[dict[str, Any]]:
        """List all recorded gaps for ``run_id`` in chronological order."""
        self._require_run(run_id)
        rows = self._conn.execute(
            """
            SELECT id, run_id, started_at_ms, ended_at_ms, reason, created_at_ms
            FROM run_gaps
            WHERE run_id = ?
            ORDER BY started_at_ms ASC, id ASC
            """,
            (run_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_heartbeat(
        self,
        run_id: str,
        *,
        now_ms: int | None = None,
        reason: str = "",
    ) -> RunRecord:
        """Update heartbeat and mark health ``SCANNING``. Never alters ``user_choice``."""
        self._require_run(run_id)
        ref_now = _now_ms() if now_ms is None else int(now_ms)
        with self._conn:
            self._conn.execute(
                """
                UPDATE runs
                SET health = ?,
                    health_reason = ?,
                    health_updated_at_ms = ?,
                    last_heartbeat_ms = ?,
                    updated_at_ms = ?
                WHERE run_id = ?
                """,
                (HEALTH_SCANNING, str(reason or ""), ref_now, ref_now, ref_now, run_id),
            )
            self._close_open_gaps_tx(run_id, ref_now)
        return self._require_run(run_id)

    def mark_interrupted(
        self,
        run_id: str,
        *,
        reason: str | None = "unknown",
        now_ms: int | None = None,
        gap_started_at_ms: int | None = None,
    ) -> RunRecord:
        """Mark run health ``INTERRUPTED`` and open a gap. Never alters ``user_choice``."""
        run = self._require_run(run_id)
        ref_now = _now_ms() if now_ms is None else int(now_ms)
        clean_reason = str(reason).strip() if reason and str(reason).strip() else "unknown"
        gap_start = (
            int(gap_started_at_ms)
            if gap_started_at_ms is not None
            else (run.last_heartbeat_ms if run.last_heartbeat_ms is not None else ref_now)
        )
        with self._conn:
            self._conn.execute(
                """
                UPDATE runs
                SET health = ?,
                    health_reason = ?,
                    health_updated_at_ms = ?,
                    updated_at_ms = ?
                WHERE run_id = ?
                """,
                (HEALTH_INTERRUPTED, clean_reason, ref_now, ref_now, run_id),
            )
            self._open_gap_if_none_tx(run_id, gap_start, clean_reason, ref_now)
        return self._require_run(run_id)

    def mark_blocked(
        self,
        run_id: str,
        *,
        reason: str | None = "blocked",
        now_ms: int | None = None,
        cooldown_until_ms: int | None = None,
    ) -> RunRecord:
        """Mark run health ``BLOCKED`` and open a gap. Never alters ``user_choice``."""
        run = self._require_run(run_id)
        ref_now = _now_ms() if now_ms is None else int(now_ms)
        clean_reason = str(reason).strip() if reason and str(reason).strip() else "blocked"
        gap_start = run.last_heartbeat_ms if run.last_heartbeat_ms is not None else ref_now
        with self._conn:
            self._conn.execute(
                """
                UPDATE runs
                SET health = ?,
                    health_reason = ?,
                    health_updated_at_ms = ?,
                    cooldown_until_ms = ?,
                    updated_at_ms = ?
                WHERE run_id = ?
                """,
                (HEALTH_BLOCKED, clean_reason, ref_now, cooldown_until_ms, ref_now, run_id),
            )
            self._open_gap_if_none_tx(run_id, gap_start, clean_reason, ref_now)
        return self._require_run(run_id)

    def detect_stale_runs(
        self,
        *,
        now_ms: int | None = None,
        heartbeat_timeout_ms: int = DEFAULT_HEARTBEAT_TIMEOUT_MS,
        reason: str = "unknown",
    ) -> list[RunRecord]:
        """Mark live ``SCANNING`` runs with stale heartbeats as ``INTERRUPTED`` and log gaps."""
        if heartbeat_timeout_ms < 0:
            raise RunCatalogError("heartbeat_timeout_ms must be >= 0.")
        ref_now = _now_ms() if now_ms is None else int(now_ms)
        cutoff = ref_now - int(heartbeat_timeout_ms)
        rows = self._conn.execute(
            """
            SELECT * FROM runs
            WHERE user_choice IN ('ACTIVE', 'PAUSED')
              AND health = 'SCANNING'
              AND COALESCE(last_heartbeat_ms, health_updated_at_ms, created_at_ms) < ?
            """,
            (cutoff,),
        ).fetchall()
        marked: list[RunRecord] = []
        for row in rows:
            run_id = str(row["run_id"])
            hb = row["last_heartbeat_ms"]
            gap_start = int(hb) if hb is not None else int(row["health_updated_at_ms"])
            marked.append(
                self.mark_interrupted(
                    run_id,
                    reason=reason or "unknown",
                    now_ms=ref_now,
                    gap_started_at_ms=gap_start,
                )
            )
        return marked

    def record_scan_outcome(
        self,
        run_id: str,
        *,
        status: str,
        upcoming_shows_count: int | None = None,
        last_show_date: str | None = None,
        now_ms: int | None = None,
        reason: str | None = None,
    ) -> RunRecord:
        """Record a scan attempt outcome (``'ok'``, ``'failed'``, or ``'blocked'``).

        Never modifies ``user_choice`` and never auto-archives. Failed/blocked scans
        never count toward the empty-scan archive suggestion.
        """
        run = self._require_run(run_id)
        ref_now = _now_ms() if now_ms is None else int(now_ms)
        clean_status = str(status or "").strip().lower()

        if clean_status == "failed":
            return self.mark_interrupted(run_id, reason=reason or "scan_failed", now_ms=ref_now)
        if clean_status == "blocked":
            return self.mark_blocked(run_id, reason=reason or "blocked", now_ms=ref_now)
        if clean_status != "ok":
            raise RunCatalogError(f"Invalid scan status {status!r}; expected 'ok', 'failed', or 'blocked'.")

        empty_count = run.empty_scans_count
        empty_since = run.empty_since_ms
        last_empty = run.last_empty_scan_ms
        if upcoming_shows_count is not None:
            if upcoming_shows_count < 0:
                raise RunCatalogError("upcoming_shows_count must be >= 0.")
            if upcoming_shows_count == 0:
                empty_count += 1
                if empty_since is None:
                    empty_since = ref_now
                last_empty = ref_now if last_empty is None else max(last_empty, ref_now)
            else:
                empty_count = 0
                empty_since = None
                last_empty = None

        new_first_scan = run.first_scan_ms if run.first_scan_ms is not None else ref_now
        new_last_show = run.last_show_date
        if last_show_date and str(last_show_date).strip():
            clean_date = str(last_show_date).strip()
            if not _ISO_DATE_RE.match(clean_date):
                raise RunCatalogError(f"Invalid last_show_date {last_show_date!r}; expected YYYY-MM-DD.")
            if new_last_show is None or clean_date > new_last_show:
                new_last_show = clean_date

        with self._conn:
            self._conn.execute(
                """
                UPDATE runs
                SET health = ?,
                    health_reason = '',
                    health_updated_at_ms = ?,
                    last_heartbeat_ms = ?,
                    last_successful_scan_ms = ?,
                    first_scan_ms = ?,
                    last_show_date = ?,
                    empty_scans_count = ?,
                    empty_since_ms = ?,
                    last_empty_scan_ms = ?,
                    updated_at_ms = ?
                WHERE run_id = ?
                """,
                (
                    HEALTH_SCANNING,
                    ref_now,
                    ref_now,
                    ref_now,
                    new_first_scan,
                    new_last_show,
                    empty_count,
                    empty_since,
                    last_empty,
                    ref_now,
                    run_id,
                ),
            )
            self._close_open_gaps_tx(run_id, ref_now)
        return self._require_run(run_id)

    # ------------------------------------------------------------------
    # Archive suggestion (never auto-archive)
    # ------------------------------------------------------------------

    def get_archive_suggestion(
        self,
        run_id: str,
        *,
        min_empty_scans: int = EMPTY_SCAN_MIN_COUNT,
        min_span_ms: int = EMPTY_SCAN_MIN_SPAN_MS,
    ) -> ArchiveSuggestion:
        """Evaluate whether a live run qualifies for an archive *suggestion*."""
        run = self._require_run(run_id)
        if run.user_choice == USER_CHOICE_ARCHIVED:
            return ArchiveSuggestion(
                suggest=False,
                empty_scans_count=run.empty_scans_count,
                empty_since_ms=run.empty_since_ms,
                last_empty_scan_ms=run.last_empty_scan_ms,
                span_ms=0,
                reason="already_archived",
            )
        if run.empty_since_ms is None or run.last_empty_scan_ms is None:
            return ArchiveSuggestion(
                suggest=False,
                empty_scans_count=run.empty_scans_count,
                empty_since_ms=run.empty_since_ms,
                last_empty_scan_ms=run.last_empty_scan_ms,
                span_ms=0,
                reason="insufficient_empty_scans",
            )
        span_ms = max(0, run.last_empty_scan_ms - run.empty_since_ms)
        if run.empty_scans_count < min_empty_scans:
            return ArchiveSuggestion(
                suggest=False,
                empty_scans_count=run.empty_scans_count,
                empty_since_ms=run.empty_since_ms,
                last_empty_scan_ms=run.last_empty_scan_ms,
                span_ms=span_ms,
                reason="insufficient_empty_scans",
            )
        if span_ms < min_span_ms:
            return ArchiveSuggestion(
                suggest=False,
                empty_scans_count=run.empty_scans_count,
                empty_since_ms=run.empty_since_ms,
                last_empty_scan_ms=run.last_empty_scan_ms,
                span_ms=span_ms,
                reason="empty_span_too_short",
            )
        return ArchiveSuggestion(
            suggest=True,
            empty_scans_count=run.empty_scans_count,
            empty_since_ms=run.empty_since_ms,
            last_empty_scan_ms=run.last_empty_scan_ms,
            span_ms=span_ms,
            reason="no_upcoming_shows",
        )

    def should_suggest_archive(
        self,
        run_id: str,
        *,
        min_empty_scans: int = EMPTY_SCAN_MIN_COUNT,
        min_span_ms: int = EMPTY_SCAN_MIN_SPAN_MS,
    ) -> bool:
        """Return ``True`` only after >= 3 successful empty scans spanning >= 24h."""
        return self.get_archive_suggestion(
            run_id,
            min_empty_scans=min_empty_scans,
            min_span_ms=min_span_ms,
        ).suggest

    # ------------------------------------------------------------------
    # Offline gap show flagging (never guesses seats or rewrites history)
    # ------------------------------------------------------------------

    def flag_shows_ended_during_gap(
        self,
        run_id: str,
        gap_start_ms: int,
        gap_end_ms: int,
        *,
        reason: str = "offline_gap",
        now_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """Detect shows that ended during ``[gap_start_ms, gap_end_ms]`` without rewriting history."""
        run = self._require_run(run_id)
        start_ms = int(gap_start_ms)
        end_ms = int(gap_end_ms)
        if end_ms < start_ms:
            raise RunCatalogError("gap_end_ms must be >= gap_start_ms.")
        if not run.db_path.is_file():
            raise RunCatalogError(f"Run DB missing for {run_id!r}: {run.db_path}")

        ref_now = _now_ms() if now_ms is None else int(now_ms)
        ro_conn = _connect_readonly(run.db_path)
        try:
            if not _table_exists(ro_conn, "show_meta"):
                return []
            rows = ro_conn.execute(
                "SELECT show_key, show_date, show_time, last_seen_ms FROM show_meta"
            ).fetchall()
        finally:
            ro_conn.close()

        flagged: list[dict[str, Any]] = []
        with self._conn:
            for row in rows:
                show_key = str(row["show_key"])
                show_date = str(row["show_date"] or "")
                show_time = str(row["show_time"] or "")
                last_seen_ms = int(row["last_seen_ms"]) if row["last_seen_ms"] is not None else 0
                show_start_ms = _parse_show_start_ms(show_date, show_time)
                if show_start_ms is None:
                    continue
                show_end_ms = show_start_ms + PAST_GRACE_MS
                ended_in_gap = (start_ms <= show_end_ms <= end_ms) or (start_ms <= show_start_ms <= end_ms)
                if ended_in_gap and last_seen_ms < show_end_ms:
                    self._conn.execute(
                        """
                        INSERT INTO run_show_flags (
                            run_id, show_key, show_date, show_time, status_label,
                            incomplete_data, reason, gap_start_ms, gap_end_ms, flagged_at_ms
                        )
                        VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                        ON CONFLICT(run_id, show_key) DO UPDATE SET
                            show_date = excluded.show_date,
                            show_time = excluded.show_time,
                            status_label = excluded.status_label,
                            incomplete_data = 1,
                            reason = excluded.reason,
                            gap_start_ms = excluded.gap_start_ms,
                            gap_end_ms = excluded.gap_end_ms,
                            flagged_at_ms = excluded.flagged_at_ms
                        """,
                        (
                            run_id,
                            show_key,
                            show_date,
                            show_time,
                            INCOMPLETE_SHOW_LABEL,
                            str(reason or "offline_gap"),
                            start_ms,
                            end_ms,
                            ref_now,
                        ),
                    )
                    flagged.append(
                        {
                            "run_id": run_id,
                            "show_key": show_key,
                            "show_date": show_date,
                            "show_time": show_time,
                            "status_label": INCOMPLETE_SHOW_LABEL,
                            "incomplete_data": 1,
                            "reason": str(reason or "offline_gap"),
                            "gap_start_ms": start_ms,
                            "gap_end_ms": end_ms,
                            "flagged_at_ms": ref_now,
                        }
                    )
        return flagged

    def get_show_flags(self, run_id: str) -> list[dict[str, Any]]:
        """Return all flagged shows (e.g. ``ended, incomplete data``) for ``run_id``."""
        self._require_run(run_id)
        rows = self._conn.execute(
            """
            SELECT run_id, show_key, show_date, show_time, status_label,
                   incomplete_data, reason, gap_start_ms, gap_end_ms, flagged_at_ms
            FROM run_show_flags
            WHERE run_id = ?
            ORDER BY show_date ASC, show_time ASC, show_key ASC
            """,
            (run_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Safe, resumable archiving
    # ------------------------------------------------------------------

    def _set_archive_phase(
        self,
        run_id: str,
        phase: str,
        *,
        now_ms: int,
        report_path: Path | None = None,
        clear_error: bool = True,
    ) -> None:
        if report_path is not None:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE runs
                    SET archive_state = ?,
                        report_path = ?,
                        archive_error = CASE WHEN ? THEN '' ELSE archive_error END,
                        updated_at_ms = ?
                    WHERE run_id = ?
                    """,
                    (phase, str(report_path), 1 if clear_error else 0, now_ms, run_id),
                )
        else:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE runs
                    SET archive_state = ?,
                        archive_error = CASE WHEN ? THEN '' ELSE archive_error END,
                        updated_at_ms = ?
                    WHERE run_id = ?
                    """,
                    (phase, 1 if clear_error else 0, now_ms, run_id),
                )

    def _record_archive_error(self, run_id: str, error_text: str, *, now_ms: int) -> None:
        with self._conn:
            self._conn.execute(
                """
                UPDATE runs
                SET archive_error = ?,
                    updated_at_ms = ?
                WHERE run_id = ?
                """,
                (error_text, now_ms, run_id),
            )

    def _phase_reached(self, current: str, target: str) -> bool:
        return _ARCHIVE_PHASE_ORDER.get(current, 0) >= _ARCHIVE_PHASE_ORDER[target]

    def _run_db_fingerprint(self, db_path: Path) -> str:
        """Content hash of a run DB (unaffected by checkpoint/VACUUM file churn)."""
        digest = hashlib.sha256()
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        try:
            for statement in conn.iterdump():
                digest.update(statement.encode("utf-8", "replace"))
        finally:
            conn.close()
        return digest.hexdigest()

    def archive_run(
        self,
        run_id: str,
        *,
        report_builder: Callable[[RunRecord, Path, Path], Path | None] | None = None,
        now_ms: int | None = None,
        _phase_hook: Callable[[str], None] | None = None,
    ) -> RunRecord:
        """Safely archive a run with resumable phases.

        Phases: ``PENDING`` -> ``CHECKPOINTED`` -> ``VACUUMED`` -> ``VERIFIED``
        -> ``REPORT_BUILT`` -> ``DONE``. ``user_choice`` flips to ``ARCHIVED``
        only after every prior phase succeeds.
        """
        run = self._require_run(run_id)
        if run.user_choice == USER_CHOICE_ARCHIVED and run.archive_state == ARCHIVE_DONE:
            return run

        ref_now = _now_ms() if now_ms is None else int(now_ms)
        db_path = run.db_path
        phase = run.archive_state if run.archive_state in _ARCHIVE_PHASE_ORDER else ARCHIVE_NONE

        try:
            # Phase 1: PENDING (ensure DB file exists and mark intent)
            if not db_path.is_file():
                raise RunCatalogError(f"Run database not found for archiving: {db_path}")
            fingerprint = self._run_db_fingerprint(db_path)
            state = self._get_scan_state(run_id)
            if state is None or state["archive_fingerprint"] != fingerprint:
                # The run DB changed since earlier phases ran: redo all of them.
                phase = ARCHIVE_NONE
                # Reset the stored phase FIRST: a crash before the fingerprint is
                # saved must still redo every phase.
                self._set_archive_phase(run_id, phase, now_ms=ref_now)
                self._set_scan_state(run_id, archive_fingerprint=fingerprint)
            if not self._phase_reached(phase, ARCHIVE_PENDING):
                phase = ARCHIVE_PENDING
                self._set_archive_phase(run_id, phase, now_ms=ref_now)
            if _phase_hook is not None:
                _phase_hook(ARCHIVE_PENDING)

            # Phase 2: CHECKPOINTED (PRAGMA wal_checkpoint(TRUNCATE))
            if not self._phase_reached(phase, ARCHIVE_CHECKPOINTED):
                conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
                try:
                    conn.execute("PRAGMA busy_timeout=5000;")
                    row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
                    if row is not None and int(row[0]) != 0:
                        raise RunCatalogError(
                            f"WAL checkpoint busy for {run_id!r} (busy={row[0]}, log={row[1]}, ckpt={row[2]})."
                        )
                finally:
                    conn.close()
                phase = ARCHIVE_CHECKPOINTED
                self._set_archive_phase(run_id, phase, now_ms=ref_now)
            if _phase_hook is not None:
                _phase_hook(ARCHIVE_CHECKPOINTED)

            # Phase 3: VACUUMED
            if not self._phase_reached(phase, ARCHIVE_VACUUMED):
                conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
                try:
                    conn.execute("PRAGMA busy_timeout=5000;")
                    conn.execute("VACUUM;")
                finally:
                    conn.close()
                phase = ARCHIVE_VACUUMED
                self._set_archive_phase(run_id, phase, now_ms=ref_now)
            if _phase_hook is not None:
                _phase_hook(ARCHIVE_VACUUMED)

            # Phase 4: VERIFIED (PRAGMA integrity_check == 'ok')
            if not self._phase_reached(phase, ARCHIVE_VERIFIED):
                conn = sqlite3.connect(str(db_path), timeout=10.0)
                try:
                    conn.execute("PRAGMA busy_timeout=5000;")
                    rows = conn.execute("PRAGMA integrity_check;").fetchall()
                finally:
                    conn.close()
                if len(rows) != 1 or str(rows[0][0]).lower() != "ok":
                    detail = "; ".join(str(r[0]) for r in rows[:5])
                    raise RunCatalogError(f"Integrity check failed for {run_id!r}: {detail}")
                phase = ARCHIVE_VERIFIED
                self._set_archive_phase(run_id, phase, now_ms=ref_now)
            if _phase_hook is not None:
                _phase_hook(ARCHIVE_VERIFIED)

            # Phase 5: REPORT_BUILT (build final page once via optional callback)
            if not self._phase_reached(phase, ARCHIVE_REPORT_BUILT):
                built_path: Path | None = None
                if report_builder is not None:
                    self.reports_dir.mkdir(parents=True, exist_ok=True)
                    target_report = self.resolve_run_report_path(run_id)
                    result = report_builder(self._require_run(run_id), db_path, target_report)
                    built_path = Path(result) if result is not None else target_report
                phase = ARCHIVE_REPORT_BUILT
                self._set_archive_phase(run_id, phase, now_ms=ref_now, report_path=built_path)
            if _phase_hook is not None:
                _phase_hook(ARCHIVE_REPORT_BUILT)

            # Phase 6: DONE — only NOW flip user_choice to ARCHIVED
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE runs
                    SET user_choice = ?,
                        archive_state = ?,
                        archive_error = '',
                        archived_at_ms = ?,
                        updated_at_ms = ?
                    WHERE run_id = ?
                    """,
                    (USER_CHOICE_ARCHIVED, ARCHIVE_DONE, ref_now, ref_now, run_id),
                )
            if _phase_hook is not None:
                _phase_hook(ARCHIVE_DONE)
        except Exception as exc:
            self._record_archive_error(run_id, _truncate_error(exc), now_ms=ref_now)
            raise

        return self._require_run(run_id)

    # ------------------------------------------------------------------
    # Active-run store loaders (NEVER open archived DBs)
    # ------------------------------------------------------------------

    def open_run_store(
        self,
        run_id: str,
        *,
        allow_archived: bool = False,
    ) -> SeatTimelineStore:
        """Open a single run's ``SeatTimelineStore``. Blocks archived runs by default."""
        run = self._require_run(run_id)
        if run.user_choice == USER_CHOICE_ARCHIVED and not allow_archived:
            raise RunCatalogError(
                f"Refusing to open archived run DB {run_id!r} in active scanning mode."
            )
        return SeatTimelineStore(run.db_path)

    def open_active_run_stores(
        self,
        *,
        include_paused: bool = False,
    ) -> dict[str, SeatTimelineStore]:
        """Open ``SeatTimelineStore`` instances ONLY for active (or live) runs.

        Archived runs are never queried or opened.
        """
        if include_paused:
            rows = self._conn.execute(
                "SELECT run_id, db_path FROM runs WHERE user_choice IN ('ACTIVE', 'PAUSED')"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT run_id, db_path FROM runs WHERE user_choice = 'ACTIVE'"
            ).fetchall()

        stores: dict[str, SeatTimelineStore] = {}
        try:
            for row in rows:
                stores[str(row["run_id"])] = SeatTimelineStore(Path(str(row["db_path"])))
        except Exception:
            for store in stores.values():
                store.close()
            raise
        return stores

    # ------------------------------------------------------------------
    # Persistent shared page-load budget, global block state & cooldowns
    # ------------------------------------------------------------------

    def _get_meta(self, key: str, default: str = "") -> str:
        row = self._conn.execute(
            "SELECT value FROM schema_meta WHERE key = ?",
            (str(key),),
        ).fetchone()
        return str(row["value"]) if row is not None else default

    def _get_meta_int(self, key: str, default: int = 0) -> int:
        raw = self._get_meta(key, "")
        try:
            return int(raw) if raw != "" else default
        except (TypeError, ValueError):
            return default

    def _set_meta_items_tx(self, items: dict[str, str]) -> None:
        for key, value in items.items():
            self._conn.execute(
                """
                INSERT INTO schema_meta (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(key), str(value)),
            )

    def count_recent_page_loads(
        self,
        now_ms: int,
        *,
        kind: str | None = None,
        window_ms: int = HOUR_MS,
    ) -> int:
        """Count page loads recorded in the rolling ``window_ms`` ending at ``now_ms``."""
        cutoff = int(now_ms) - int(window_ms)
        if kind is not None:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM run_page_loads WHERE loaded_at_ms >= ? AND kind = ?",
                (cutoff, str(kind)),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM run_page_loads WHERE loaded_at_ms >= ?",
                (cutoff,),
            ).fetchone()
        return int(row["c"]) if row is not None else 0

    def count_recent_seat_reads(
        self,
        now_ms: int,
        *,
        window_ms: int = HOUR_MS,
    ) -> int:
        """Count seat-map reads recorded in the rolling ``window_ms`` ending at ``now_ms``."""
        return self.count_recent_page_loads(now_ms, kind="seat_read", window_ms=window_ms)

    def get_last_movie_page_load_ms(self, run_id: str) -> int | None:
        """Return timestamp of the latest successful movie-page refresh for ``run_id``.

        Failed, pending, and blocked loads still count toward the rolling 1h budget
        via ``count_recent_page_loads`` / ``reserve_page_load``, but only ``outcome='ok'``
        delays the next scheduled movie refresh interval.
        """
        row = self._conn.execute(
            """
            SELECT MAX(loaded_at_ms) AS mx
            FROM run_page_loads
            WHERE run_id = ? AND kind = 'movie_page' AND outcome = 'ok'
            """,
            (str(run_id),),
        ).fetchone()
        return int(row["mx"]) if (row is not None and row["mx"] is not None) else None

    def reserve_page_load(
        self,
        run_id: str | None,
        *,
        kind: str,
        now_ms: int | None = None,
        max_seat_reads_per_hour: int = MAX_SEAT_READS_PER_HOUR,
        max_total_loads_per_hour: int = MAX_TOTAL_PAGE_LOADS_PER_HOUR,
        note: str = "",
    ) -> int | None:
        """Atomically check shared rolling 1h limits and record a page load BEFORE it happens.

        Limits are clamped so callers may only tighten them (e.g. half-speed mode),
        never exceed ``MAX_SEAT_READS_PER_HOUR = 36`` or
        ``MAX_TOTAL_PAGE_LOADS_PER_HOUR = 60``.
        Returns the inserted ``run_page_loads.id``, or ``None`` if a cap would be exceeded.
        """
        ids = self.reserve_page_loads(
            run_id,
            kinds=(kind,),
            now_ms=now_ms,
            max_seat_reads_per_hour=max_seat_reads_per_hour,
            max_total_loads_per_hour=max_total_loads_per_hour,
            note=note,
        )
        return None if ids is None else ids[0]

    def reserve_page_loads(
        self,
        run_id: str | None,
        *,
        kinds: Sequence[str],
        now_ms: int | None = None,
        max_seat_reads_per_hour: int = MAX_SEAT_READS_PER_HOUR,
        max_total_loads_per_hour: int = MAX_TOTAL_PAGE_LOADS_PER_HOUR,
        note: str = "",
    ) -> list[int] | None:
        """Reserve every load in ``kinds`` or none of them."""
        clean_kinds = [str(kind or "").strip().lower() for kind in kinds]
        for kind in clean_kinds:
            if kind not in {"movie_page", "seat_read", "click_fallback", "failed"}:
                raise RunCatalogError(f"Invalid page load kind {kind!r}.")

        ref_now = _now_ms() if now_ms is None else int(now_ms)
        eff_total_cap = max(0, min(int(max_total_loads_per_hour), MAX_TOTAL_PAGE_LOADS_PER_HOUR))
        eff_seat_cap = max(0, min(int(max_seat_reads_per_hour), MAX_SEAT_READS_PER_HOUR))
        cutoff = ref_now - HOUR_MS

        # Use an explicit IMMEDIATE transaction so concurrent checks cannot overshoot caps.
        self._conn.execute("BEGIN IMMEDIATE;")
        try:
            total_row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM run_page_loads WHERE loaded_at_ms >= ?",
                (cutoff,),
            ).fetchone()
            recent_total = int(total_row["c"]) if total_row is not None else 0
            if recent_total + len(clean_kinds) > eff_total_cap:
                self._conn.execute("ROLLBACK;")
                return None

            new_seats = clean_kinds.count("seat_read")
            if new_seats:
                seat_row = self._conn.execute(
                    "SELECT COUNT(*) AS c FROM run_page_loads WHERE loaded_at_ms >= ? AND kind = 'seat_read'",
                    (cutoff,),
                ).fetchone()
                recent_seats = int(seat_row["c"]) if seat_row is not None else 0
                if recent_seats + new_seats > eff_seat_cap:
                    self._conn.execute("ROLLBACK;")
                    return None

            load_ids: list[int] = []
            for clean_kind in clean_kinds:
                cur = self._conn.execute(
                    """
                    INSERT INTO run_page_loads (run_id, loaded_at_ms, kind, outcome, status_code, note)
                    VALUES (?, ?, ?, 'pending', NULL, ?)
                    """,
                    (run_id, ref_now, clean_kind, str(note or "")),
                )
                load_ids.append(int(cur.lastrowid))
            self._conn.execute("COMMIT;")
            return load_ids
        except Exception:
            self._conn.execute("ROLLBACK;")
            raise

    def update_page_load_outcome(
        self,
        load_id: int,
        *,
        outcome: str,
        status_code: int | None = None,
        note: str | None = None,
    ) -> None:
        """Record final outcome metadata for a previously reserved page load."""
        with self._conn:
            if note is not None:
                self._conn.execute(
                    """
                    UPDATE run_page_loads
                    SET outcome = ?, status_code = ?, note = ?
                    WHERE id = ?
                    """,
                    (str(outcome or ""), status_code, str(note), int(load_id)),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE run_page_loads
                    SET outcome = ?, status_code = ?
                    WHERE id = ?
                    """,
                    (str(outcome or ""), status_code, int(load_id)),
                )

    def get_global_block_state(self) -> GlobalBlockState:
        """Read persisted global block backoff and half-speed recovery state."""
        return GlobalBlockState(
            block_count=self._get_meta_int("global_block_count", 0),
            block_until_ms=self._get_meta_int("global_block_until_ms", 0),
            half_speed_until_ms=self._get_meta_int("global_half_speed_until_ms", 0),
            last_block_reason=self._get_meta("global_last_block_reason", ""),
            last_block_at_ms=self._get_meta_int("global_last_block_at_ms", 0),
            last_block_alert_ms=self._get_meta_int("global_last_block_alert_ms", 0),
        )

    def record_global_block(
        self,
        reason: str,
        *,
        now_ms: int | None = None,
        run_id: str | None = None,
        alert_sent_ms: int | None = None,
    ) -> GlobalBlockState:
        """Escalate and persist the global block backoff (30m -> 2h -> 6h) + 24h half-speed window.

        If ``run_id`` is provided, marks that run ``BLOCKED`` with ``cooldown_until_ms``
        without ever altering ``user_choice`` or archiving.
        """
        ref_now = _now_ms() if now_ms is None else int(now_ms)
        clean_reason = str(reason or "blocked").strip() or "blocked"
        current = self.get_global_block_state()
        new_count = current.block_count + 1
        idx = min(new_count - 1, len(BLOCK_BACKOFF_SEQUENCE_MS) - 1)
        backoff_ms = BLOCK_BACKOFF_SEQUENCE_MS[idx]
        block_until_ms = ref_now + backoff_ms
        half_speed_until_ms = block_until_ms + HALF_SPEED_DURATION_MS
        new_alert_ms = current.last_block_alert_ms if alert_sent_ms is None else int(alert_sent_ms)

        with self._conn:
            self._set_meta_items_tx(
                {
                    "global_block_count": str(new_count),
                    "global_block_until_ms": str(block_until_ms),
                    "global_half_speed_until_ms": str(half_speed_until_ms),
                    "global_last_block_reason": clean_reason,
                    "global_last_block_at_ms": str(ref_now),
                    "global_last_block_alert_ms": str(new_alert_ms),
                }
            )
        if run_id is not None:
            self.mark_blocked(
                run_id,
                reason=clean_reason,
                now_ms=ref_now,
                cooldown_until_ms=block_until_ms,
            )
        return self.get_global_block_state()

    def reset_global_block_state(self) -> GlobalBlockState:
        """Reset global block escalation after clean completion of the 24h half-speed window."""
        with self._conn:
            self._set_meta_items_tx(
                {
                    "global_block_count": "0",
                    "global_block_until_ms": "0",
                    "global_half_speed_until_ms": "0",
                    "global_last_block_reason": "",
                }
            )
        return self.get_global_block_state()

    def get_crash_alert_last_ms(self) -> int:
        """Return timestamp of the last multi-sweep crash alert persisted in ``catalog.db``."""
        return self._get_meta_int("global_crash_alert_last_ms", 0)

    def record_crash_alert_sent(self, now_ms: int) -> None:
        """Persist timestamp of the latest multi-sweep crash alert for 30m DB cooldown."""
        with self._conn:
            self._set_meta_items_tx({"global_crash_alert_last_ms": str(int(now_ms))})

    # ------------------------------------------------------------------
    # Read-only import of an existing seat timeline DB (e.g. Dune history)
    # ------------------------------------------------------------------

    def import_existing_db(
        self,
        source_db_path: str | Path,
        *,
        movie_id: str | None = None,
        city: str | None = None,
        title: str | None = None,
        link: str | None = None,
        start_date: str | None = None,
        user_choice: str = USER_CHOICE_PAUSED,
        suffix: str | None = None,
        now_ms: int | None = None,
    ) -> ImportResult:
        """Copy an existing SQLite seat DB strictly read-only into a brand new run DB.

        Uses SQLite's ``.backup()`` API, verifies integrity and row counts on the
        copy, and never modifies the source database.
        """
        if user_choice not in USER_CHOICES:
            raise RunCatalogError(f"Invalid user_choice {user_choice!r}.")
        source = Path(source_db_path)
        if not source.exists() or not source.is_file():
            raise RunCatalogError(f"Source database does not exist: {source}")

        resolved_id, resolved_city, movie_key, canonical_link = self._resolve_movie_identity(
            movie_id=movie_id, city=city, link=link
        )
        if user_choice in LIVE_USER_CHOICES:
            existing_live = self._conn.execute(
                """
                SELECT run_id FROM runs
                WHERE movie_key = ? AND user_choice IN ('ACTIVE', 'PAUSED')
                LIMIT 1
                """,
                (movie_key,),
            ).fetchone()
            if existing_live is not None:
                raise RunCatalogError(
                    f"Live run already exists for movie_key {movie_key!r}: {existing_live['run_id']!r}."
                )

        ref_now = _now_ms() if now_ms is None else int(now_ms)

        # Open source strictly read-only to gather counts and metadata before copying.
        source_conn = _connect_readonly(source)
        tmp_path: Path | None = None
        try:
            source_counts = _read_db_table_counts(source_conn)
            meta = _extract_db_metadata(source_conn)
            inferred_start = start_date or meta["first_show_date"]
            run_id, dest_path = self._allocate_unique_run_id(
                resolved_id, resolved_city, inferred_start, suffix=suffix, now_ms=ref_now
            )
            with tempfile.NamedTemporaryFile(
                dir=str(self.runs_dir),
                prefix=f".import_{run_id}_",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)

            dest_conn = sqlite3.connect(str(tmp_path), timeout=10.0)
            try:
                source_conn.backup(dest_conn)
                dest_conn.commit()
            finally:
                dest_conn.close()
        finally:
            source_conn.close()

        try:
            if tmp_path is None:
                raise RunCatalogError("Internal error: import temp file missing.")
            # Verify integrity and counts on the copy before replacing/registering.
            verify_conn = _connect_readonly(tmp_path)
            try:
                integrity_rows = verify_conn.execute("PRAGMA integrity_check;").fetchall()
                integrity = str(integrity_rows[0][0]) if len(integrity_rows) == 1 else "failed"
                dest_counts = _read_db_table_counts(verify_conn)
            finally:
                verify_conn.close()

            if integrity.lower() != "ok":
                raise RunCatalogError(f"Imported DB integrity check failed: {integrity!r}")
            if dest_counts != source_counts:
                raise RunCatalogError(
                    f"Imported DB row count mismatch: source={source_counts}, dest={dest_counts}"
                )

            os.replace(tmp_path, dest_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

        resolved_title = str(title or meta["movie_name"] or movie_key).strip()
        archive_state = ARCHIVE_DONE if user_choice == USER_CHOICE_ARCHIVED else ARCHIVE_NONE
        archived_at = ref_now if user_choice == USER_CHOICE_ARCHIVED else None
        health_reason = "imported"

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO runs (
                    run_id, movie_key, movie_id, city, title, normalized_title,
                    link, db_path, user_choice, health, health_reason,
                    health_updated_at_ms, last_heartbeat_ms, last_successful_scan_ms,
                    first_scan_ms, last_show_date, archive_state, archived_at_ms,
                    created_at_ms, updated_at_ms
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    movie_key,
                    resolved_id,
                    resolved_city,
                    resolved_title,
                    normalize_title(resolved_title),
                    canonical_link,
                    str(dest_path),
                    user_choice,
                    HEALTH_INTERRUPTED,
                    health_reason,
                    ref_now,
                    meta["last_scan_ms"],
                    meta["last_scan_ms"],
                    meta["first_scan_ms"],
                    meta["last_show_date"],
                    archive_state,
                    archived_at,
                    ref_now,
                    ref_now,
                ),
            )

        self._set_scan_state(run_id, baseline_done=1)
        run = self._require_run(run_id)
        return ImportResult(
            run=run,
            source_path=source.resolve(),
            dest_path=dest_path,
            source_counts=source_counts,
            dest_counts=dest_counts,
            integrity_check=integrity,
            first_scan_ms=meta["first_scan_ms"],
            last_scan_ms=meta["last_scan_ms"],
            first_show_date=meta["first_show_date"],
            last_show_date=meta["last_show_date"],
            verified=True,
        )


def import_existing_db(
    source_db_path: str | Path,
    *,
    catalog_path: str | Path = DEFAULT_CATALOG_PATH,
    runs_dir: str | Path | None = None,
    movie_id: str | None = None,
    city: str | None = None,
    title: str | None = None,
    link: str | None = None,
    start_date: str | None = None,
    user_choice: str = USER_CHOICE_PAUSED,
    suffix: str | None = None,
    now_ms: int | None = None,
) -> ImportResult:
    """Convenience wrapper to import an existing DB into ``catalog_path`` read-only."""
    with RunCatalog(catalog_path, runs_dir=runs_dir) as catalog:
        return catalog.import_existing_db(
            source_db_path,
            movie_id=movie_id,
            city=city,
            title=title,
            link=link,
            start_date=start_date,
            user_choice=user_choice,
            suffix=suffix,
            now_ms=now_ms,
        )


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Multi-movie run catalog management.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    imp = subparsers.add_parser(
        "import",
        help="Read-only import of an existing SeatTimelineStore DB into a new run DB.",
    )
    imp.add_argument("--source", required=True, help="Path to existing source SQLite DB (read-only).")
    imp.add_argument("--movie-id", default=None, help="District MV numeric ID (or omit with --link).")
    imp.add_argument("--city", default=None, help="City slug (or omit with --link).")
    imp.add_argument("--title", default=None, help="Display title override.")
    imp.add_argument("--link", default=None, help="Canonical District.in movie link.")
    imp.add_argument("--start-date", default=None, help="Optional run start date (YYYY-MM-DD).")
    imp.add_argument(
        "--choice",
        default=USER_CHOICE_PAUSED,
        choices=USER_CHOICES,
        help="Initial user_choice for imported run (default: PAUSED).",
    )
    imp.add_argument("--catalog", default=str(DEFAULT_CATALOG_PATH), help="Path to catalog.db.")
    imp.add_argument("--runs-dir", default=None, help="Directory for isolated per-run DB files.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    if args.command == "import":
        result = import_existing_db(
            args.source,
            catalog_path=args.catalog,
            runs_dir=args.runs_dir,
            movie_id=args.movie_id,
            city=args.city,
            title=args.title,
            link=args.link,
            start_date=args.start_date,
            user_choice=args.choice,
        )
        print(json.dumps(result.to_dict(), indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
