"""Local, loopback-only picker: a plain service class plus a thin HTTP layer.

Stdlib only. The service receives its page loader, planner, lock and clock by
injection, so this module never imports the menu.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import dataclasses
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import re
import secrets
import threading
from typing import Any
from urllib.parse import parse_qs, urlsplit

from src.multi_sweep import (
    _effective_caps,
    _normalize_format,
    _normalize_theatre,
    matches_watchlist_entry,
)
from src.run_catalog import (
    USER_CHOICE_ACTIVE,
    USER_CHOICE_PAUSED,
    RunCatalog,
    RunRecord,
)
from src.seat_timeline import is_show_past
from src.watchlist import (
    FORMAT_NOT_SHOWN,
    ParsedMovieLink,
    WatchlistEntry,
    WatchlistError,
    WatchlistLockError,
    build_watchlist_entry,
    parse_movie_link,
    read_watchlist_versioned,
    save_watchlist,
    validate_entry,
    watchlist_lock,
)

logger = logging.getLogger("ticket_bot.picker")

PAGE_DIR = Path(__file__).with_name("picker_page")
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
TOKEN_HEADER = "X-Picker-Token"
MAX_BODY_BYTES = 256 * 1024
REFRESH_INTERVAL_MS = 5 * 60_000
IDLE_STOP_MS = 30 * 60_000
MAX_SHOW_KEY = 500  # holds the movie and theatre names

_CHOICE_FIELDS = (
    "picks", "skips", "follows", "must_have_show",
    "wanted_rows", "seat_number_range", "seats_together", "alert_style",
)
_OPTIONAL_CHOICES = ("starred",)
_FOLLOW_LISTS = ("theatres", "formats", "dates", "weekdays")


class PickerError(Exception):
    """A request refusal whose message is safe to show (no paths, no traces)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def title_from_link(link: str) -> str:
    """A readable title from the movie URL slug, used before any page is read."""
    slug = urlsplit(link).path.rsplit("/", 1)[-1]
    slug = re.sub(r"-MV\d+$", "", slug, flags=re.IGNORECASE)
    slug = re.sub(r"(-movie)?(-tickets)?-in-[a-z0-9-]+$", "", slug, flags=re.IGNORECASE)
    return " ".join(word.capitalize() for word in slug.split("-") if word) or "Movie"


def _require_list(value: Any, field: str, limit: int) -> None:
    if not isinstance(value, list) or len(value) > limit:
        raise PickerError(400, f"Field '{field}' must be a list of at most {limit} items.")


def _require_strings(value: Any, field: str, limit: int, length: int = 200) -> None:
    _require_list(value, field, limit)
    if any(not isinstance(item, str) or len(item) > length for item in value):
        raise PickerError(400, f"Field '{field}' has an item that is not a short string.")


def _check_limits(body: Mapping[str, Any]) -> None:
    _require_strings(body["picks"], "picks", 500, MAX_SHOW_KEY)
    _require_strings(body["skips"], "skips", 500, MAX_SHOW_KEY)
    _require_strings(body.get("starred", []), "starred", 50, MAX_SHOW_KEY)
    _require_strings(body["wanted_rows"], "wanted_rows", 40, 8)
    _require_list(body["follows"], "follows", 30)
    for rule in body["follows"]:
        if not isinstance(rule, Mapping):
            raise PickerError(400, "Field 'follows' must contain objects.")
        for name in _FOLLOW_LISTS:
            _require_strings(rule.get(name) or [], f"follows.{name}", 100)
    must_have = body["must_have_show"]
    if must_have is not None and (not isinstance(must_have, str) or len(must_have) > MAX_SHOW_KEY):
        raise PickerError(400, "Field 'must_have_show' must be a short string or null.")
    seats = body["seat_number_range"]
    if isinstance(seats, Mapping) and any(isinstance(v, int) and v > 500 for v in seats.values()):
        raise PickerError(400, "Field 'seat_number_range' is too large.")
    together = body["seats_together"]
    if isinstance(together, int) and together > 20:
        raise PickerError(400, "Field 'seats_together' must be at most 20.")


