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
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Sequence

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
                """
            )
            self._conn.execute(
                """
                INSERT INTO schema_meta (key, value)
                VALUES ('schema_version', ?)
                ON CONFLICT(key) DO NOTHING
                """,
                (str(CATALOG_SCHEMA_VERSION),),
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
