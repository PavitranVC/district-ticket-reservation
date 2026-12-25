"""Validated watchlist storage for the multi-movie read-only seat tracker."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from datetime import date
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import unquote, urlsplit


logger = logging.getLogger("ticket_bot.watchlist")

DEFAULT_WATCHLIST_PATH = Path("logs") / "multi" / "watchlist.json"
WATCHLIST_SCHEMA_VERSION = 2
_SUPPORTED_VERSIONS = (1, 2)
FORMAT_NOT_SHOWN = "Format not shown"

ALLOWED_HOSTS = frozenset({"district.in", "www.district.in"})
CANONICAL_HOST = "www.district.in"
ALLOWED_ALERT_STYLES = frozenset({"off", "silent", "ring"})

_ENTRY_REQUIRED_KEYS = frozenset(
    {
        "link",
        "key",
        "run_id",
        "title",
        "chosen_theatres",
        "formats",
        "time_range",
        "wanted_rows",
        "seat_number_range",
        "seats_together",
        "alert_style",
    }
)
_ENTRY_OPTIONAL_KEYS = frozenset({"dates", "weekdays", "must_have_show", "starred"})
MAX_STARRED_SHOWS = 4  # per movie; more would leave no time to read each of them often
_ENTRY_ALL_KEYS = _ENTRY_REQUIRED_KEYS | _ENTRY_OPTIONAL_KEYS
_CHOICE_KEYS = frozenset({"picks", "skips", "follows"})
_LEGACY_FILTER_KEYS = frozenset({"chosen_theatres", "formats", "dates", "weekdays", "time_range"})
_FOLLOW_KEYS = frozenset({"theatres", "formats", "dates", "weekdays", "time_range"})
_TOP_LEVEL_KEYS = frozenset({"version", "entries"})

_CINEMA_ID_RE = re.compile(r"-CD\d+", re.IGNORECASE)
_MOVIE_PATH_RE = re.compile(r"^/movies/([A-Za-z0-9][A-Za-z0-9._~-]*)-MV(\d+)/?$", re.IGNORECASE)
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_TIME_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_CITY_TICKETS_RE = re.compile(r"-movie-tickets-in-([a-z0-9]+(?:-[a-z0-9]+)*)$", re.IGNORECASE)
_CITY_SHORT_TICKETS_RE = re.compile(r"-tickets-in-([a-z0-9]+(?:-[a-z0-9]+)*)$", re.IGNORECASE)
_CITY_IN_RE = re.compile(r"-in-([a-z0-9]+(?:-[a-z0-9]+)*)$", re.IGNORECASE)

_WEEKDAY_MAP: dict[str, str] = {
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


class WatchlistError(ValueError):
    """Raised when a movie link, watchlist entry, or watchlist file is invalid."""


@dataclass(frozen=True)
class ParsedMovieLink:
    """Canonicalized District.in movie URL with extracted identifiers."""

    canonical_url: str
    movie_id: str
    city: str
    key: str


@dataclass(frozen=True)
class FollowRule:
    """One "track every show like this" rule. An empty field means "any"."""

    theatres: tuple[str, ...] = ()
    formats: tuple[str, ...] = ()
    dates: tuple[str, ...] = ()
    weekdays: tuple[str, ...] = ()
    time_range: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "theatres": list(self.theatres),
            "formats": list(self.formats),
            "dates": list(self.dates),
            "weekdays": list(self.weekdays),
            "time_range": dict(self.time_range) if self.time_range else None,
        }


@dataclass(frozen=True)
class WatchlistEntry:
    """Validated watchlist entry for one movie in one city."""

    link: str
    key: str
    run_id: str
    title: str
    wanted_rows: tuple[str, ...]
    seat_number_range: dict[str, int]
    seats_together: int
    alert_style: str
    picks: tuple[str, ...] = ()
    skips: tuple[str, ...] = ()
    follows: tuple[FollowRule, ...] = ()
    must_have_show: str | None = None
    starred: tuple[str, ...] = ()

    @property
    def stars(self) -> tuple[str, ...]:
        """Shows that get more snapshots: the must-have show and every other starred one."""
        return tuple(dict.fromkeys((*filter(None, (self.must_have_show,)), *self.starred)))

    # Read-only summaries of the follow rules for display and defaults. Never used for matching.
    def _union(self, name: str) -> tuple[str, ...]:
        return tuple(dict.fromkeys(v for rule in self.follows for v in getattr(rule, name)))

    @property
    def chosen_theatres(self) -> tuple[str, ...]:
        return self._union("theatres")

    @property
    def formats(self) -> tuple[str, ...]:
        return self._union("formats")

    @property
    def dates(self) -> tuple[str, ...]:
        return self._union("dates")

    @property
    def weekdays(self) -> tuple[str, ...]:
        return self._union("weekdays")

    @property
    def time_range(self) -> dict[str, str]:
        ranges = [rule.time_range for rule in self.follows if rule.time_range]
        if not ranges:
            return {"start": "00:00", "end": "23:59"}
        return {"start": min(r["start"] for r in ranges), "end": max(r["end"] for r in ranges)}

    def to_dict(self) -> dict[str, Any]:
        """Serialize this entry to a JSON-compatible dictionary."""
        return {
            "link": self.link,
            "key": self.key,
            "run_id": self.run_id,
            "title": self.title,
            "picks": list(self.picks),
            "skips": list(self.skips),
            "follows": [rule.to_dict() for rule in self.follows],
            "wanted_rows": list(self.wanted_rows),
            "seat_number_range": dict(self.seat_number_range),
            "seats_together": self.seats_together,
            "alert_style": self.alert_style,
            "must_have_show": self.must_have_show,
            **({"starred": list(self.starred)} if self.starred else {}),
        }


def _extract_city_from_slug(slug: str) -> str:
    """Extract a normalized lowercase city slug from a District movie URL slug."""
    cleaned = slug.strip("-").lower()
    for pattern in (_CITY_TICKETS_RE, _CITY_SHORT_TICKETS_RE, _CITY_IN_RE):
        match = pattern.search(cleaned)
        if match:
            city = match.group(1).strip("-")
            if city:
                return city
    return "unknown"


def make_movie_key(movie_id: str, city: str) -> str:
    """Build the canonical normalized watchlist key from MV digits and city."""
    clean_id = str(movie_id or "").strip()
    if not clean_id.isdigit():
        raise WatchlistError(f"Invalid movie id for key: {movie_id!r}.")
    clean_city = str(city or "").strip().lower() or "unknown"
    return f"mv{clean_id}|{clean_city}"


def parse_movie_link(raw_url: str) -> ParsedMovieLink:
    """Validate and canonicalize a District.in movie link.

    Accepts only ``https`` URLs on ``district.in`` or ``www.district.in`` with
    no userinfo, no custom port, no whitespace/backslashes, and a ``/movies/``
    path ending in ``-MV<digits>``. Drops query strings and fragments.
    """
    if not isinstance(raw_url, str) or not raw_url:
        raise WatchlistError("Movie link must be a non-empty string.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw_url):
        raise WatchlistError("Movie link must not contain whitespace or control characters.")
    if "\\" in raw_url:
        raise WatchlistError("Movie link must not contain backslashes.")

    try:
        parsed = urlsplit(raw_url)
    except ValueError as exc:
        raise WatchlistError(f"Movie link could not be parsed: {exc}") from exc

    if parsed.scheme.lower() != "https":
        raise WatchlistError(f"Movie link must use https://, got scheme {parsed.scheme!r}.")

    netloc = parsed.netloc
    if not netloc:
        raise WatchlistError("Movie link is missing a hostname.")
    if "@" in netloc or parsed.username is not None or parsed.password is not None:
        raise WatchlistError("Movie link must not contain username/password (userinfo).")
    if netloc.endswith(":"):
        raise WatchlistError("Movie link must not contain a custom or empty port.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise WatchlistError(f"Movie link has an invalid port: {exc}") from exc
    if port is not None and port != 443:
        raise WatchlistError(f"Movie link must not use a custom port (got :{port}).")

    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise WatchlistError(
            f"Movie link host must be district.in or www.district.in, got {host!r}."
        )

    path = parsed.path or ""
    decoded_path = unquote(path)
    if "\\" in decoded_path or "%2f" in path.lower() or "%5c" in path.lower():
        raise WatchlistError("Movie link path must not contain encoded slashes or backslashes.")
    if "//" in path or any(seg in {".", ".."} for seg in path.split("/")):
        raise WatchlistError("Movie link path contains invalid segments.")

    if "/cinemas/" in path.lower() or _CINEMA_ID_RE.search(path):
        raise WatchlistError(
            "Cinema links (-CD<digits>) are not supported; provide a /movies/...-MV<digits> link."
        )

    match = _MOVIE_PATH_RE.match(path)
    if not match:
        raise WatchlistError(
            "Movie link path must match /movies/<slug>-MV<digits>."
        )

    slug = match.group(1)
    movie_id = match.group(2)
    city = _extract_city_from_slug(slug)
    canonical_url = f"https://{CANONICAL_HOST}/movies/{slug}-MV{movie_id}"
    key = make_movie_key(movie_id, city)
    return ParsedMovieLink(
        canonical_url=canonical_url,
        movie_id=movie_id,
        city=city,
        key=key,
    )


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise WatchlistError(f"Field '{field_name}' must be a string.")
    cleaned = value.strip()
    if not cleaned:
        raise WatchlistError(f"Field '{field_name}' must not be empty.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise WatchlistError(f"Field '{field_name}' must not contain control characters.")
    return cleaned


def _require_str_list(
    value: Any,
    field_name: str,
    *,
    allow_empty: bool = False,
    uppercase: bool = False,
) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise WatchlistError(f"Field '{field_name}' must be a list of strings.")
    result: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(value):
        cleaned = _require_non_empty_str(item, f"{field_name}[{idx}]")
        if uppercase:
            cleaned = cleaned.upper()
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    if not allow_empty and not result:
        raise WatchlistError(f"Field '{field_name}' must contain at least one item.")
    return tuple(result)


def _require_dates(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise WatchlistError("Field 'dates' must be a list of YYYY-MM-DD strings.")
    result: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(value):
        cleaned = _require_non_empty_str(item, f"dates[{idx}]")
        if not _ISO_DATE_RE.match(cleaned):
            raise WatchlistError(f"Field 'dates[{idx}]' must be YYYY-MM-DD, got {cleaned!r}.")
        try:
            date.fromisoformat(cleaned)
        except ValueError as exc:
            raise WatchlistError(f"Field 'dates[{idx}]' is not a valid calendar date: {cleaned!r}.") from exc
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return tuple(result)


def _require_weekdays(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise WatchlistError("Field 'weekdays' must be a list of weekday names.")
    result: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(value):
        cleaned = _require_non_empty_str(item, f"weekdays[{idx}]").lower()
        canonical = _WEEKDAY_MAP.get(cleaned)
        if canonical is None:
            raise WatchlistError(f"Field 'weekdays[{idx}]' is not a valid weekday: {item!r}.")
        if canonical not in seen:
            seen.add(canonical)
            result.append(canonical)
    return tuple(result)


def _require_time_range(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise WatchlistError("Field 'time_range' must be an object with 'start' and 'end'.")
    if set(value.keys()) != {"start", "end"}:
        raise WatchlistError("Field 'time_range' must contain exact keys 'start' and 'end'.")
    start = _require_non_empty_str(value["start"], "time_range.start")
    end = _require_non_empty_str(value["end"], "time_range.end")
    start_m = _TIME_HHMM_RE.match(start)
    end_m = _TIME_HHMM_RE.match(end)
    if not start_m:
        raise WatchlistError(f"Field 'time_range.start' must be HH:MM (24-hour), got {start!r}.")
    if not end_m:
        raise WatchlistError(f"Field 'time_range.end' must be HH:MM (24-hour), got {end!r}.")
    start_min = int(start_m.group(1)) * 60 + int(start_m.group(2))
    end_min = int(end_m.group(1)) * 60 + int(end_m.group(2))
    if start_min >= end_min:
        raise WatchlistError(
            f"Field 'time_range' must have start < end, got {start!r} to {end!r}."
        )
    return {"start": start, "end": end}


def _require_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise WatchlistError(f"Field '{field_name}' must be an integer.")
    return value


def _require_seat_number_range(value: Any) -> dict[str, int]:
    if not isinstance(value, Mapping):
        raise WatchlistError("Field 'seat_number_range' must be an object with 'min' and 'max'.")
    if set(value.keys()) != {"min", "max"}:
        raise WatchlistError("Field 'seat_number_range' must contain exact keys 'min' and 'max'.")
    min_seat = _require_int(value["min"], "seat_number_range.min")
    max_seat = _require_int(value["max"], "seat_number_range.max")
    if min_seat < 1:
        raise WatchlistError("Field 'seat_number_range.min' must be >= 1.")
    if max_seat < min_seat:
        raise WatchlistError("Field 'seat_number_range.max' must be >= 'min'.")
    return {"min": min_seat, "max": max_seat}


def _follow_from_legacy(data: Mapping[str, Any]) -> FollowRule:
    """Validate the version 1 filter fields and turn them into one follow rule."""
    theatres = _require_str_list(data["chosen_theatres"], "chosen_theatres")
    formats = _require_str_list(data["formats"], "formats")
    dates = _require_dates(data.get("dates"))
    weekdays = _require_weekdays(data.get("weekdays"))
    if not dates and not weekdays:
        raise WatchlistError("Watchlist entry must specify at least one date or weekday.")
    time_range = _require_time_range(data["time_range"])
    return FollowRule(theatres, formats, dates, weekdays, time_range)


def validate_follow(raw: FollowRule | Mapping[str, Any]) -> FollowRule:
    """Validate one follow rule; a rule with every field empty is rejected."""
    if isinstance(raw, FollowRule):
        data: Mapping[str, Any] = raw.to_dict()
    elif isinstance(raw, Mapping):
        data = raw
    else:
        raise WatchlistError("Each follow rule must be an object.")
    unknown = set(data.keys()) - _FOLLOW_KEYS
    if unknown:
        raise WatchlistError(f"Follow rule has unknown field(s): {sorted(unknown)}.")
    raw_time = data.get("time_range")
    rule = FollowRule(
        theatres=_require_str_list(data.get("theatres") or [], "follows.theatres", allow_empty=True),
        formats=_require_str_list(data.get("formats") or [], "follows.formats", allow_empty=True),
        dates=_require_dates(data.get("dates")),
        weekdays=_require_weekdays(data.get("weekdays")),
        time_range=_require_time_range(raw_time) if raw_time else None,
    )
    if not (rule.theatres or rule.formats or rule.dates or rule.weekdays or rule.time_range):
        raise WatchlistError("A follow rule must fill at least one field.")
    return rule


def validate_entry(raw: WatchlistEntry | Mapping[str, Any]) -> WatchlistEntry:
    """Validate and normalize a single watchlist entry."""
    if isinstance(raw, WatchlistEntry):
        data: Mapping[str, Any] = raw.to_dict()
    elif isinstance(raw, Mapping):
        data = raw
    else:
        raise WatchlistError("Watchlist entry must be a mapping or WatchlistEntry.")

    new_format = bool(_CHOICE_KEYS & set(data.keys()))
    allowed_keys, required_keys = _ENTRY_ALL_KEYS, _ENTRY_REQUIRED_KEYS
    if new_format:
        allowed_keys = (_ENTRY_ALL_KEYS - _LEGACY_FILTER_KEYS) | _CHOICE_KEYS
        required_keys = _ENTRY_REQUIRED_KEYS - _LEGACY_FILTER_KEYS

    unknown_keys = set(data.keys()) - allowed_keys
    if unknown_keys:
        raise WatchlistError(f"Watchlist entry has unknown field(s): {sorted(unknown_keys)}.")

    missing_keys = required_keys - set(data.keys())
    if missing_keys:
        raise WatchlistError(f"Watchlist entry is missing required field(s): {sorted(missing_keys)}.")

    parsed_link = parse_movie_link(data["link"])

    raw_key = data["key"]
    if raw_key is not None:
        key_str = _require_non_empty_str(raw_key, "key")
        if key_str != parsed_link.key:
            raise WatchlistError(
                f"Entry key {key_str!r} does not match link-derived key {parsed_link.key!r}."
            )
    else:
        key_str = parsed_link.key

    run_id = _require_non_empty_str(data["run_id"], "run_id")
    if not _RUN_ID_RE.match(run_id):
        raise WatchlistError(
            f"Field 'run_id' contains invalid characters or length: {run_id!r}."
        )

    title = _require_non_empty_str(data["title"], "title")
    if new_format:
        picks = _require_str_list(data.get("picks") or [], "picks", allow_empty=True)
        skips = _require_str_list(data.get("skips") or [], "skips", allow_empty=True)
        raw_follows = data.get("follows") or []
        if not isinstance(raw_follows, (list, tuple)):
            raise WatchlistError("Field 'follows' must be a list of rules.")
        follows = tuple(validate_follow(rule) for rule in raw_follows)
    else:
        picks, skips = (), ()
        follows = (_follow_from_legacy(data),)

    wanted_rows = _require_str_list(data["wanted_rows"], "wanted_rows", uppercase=True)
    seat_number_range = _require_seat_number_range(data["seat_number_range"])

    seats_together = _require_int(data["seats_together"], "seats_together")
    if seats_together < 1:
        raise WatchlistError("Field 'seats_together' must be >= 1.")
    span = seat_number_range["max"] - seat_number_range["min"] + 1
    if seats_together > span:
        raise WatchlistError(
            f"Field 'seats_together' ({seats_together}) exceeds seat_number_range width ({span})."
        )

    alert_style = data["alert_style"]
    if not isinstance(alert_style, str) or alert_style not in ALLOWED_ALERT_STYLES:
        raise WatchlistError(
            f"Field 'alert_style' must be one of {sorted(ALLOWED_ALERT_STYLES)}, got {alert_style!r}."
        )

    raw_must_have = data.get("must_have_show")
    must_have_show: str | None
    if raw_must_have is None:
        must_have_show = None
    else:
        must_have_show = _require_non_empty_str(raw_must_have, "must_have_show")
        if must_have_show in skips:
            raise WatchlistError("Field 'must_have_show' is also in 'skips'.")
        if not follows and must_have_show not in picks:
            raise WatchlistError("Field 'must_have_show' is not tracked by any pick or follow rule.")
    starred = _require_str_list(data.get("starred") or [], "starred", allow_empty=True)
    if any(key in skips for key in starred):
        raise WatchlistError("Field 'starred' has a show that is also in 'skips'.")
    if not follows and any(key not in picks for key in starred):
        raise WatchlistError("Field 'starred' has a show that is not tracked by any pick or follow rule.")
    if len({*starred, *filter(None, (must_have_show,))}) > MAX_STARRED_SHOWS:
        raise WatchlistError(f"Field 'starred' can have at most {MAX_STARRED_SHOWS} shows for one movie.")

    return WatchlistEntry(
        link=parsed_link.canonical_url,
        key=key_str,
        run_id=run_id,
        title=title,
        picks=picks,
        skips=skips,
        follows=follows,
        wanted_rows=wanted_rows,
        seat_number_range=seat_number_range,
        seats_together=seats_together,
        alert_style=alert_style,
        must_have_show=must_have_show,
        starred=starred,
    )


def build_watchlist_entry(
    *,
    link: str,
    run_id: str,
    title: str,
    wanted_rows: Sequence[str],
    seat_number_range: Mapping[str, int],
    seats_together: int,
    alert_style: str,
    chosen_theatres: Sequence[str] | None = None,
    formats: Sequence[str] | None = None,
    time_range: Mapping[str, str] | None = None,
    dates: Sequence[str] | None = None,
    weekdays: Sequence[str] | None = None,
    must_have_show: str | None = None,
    starred: Sequence[str] | None = None,
    picks: Sequence[str] | None = None,
    skips: Sequence[str] | None = None,
    follows: Sequence[FollowRule | Mapping[str, Any]] | None = None,
) -> WatchlistEntry:
    """Convenience constructor that derives ``key`` from ``link`` and validates all fields.

    The single-filter arguments (``chosen_theatres``, ``formats``, ...) make one follow rule.
    """
    parsed = parse_movie_link(link)
    rules: list[FollowRule | Mapping[str, Any]] = []
    if chosen_theatres is not None or formats is not None or time_range is not None:
        rules.append(
            _follow_from_legacy(
                {
                    "chosen_theatres": list(chosen_theatres or ()),
                    "formats": list(formats or ()),
                    "dates": list(dates or ()),
                    "weekdays": list(weekdays or ()),
                    "time_range": dict(time_range or {}),
                }
            )
        )
    elif dates or weekdays:
        raise WatchlistError("'dates'/'weekdays' need 'chosen_theatres', 'formats' and 'time_range' too.")
    rules.extend(follows or ())
    return validate_entry(
        {
            "link": parsed.canonical_url,
            "key": parsed.key,
            "run_id": run_id,
            "title": title,
            "picks": list(picks or ()),
            "skips": list(skips or ()),
            "follows": rules,
            "wanted_rows": list(wanted_rows),
            "seat_number_range": dict(seat_number_range),
            "seats_together": seats_together,
            "alert_style": alert_style,
            "must_have_show": must_have_show,
            "starred": list(starred or ()),
        }
    )


def validate_watchlist(entries: Sequence[WatchlistEntry | Mapping[str, Any]]) -> list[WatchlistEntry]:
    """Validate all watchlist entries and ensure unique keys and run_ids."""
    if not isinstance(entries, (list, tuple)):
        raise WatchlistError("Watchlist entries must be a list.")
    validated: list[WatchlistEntry] = []
    seen_keys: set[str] = set()
    seen_runs: set[str] = set()
    for idx, raw in enumerate(entries):
        try:
            entry = validate_entry(raw)
        except WatchlistError as exc:
            raise WatchlistError(f"Invalid watchlist entry at index {idx}: {exc}") from exc
        if entry.key in seen_keys:
            raise WatchlistError(f"Duplicate movie key in watchlist: {entry.key!r}.")
        if entry.run_id in seen_runs:
            raise WatchlistError(f"Duplicate run_id in watchlist: {entry.run_id!r}.")
        seen_keys.add(entry.key)
        seen_runs.add(entry.run_id)
        validated.append(entry)
    return validated


def _atomic_write_json(target_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write UTF-8 JSON to ``target_path`` using tmp + fsync + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target_path.parent),
            prefix=".watchlist_",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(raw)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        for attempt in range(20):
            try:
                os.replace(tmp_path, target_path)
                break
            except PermissionError:
                # Windows refuses the swap while the tracker is reading the file.
                if attempt == 19:
                    raise
                time.sleep(0.05)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def load_watchlist(path: str | Path = DEFAULT_WATCHLIST_PATH) -> list[WatchlistEntry]:
    """Load and strictly validate a watchlist file without ever modifying it.

    Returns an empty list if ``path`` does not exist yet. If the file exists and
    is damaged, raises :class:`WatchlistError` and leaves the file untouched.
    """
    target = Path(path)
    if not target.exists():
        return []
    if not target.is_file():
        raise WatchlistError(f"Watchlist path is not a regular file: {target}")

    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise WatchlistError(f"Failed to read watchlist file {target}: {exc}") from exc
    return _parse_watchlist(raw, target)


def _parse_watchlist(raw: bytes, target: Path) -> list[WatchlistEntry]:
    try:
        raw_text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WatchlistError(f"Failed to read watchlist file {target}: {exc}") from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise WatchlistError(f"Watchlist file {target} contains invalid JSON: {exc}") from exc

    if not isinstance(data, Mapping):
        raise WatchlistError(f"Watchlist file {target} must contain a top-level JSON object.")

    unknown_top = set(data.keys()) - _TOP_LEVEL_KEYS
    if unknown_top:
        raise WatchlistError(
            f"Watchlist file {target} has unknown top-level key(s): {sorted(unknown_top)}."
        )
    if set(data.keys()) != _TOP_LEVEL_KEYS:
        missing_top = _TOP_LEVEL_KEYS - set(data.keys())
        raise WatchlistError(
            f"Watchlist file {target} is missing top-level key(s): {sorted(missing_top)}."
        )

    version = data["version"]
    if isinstance(version, bool) or version not in _SUPPORTED_VERSIONS:
        raise WatchlistError(
            f"Watchlist file {target} has unsupported schema version {version!r} "
            f"(expected {WATCHLIST_SCHEMA_VERSION})."
        )

    raw_entries = data["entries"]
    if not isinstance(raw_entries, list):
        raise WatchlistError(f"Watchlist file {target} field 'entries' must be a list.")

    return validate_watchlist(raw_entries)


def save_watchlist(
    entries: Sequence[WatchlistEntry | Mapping[str, Any]],
    path: str | Path = DEFAULT_WATCHLIST_PATH,
) -> Path:
    """Validate all entries and atomically persist the watchlist JSON file."""
    target = Path(path)
    validated = validate_watchlist(entries)
    payload = {
        "version": WATCHLIST_SCHEMA_VERSION,
        "entries": [entry.to_dict() for entry in validated],
    }
    _backup_old_format(target)
    _atomic_write_json(target, payload)
    return target


def _backup_old_format(target: Path) -> None:
    """Keep a copy of a version 1 file before it is first rewritten; never overwrite one."""
    if not target.is_file():
        return
    raw = target.read_bytes()
    try:
        if json.loads(raw.decode("utf-8")).get("version") != 1:
            return
    except (ValueError, AttributeError):
        return
    try:
        with open(target.with_name(target.name + ".v1.bak"), "xb") as handle:
            handle.write(raw)
    except FileExistsError:
        pass


class WatchlistLockError(WatchlistError):
    """Raised when another writer holds the watchlist lock for too long."""


@contextlib.contextmanager
def watchlist_lock(path: str | Path = DEFAULT_WATCHLIST_PATH, *, timeout_s: float = 5.0):
    """Exclusive lock for load-change-save; the OS drops it if the process dies.

    Not re-entrant, and separate from the tracker lock. Never hold it across a prompt.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target.with_name(target.name + ".lock"), "a+b") as handle:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                _lock_first_byte(handle, True)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise WatchlistLockError("The watchlist is busy; try again.") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            _lock_first_byte(handle, False)