def _format_of(show: Mapping[str, Any]) -> str:
    return str(show.get("format_label") or "") or FORMAT_NOT_SHOWN


def _started(show: Mapping[str, Any], now_ms: int) -> bool:
    day, at = str(show.get("show_date") or ""), str(show.get("show_time") or "")
    return bool(day and at) and is_show_past(day, at, now_ms)


def show_states(
    listing: Sequence[Mapping[str, Any]], entry: WatchlistEntry, now_ms: int
) -> list[dict[str, Any]]:
    """Every listed show, plus chosen ones that vanished, with its tracked state."""
    follow_only = dataclasses.replace(entry, picks=(), skips=())
    chosen = set(entry.picks) | set(entry.skips) | set(entry.stars)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for show in listing:
        key = str(show["show_key"])
        seen.add(key)
        listed = bool(show.get("listed_now"))
        followed = matches_watchlist_entry(show, follow_only)
        if not listed and (_started(show, now_ms) or (key not in chosen and not followed)):
            continue  # display only; the saved choices keep vanished past shows
        why = (
            "skipped" if key in entry.skips
            else "picked" if key in entry.picks
            else "followed" if followed
            else "none"
        )
        rows.append(
            {
                "show_key": key,
                "date": str(show.get("show_date") or ""),
                "time": str(show.get("show_time") or ""),
                "theatre": str(show.get("theatre_name") or ""),
                "format": _format_of(show),
                "availability": str(show.get("is_available", "1")).lower() not in {"0", "false"},
                "started": _started(show, now_ms),
                "listed_now": listed,
                "stale": bool(show.get("stale")),
                "tracked": matches_watchlist_entry(show, entry),
                "why": why,
                "followed": followed,
                "must_have": key in entry.stars,
            }
        )
    for key in dict.fromkeys((*entry.picks, *entry.skips, *entry.stars)):
        if key in seen:
            continue
        rows.append(
            {
                "show_key": key, "date": "", "time": "", "theatre": "", "format": "",
                "availability": False, "started": False, "listed_now": False, "stale": True,
                "followed": False,
                "tracked": key not in entry.skips and key in entry.picks,
                "why": "skipped" if key in entry.skips else "picked" if key in entry.picks else "none",
                "must_have": key in entry.stars,
            }
        )
    return rows