def _lock_first_byte(handle: Any, lock: bool) -> None:
    if os.name == "nt":
        import msvcrt  # noqa: PLC0415

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK if lock else msvcrt.LK_UNLCK, 1)
    else:
        import fcntl  # noqa: PLC0415

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB if lock else fcntl.LOCK_UN)


def read_watchlist_versioned(path: str | Path) -> tuple[str, list[WatchlistEntry]]:
    """Entries plus a hash of the exact bytes they were read from."""
    target = Path(path)
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        return "absent", []
    return hashlib.sha256(raw).hexdigest(), _parse_watchlist(raw, target)


class WatchlistWatcher:
    """Reload ``watchlist.json`` when it changes, keeping the last good version."""

    def __init__(self, path: str | Path, *, warn: Callable[[str], Any] | None = None) -> None:
        self.path = Path(path)
        self.entries: list[WatchlistEntry] = []
        self._warn = warn or logger.warning
        self._seen: bytes | None = None
        self._polled = False

    def poll(self) -> bool:
        """Return True when a new valid version was loaded into :attr:`entries`."""
        try:
            raw: bytes | None = self.path.read_bytes()
        except OSError:
            raw = None
        if self._polled and raw == self._seen:
            return False
        self._polled, self._seen = True, raw
        try:
            if raw is None:
                raise WatchlistError(f"Watchlist file {self.path} is missing or unreadable.")
            self.entries = _parse_watchlist(raw, self.path)
        except WatchlistError as exc:
            self._warn(f"[WATCHLIST] Keeping the last good version: {exc}")
            return False
        return True