class PickerService:
    """Everything the picker can do, without any HTTP."""

    def __init__(
        self,
        *,
        open_catalog: Callable[[], RunCatalog],
        watchlist_path: Path,
        lock_factory: Callable[[], Any],
        load_page: Callable[[RunCatalog, ParsedMovieLink], Any],
        build_plan: Callable[..., tuple[Any, list[WatchlistEntry]]],
        default_settings: Mapping[str, Any],
        clock_ms: Callable[[], int],
    ) -> None:
        self._open_catalog = open_catalog
        self.watchlist_path = Path(watchlist_path)
        self._lock_factory = lock_factory
        self._load_page = load_page
        self._build_plan = build_plan
        self._defaults = dict(default_settings)
        self._clock_ms = clock_ms
        self._mutex = threading.RLock()
        self._loading: str | None = None  # movie key of the one running load
        self._thread: threading.Thread | None = None
        self._job: dict[str, Any] | None = None
        self._closing = False
        self._last_activity_ms = clock_ms()

    # -- lifetime ------------------------------------------------------

    def touch(self) -> None:
        self._last_activity_ms = self._clock_ms()

    def idle_expired(self) -> bool:
        return self._clock_ms() - self._last_activity_ms >= IDLE_STOP_MS

    def close(self) -> None:
        """Refuse new loads; a running one still finishes."""
        with self._mutex:
            self._closing = True

    def wait_idle(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    # -- shared helpers ------------------------------------------------

    def _read_watchlist(self) -> tuple[str, list[WatchlistEntry]]:
        try:
            return read_watchlist_versioned(self.watchlist_path)
        except (WatchlistError, OSError):
            raise PickerError(500, "watchlist.json could not be read.") from None

    def _movie(
        self, catalog: RunCatalog, entries: Sequence[WatchlistEntry], run_id: Any
    ) -> tuple[WatchlistEntry, RunRecord]:
        entry = next((e for e in entries if e.run_id == run_id), None)
        run = catalog.get_run(entry.run_id) if entry is not None else None
        if entry is None or run is None or run.user_choice not in {USER_CHOICE_ACTIVE, USER_CHOICE_PAUSED}:
            raise PickerError(404, "Unknown movie (field 'run_id').")
        return entry, run

    def tracker_running(self) -> bool:
        """True when the tracker lock is held by someone else."""
        with self._mutex:
            if self._loading is not None:
                return False
            lock = self._lock_factory()
            if not lock.acquire():
                return True
            lock.release()
            return False

    def _pause_state(self, catalog: RunCatalog) -> dict[str, Any] | None:
        """Why nothing may be loaded right now, or None."""
        now = self._clock_ms()
        block = catalog.get_global_block_state()
        if block.is_blocked(now):
            return {
                "state": "blocked",
                "resume_at_ms": block.block_until_ms,
                "message": "Paused after a District block; nothing was loaded.",
            }
        until = catalog.get_failure_pause_until_ms()
        if now < until:
            return {
                "state": "paused",
                "resume_at_ms": until,
                "message": "Paused after repeated load failures; nothing was loaded.",
            }
        if catalog.count_recent_page_loads(now) >= _effective_caps(block, now)[1]:
            return {"state": "budget", "message": "The hourly page-load limit is used up."}
        return None

    def _refresh_state(self, catalog: RunCatalog, movie_key: str) -> dict[str, Any] | None:
        with self._mutex:  # a load writes its result before it clears ``_loading``
            row = catalog.get_refresh(movie_key)
            if row is None:
                return None
            state, message = row["status"], row["message"]
            if state == "running" and self._loading != movie_key:
                state, message = "failed", "The refresh was interrupted."
        return {"state": state, "message": message, "requested_at_ms": row["requested_at_ms"]}

    def _global_state(self, catalog: RunCatalog) -> dict[str, Any]:
        block = catalog.get_global_block_state()
        blocked = block.is_blocked(self._clock_ms())
        return {
            "tracker_running": self.tracker_running(),
            "blocked_until_ms": block.block_until_ms if blocked else None,
        }

    # -- reading -------------------------------------------------------

    def movies(self) -> dict[str, Any]:
        version, entries = self._read_watchlist()
        with self._open_catalog() as catalog:
            movies = []
            for run in catalog.list_live_runs():
                entry = next((e for e in entries if e.run_id == run.run_id), None)
                if entry is None:
                    continue
                reads = [d["last_read_ms"] for d in catalog.get_listing_dates(entry.key).values()]
                movies.append(
                    {
                        "run_id": run.run_id,
                        "title": entry.title,
                        "state": run.user_choice,
                        "health": run.health,
                        "last_updated_ms": max((r for r in reads if r), default=None),
                        "refresh": self._refresh_state(catalog, entry.key),
                    }
                )
            return {"version": version, "movies": movies, **self._global_state(catalog)}

    def status(self) -> dict[str, Any]:
        result = self.movies()
        result["job"] = dict(self._job) if self._job else None
        return result

    def listing(self, run_id: str) -> dict[str, Any]:
        version, entries = self._read_watchlist()
        with self._open_catalog() as catalog:
            entry, run = self._movie(catalog, entries, run_id)
            saved = catalog.get_listing(entry.key)
            choices = entry.to_dict()
            return {
                "version": version,
                "run_id": run.run_id,
                "title": entry.title,
                "state": run.user_choice,
                "health": run.health,
                "choices": {**{name: choices[name] for name in _CHOICE_FIELDS}, "starred": list(entry.stars)},
                "shows": show_states(saved, entry, self._clock_ms()),
                "dates": {
                    day: {"last_read_ms": info["last_read_ms"], "stale": info["stale"]}
                    for day, info in catalog.get_listing_dates(entry.key).items()
                    if info["visible"]
                },
                "refresh": self._refresh_state(catalog, entry.key),
                **self._global_state(catalog),
            }

    # -- preview and save ------------------------------------------------

    def _draft(
        self, entry: WatchlistEntry, listing: Sequence[Mapping[str, Any]], body: Mapping[str, Any]
    ) -> WatchlistEntry:
        """``entry`` with the requested choices, validated against the saved listing."""
        missing = [name for name in _CHOICE_FIELDS if name not in body]
        unknown = set(body) - {*_CHOICE_FIELDS, *_OPTIONAL_CHOICES, "run_id", "version"}
        if missing or unknown:
            names = ", ".join(sorted(missing or (str(n)[:40] for n in unknown)))
            raise PickerError(400, f"{'Missing' if missing else 'Unknown'} field(s): {names}.")
        _check_limits(body)
        try:
            draft = validate_entry(
                {
                    "link": entry.link,
                    "key": entry.key,
                    "run_id": entry.run_id,
                    "title": entry.title,
                    **{name: body[name] for name in _CHOICE_FIELDS},
                    "starred": body.get("starred", []),
                }
            )
        except WatchlistError as exc:
            raise PickerError(400, str(exc)) from None
        except (TypeError, ValueError, AttributeError, KeyError):
            raise PickerError(400, "A field has the wrong type.") from None

        rows = {str(s["show_key"]): s for s in listing}
        known = set(rows) | set(entry.picks) | set(entry.skips) | set(entry.stars)
        for field, keys in (("picks", draft.picks), ("skips", draft.skips)):
            if any(key not in known for key in keys):
                raise PickerError(400, f"Field '{field}' has a show that is not in the listing.")
        now = self._clock_ms()
        if any(k not in entry.picks and k in rows and _started(rows[k], now) for k in draft.picks):
            raise PickerError(400, "Field 'picks' has a show that has already started.")

        theatres = {_normalize_theatre(str(s.get("theatre_name") or "")) for s in listing}
        formats = {_normalize_format(_format_of(s)) for s in listing}
        theatres |= {_normalize_theatre(t) for rule in entry.follows for t in rule.theatres}
        formats |= {_normalize_format(f) for rule in entry.follows for f in rule.formats}
        for rule in draft.follows:
            if any(_normalize_theatre(t) not in theatres for t in rule.theatres):
                raise PickerError(400, "Field 'follows.theatres' has a theatre that is not listed.")
            if any(_normalize_format(f) not in formats for f in rule.formats):
                raise PickerError(400, "Field 'follows.formats' has a format that is not listed.")

        for key in draft.stars:
            field = "must_have_show" if key == draft.must_have_show else "starred"
            show = rows.get(key)
            listed = show is not None and bool(show.get("listed_now"))
            unchanged = key in entry.stars
            if not listed and not unchanged:
                raise PickerError(400, f"Field '{field}' is not a listed show.")
            if listed and not unchanged and _started(show, now):
                raise PickerError(400, f"Field '{field}' has already started.")
            if listed and not matches_watchlist_entry(show, draft):
                raise PickerError(400, f"Field '{field}' is not tracked by these choices.")
        return draft

    def preview(self, body: Mapping[str, Any]) -> dict[str, Any]:
        _version, entries = self._read_watchlist()
        with self._open_catalog() as catalog:
            entry, _run = self._movie(catalog, entries, body.get("run_id"))
            listing = catalog.get_listing(entry.key)
        draft = self._draft(entry, listing, body)
        drafted = [draft if e.run_id == entry.run_id else e for e in entries]
        plan, active = self._build_plan(drafted, include_run_id=entry.run_id)
        gaps = [
            p.expected_gap_min for p in plan.show_plans
            if p.tier != "started" and p.expected_gap_min is not None
        ]
        star_gaps = [
            p.expected_gap_min for p in plan.show_plans
            if p.is_starred and p.run_id == entry.run_id and p.expected_gap_min is not None
        ]
        return {
            "plan": {
                "starred_gap_max": max(star_gaps, default=None),
                "status": "FITS" if plan.status == "OK" else plan.status,
                "can_start": plan.can_start,
                "movies": [e.title for e in active],
                "show_count": plan.active_show_count,
                "seat_reads_per_hour": plan.loads.seat_reads_per_hour,
                "total_loads_per_hour": plan.loads.total_loads_per_hour,
                "expected_gap_min": min(gaps, default=None),
                "expected_gap_max": max(gaps, default=None),
                "reasons": list(plan.reasons),
                "suggestions": [
                    {
                        "kind": s.kind,
                        "label": s.label,
                        "reason": s.reason,
                        "loads_saved_per_hour": s.estimated_loads_saved_per_hour,
                    }
                    for s in plan.suggestions
                ],
            },
            "shows": show_states(listing, draft, self._clock_ms()),
        }

    def save(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Change one movie's choices, only if the file is still the one the page read."""
        try:
            with watchlist_lock(self.watchlist_path):
                version, entries = self._read_watchlist()
                if body.get("version") != version:
                    raise PickerError(409, "The watchlist changed since this page was loaded. Reload it.")
                with self._open_catalog() as catalog:
                    entry, _run = self._movie(catalog, entries, body.get("run_id"))
                    listing = catalog.get_listing(entry.key)
                draft = self._draft(entry, listing, body)
                save_watchlist(
                    [draft if e.run_id == entry.run_id else e for e in entries], self.watchlist_path
                )
                return {"version": self._read_watchlist()[0]}
        except WatchlistLockError as exc:
            raise PickerError(503, str(exc)) from None

    # -- loading -------------------------------------------------------

    def _start_load(
        self,
        kind: str,
        parsed: ParsedMovieLink,
        lock: Any,
        finish: Callable[[RunCatalog, Any], str | None],
    ) -> None:
        """Run one counted load in the background; ``lock`` is released when it ends."""
        self._loading = parsed.key
        self._job = {"kind": kind, "movie_key": parsed.key, "state": "loading", "run_id": None, "message": ""}

        def _run() -> None:
            state, message, run_id = "failed", "The page load failed.", None
            try:
                with self._open_catalog() as catalog:
                    try:
                        info = self._load_page(catalog, parsed)
                        if info is not None:
                            run_id = finish(catalog, info)
                            state, message = "done", ""
                        else:
                            message = (self._pause_state(catalog) or {}).get("message", message)
                    finally:
                        row = catalog.get_refresh(parsed.key)
                        if row is not None and row["status"] == "running":
                            catalog.set_refresh_status(
                                parsed.key, state, now_ms=self._clock_ms(), message=message
                            )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[PICKER] Load failed (%s).", type(exc).__name__)
                state, message = "failed", "The page load failed."
            finally:
                with self._mutex:
                    lock.release()
                    self._loading = None
                    self._job = {**(self._job or {}), "state": state, "message": message, "run_id": run_id}

        self._thread = threading.Thread(target=_run, name="picker-load")
        self._thread.start()

    def _busy(self, movie_key: str) -> dict[str, Any] | None:
        if self._closing:
            return {"state": "closing", "message": "The picker is closing."}
        if self._loading == movie_key:
            return {"state": "loading", "message": "This movie is already loading."}
        if self._loading is not None:
            return {"state": "busy", "message": "Another movie is loading; try again shortly."}
        return None

    def refresh(self, body: Mapping[str, Any]) -> dict[str, Any]:
        _version, entries = self._read_watchlist()
        with self._mutex, self._open_catalog() as catalog:
            entry, run = self._movie(catalog, entries, body.get("run_id"))
            refusal = self._pause_state(catalog) or self._busy(entry.key)
            if refusal:
                return refusal
            row = catalog.get_refresh(entry.key)
            queued = row is not None and row["status"] == "queued"
            now = self._clock_ms()

            def _accept(status: str) -> dict[str, Any] | None:
                if catalog.accept_refresh(
                    entry.key, run.run_id, status=status, now_ms=now, min_interval_ms=REFRESH_INTERVAL_MS
                ):
                    return None
                last = catalog.get_refresh(entry.key)["requested_at_ms"]
                return {
                    "state": "too_soon",
                    "retry_at_ms": last + REFRESH_INTERVAL_MS,
                    "message": "One refresh per movie every 5 minutes.",
                }

            lock = self._lock_factory()
            if not lock.acquire():
                if run.user_choice == USER_CHOICE_PAUSED:
                    return {
                        "state": "refused",
                        "message": "This movie is paused, so the running tracker will not load it. "
                        "Resume it, or stop the tracker.",
                    }
                if not queued:
                    refused = _accept("queued")
                    if refused:
                        return refused
                return {"state": "queued", "message": "Queued for the running tracker."}

            started = False
            try:
                if queued:  # already accepted; the tracker stopped before serving it
                    catalog.set_refresh_status(entry.key, "running", now_ms=now)
                else:
                    refused = _accept("running")
                    if refused:
                        return refused
                self._start_load("refresh", parse_movie_link(entry.link), lock, lambda _c, _i: run.run_id)
                started = True
            finally:
                if not started:
                    lock.release()
            return {"state": "loading", "message": "Loading the movie page."}

    # -- adding --------------------------------------------------------

    def _add_entry(self, parsed: ParsedMovieLink, run: RunRecord) -> None:
        """Give ``run`` a default entry unless it has one; other movies are untouched."""
        with watchlist_lock(self.watchlist_path):
            _version, entries = self._read_watchlist()
            if any(e.run_id == run.run_id for e in entries):
                return
            entry = build_watchlist_entry(
                link=parsed.canonical_url, run_id=run.run_id, title=run.title, **self._defaults
            )
            save_watchlist([e for e in entries if e.key != entry.key] + [entry], self.watchlist_path)

    def _create(
        self, catalog: RunCatalog, parsed: ParsedMovieLink, choice: str, title: str,
        previous_run_id: str | None,
    ) -> RunRecord:
        if choice.startswith("continue "):
            run = catalog.continue_run(choice.split(" ", 1)[1], now_ms=self._clock_ms())
        else:
            run = catalog.start_new_release(
                title=title,
                link=parsed.canonical_url,
                previous_run_id=previous_run_id,
                now_ms=self._clock_ms(),
            )
        self._add_entry(parsed, run)
        return run

    def add(self, body: Mapping[str, Any]) -> dict[str, Any]:
        link, choice = body.get("link"), body.get("choice")
        if not isinstance(link, str) or len(link) > 500:
            raise PickerError(400, "Field 'link' must be a District movie link.")
        if choice is not None and (not isinstance(choice, str) or len(choice) > 200):
            raise PickerError(400, "Field 'choice' must be 'new' or 'continue <run_id>'.")
        try:
            parsed = parse_movie_link(link)
        except WatchlistError as exc:
            raise PickerError(400, f"Field 'link': {exc}") from None
        _version, entries = self._read_watchlist()  # a damaged file must stop us before any change

        try:
            with self._mutex, self._open_catalog() as catalog:
                decision = catalog.plan_add_movie(
                    title="", link=parsed.canonical_url, now_ms=self._clock_ms()
                )
                live = decision.existing_run
                if live is not None and any(e.run_id == live.run_id for e in entries):
                    return {"state": "selected", "run_id": live.run_id}
                archived = () if live is not None else decision.archived_runs
                if archived:
                    valid = {"new", *(f"continue {r.run_id}" for r in archived)}
                    if choice is None:
                        return {
                            "state": "needs_choice",
                            "suggested": decision.suggested_choice,
                            "runs": [
                                {
                                    "run_id": r.run_id,
                                    "title": r.title,
                                    "last_show_date": r.last_show_date,
                                    "archived_at_ms": r.archived_at_ms,
                                }
                                for r in archived
                            ],
                        }
                    if choice not in valid:
                        raise PickerError(400, "Field 'choice' must be 'new' or 'continue <run_id>'.")
                elif choice not in (None, "new"):
                    raise PickerError(400, "Field 'choice' names a run that is not archived.")

                refusal = self._pause_state(catalog) or self._busy(parsed.key)
                if refusal:
                    return refusal
                if live is not None:
                    self._add_entry(parsed, live)
                    return {"state": "added", "run_id": live.run_id}

                choice = choice or "new"
                previous = archived[0].run_id if archived else None
                title = title_from_link(parsed.canonical_url)
                lock = self._lock_factory()
                if lock.acquire():
                    def _finish(load_catalog: RunCatalog, info: Any) -> str:
                        found = info.title if info.title != parsed.key else title
                        run = self._create(load_catalog, parsed, choice, found, previous)
                        # This load counts as the movie's refresh for the next 5 minutes.
                        load_catalog.accept_refresh(
                            parsed.key, run.run_id, status="done",
                            now_ms=self._clock_ms(), min_interval_ms=REFRESH_INTERVAL_MS,
                        )
                        return run.run_id

                    self._start_load("add", parsed, lock, _finish)
                    return {"state": "loading", "message": "Loading the movie page."}

                run = self._create(catalog, parsed, choice, title, previous)
                catalog.accept_refresh(
                    parsed.key, run.run_id, status="queued",
                    now_ms=self._clock_ms(), min_interval_ms=REFRESH_INTERVAL_MS,
                )
                return {"state": "queued", "run_id": run.run_id, "message": "Added; queued for the tracker."}
        except WatchlistLockError as exc:
            raise PickerError(503, str(exc)) from None


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

class PickerServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    handler_class: type[BaseHTTPRequestHandler] | None = None  # set by the desktop app

    def __init__(self, service: PickerService) -> None:
        super().__init__(("127.0.0.1", 0), self.handler_class or PickerHandler)
        self.service = service
        self.token = secrets.token_urlsafe(32)
        self.stop_event = threading.Event()

    def handle_error(self, request: Any, client_address: Any) -> None:
        logger.debug("[PICKER] A connection ended with an error.")


class PickerHandler(BaseHTTPRequestHandler):
    server: PickerServer
    timeout = 10  # socket timeout, seconds
    server_version = "picker"
    sys_version = ""

    def log_message(self, *_args: Any) -> None:  # requests are never logged
        return

    def _send(self, status: int, payload: bytes, content_type: str, csp: str = CSP) -> None:
        self.send_response(status)
        for name, value in (
            ("Content-Type", content_type),
            ("Content-Length", str(len(payload))),
            ("Content-Security-Policy", csp),
            ("X-Content-Type-Options", "nosniff"),
            ("Referrer-Policy", "no-referrer"),
            ("Cache-Control", "no-store"),
        ):
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _json(self, status: int, data: Mapping[str, Any]) -> None:
        self._send(status, json.dumps(data).encode("utf-8"), "application/json; charset=utf-8")

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.close_connection = True
        self._json(code, {"error": "Request refused."})

    def _check_source(self, *, need_origin: bool) -> None:
        port = self.server.server_address[1]
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or hosts[0] not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            raise PickerError(403, "Bad Host.")
        origin = self.headers.get("Origin")
        if origin is None and not need_origin:
            return
        if origin != f"http://{hosts[0]}":
            raise PickerError(403, "Bad Origin.")

    def _check_token(self) -> None:
        sent = (self.headers.get(TOKEN_HEADER) or "").encode("utf-8", "replace")
        if not hmac.compare_digest(sent, self.server.token.encode("utf-8")):
            raise PickerError(401, "Missing or wrong token.")

    def _read_body(self) -> bytes:
        length = self.headers.get("Content-Length", "")
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"\d{1,9}", length):
            self.close_connection = True
            raise PickerError(411, "Content-Length is required.")
        if int(length) > MAX_BODY_BYTES:
            self.close_connection = True
            raise PickerError(413, "Request too large.")
        body = self.rfile.read(int(length))
        if len(body) != int(length):
            raise PickerError(400, "Incomplete request.")
        return body

    def _guard(self, action: Callable[[], None]) -> None:
        try:
            action()
        except PickerError as exc:
            self._json(exc.status, {"error": exc.message})
        except Exception as exc:  # noqa: BLE001
            logger.warning("[PICKER] Request failed (%s).", type(exc).__name__)
            self._json(500, {"error": "Internal error."})

    def do_GET(self) -> None:  # noqa: N802
        self._guard(self._get)

    def do_POST(self) -> None:  # noqa: N802
        self._guard(self._post)

    def _get(self) -> None:
        self._check_source(need_origin=False)
        url = urlsplit(self.path)
        if self._send_page(url.path):
            return
        if not url.path.startswith("/api/"):
            raise PickerError(404, "Not found.")
        self._check_token()
        service = self.server.service
        if url.path == "/api/status":  # polling is not user activity
            self._json(200, service.status())
            return
        service.touch()
        if url.path == "/api/movies":
            self._json(200, service.movies())
        elif url.path == "/api/listing":
            self._json(200, service.listing((parse_qs(url.query).get("run_id") or [""])[0]))
        else:
            raise PickerError(404, "Not found.")

    def _send_page(self, path: str) -> bool:
        """Send a static page or file; False when ``path`` is not one."""
        static = STATIC_FILES.get(path)
        if static is None:
            return False
        self._send(200, (PAGE_DIR / static[0]).read_bytes(), static[1])
        return True

    def _actions(self) -> dict[str, Callable[[Mapping[str, Any]], Mapping[str, Any]]]:
        service = self.server.service
        return {
            "/api/preview": service.preview,
            "/api/save": service.save,
            "/api/refresh": service.refresh,
            "/api/add": service.add,
        }

    def _post(self) -> None:
        body = self._read_body()  # read first so a refusal reaches the client cleanly
        self._check_source(need_origin=True)
        self._check_token()
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            raise PickerError(415, "Content-Type must be application/json.")
        try:
            data = json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError):
            raise PickerError(400, "Invalid JSON.") from None
        if not isinstance(data, dict):
            raise PickerError(400, "The request must be a JSON object.")
        service = self.server.service
        service.touch()
        if self.path == "/api/close":
            self._json(200, {"state": "closing"})
            self.server.stop_event.set()
            return
        actions = self._actions()
        if self.path not in actions:
            raise PickerError(404, "Not found.")
        self._json(200, actions[self.path](data))


def run_picker(
    service: PickerService,
    *,
    open_fn: Callable[[str], Any],
    print_fn: Callable[[str], Any] = print,
    poll_s: float = 0.5,
    add: bool = False,
) -> None:
    """Serve until Close, Ctrl+C or 30 idle minutes. The tracker is never touched."""
    server = PickerServer(service)
    serving = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
    serving.start()
    try:
        # The token travels only in the fragment, which browsers never send to a server.
        url = f"http://127.0.0.1:{server.server_address[1]}/#{server.token}" + ("&add" if add else "")
        try:
            opened = open_fn(url) is not False
        except Exception:  # noqa: BLE001 - any browser failure falls back to the printed address
            opened = False
        if opened:
            print_fn("Picker is open in your browser. Press Close there, or Ctrl+C here, to stop.")
        else:  # the only time the address with the token is shown; it is never logged
            print_fn("Could not open the default browser. Open this address by hand (keep it private):")
            print_fn(url)
            print_fn("Press Close there, or Ctrl+C here, to stop.")
        while not server.stop_event.wait(poll_s):
            if service.idle_expired():
                print_fn("Picker closed after 30 minutes without use.")
                break
    except KeyboardInterrupt:
        pass
    finally:
        service.close()
        server.shutdown()
        server.server_close()
        service.wait_idle()
        print_fn("Picker stopped.")
