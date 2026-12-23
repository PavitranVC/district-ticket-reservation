"""Validated watchlist storage for the multi-movie read-only seat tracker."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Mapping, Sequence
from urllib.parse import unquote, urlsplit


DEFAULT_WATCHLIST_PATH = Path("logs") / "multi" / "watchlist.json"
WATCHLIST_SCHEMA_VERSION = 1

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
_ENTRY_OPTIONAL_KEYS = frozenset({"dates", "weekdays", "must_have_show"})
_ENTRY_ALL_KEYS = _ENTRY_REQUIRED_KEYS | _ENTRY_OPTIONAL_KEYS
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
class WatchlistEntry:
    """Validated watchlist entry for one movie in one city."""

    link: str
    key: str
    run_id: str
    title: str
    chosen_theatres: tuple[str, ...]
    formats: tuple[str, ...]
    time_range: dict[str, str]
    wanted_rows: tuple[str, ...]
    seat_number_range: dict[str, int]
    seats_together: int
    alert_style: str
    dates: tuple[str, ...] = field(default_factory=tuple)
    weekdays: tuple[str, ...] = field(default_factory=tuple)
    must_have_show: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this entry to a JSON-compatible dictionary."""
        return {
            "link": self.link,
            "key": self.key,
            "run_id": self.run_id,
            "title": self.title,
            "chosen_theatres": list(self.chosen_theatres),
            "formats": list(self.formats),
            "dates": list(self.dates),
            "weekdays": list(self.weekdays),
            "time_range": dict(self.time_range),
            "wanted_rows": list(self.wanted_rows),
            "seat_number_range": dict(self.seat_number_range),
            "seats_together": self.seats_together,
            "alert_style": self.alert_style,
            "must_have_show": self.must_have_show,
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


def validate_entry(raw: WatchlistEntry | Mapping[str, Any]) -> WatchlistEntry:
    """Validate and normalize a single watchlist entry."""
    if isinstance(raw, WatchlistEntry):
        data: Mapping[str, Any] = raw.to_dict()
    elif isinstance(raw, Mapping):
        data = raw
    else:
        raise WatchlistError("Watchlist entry must be a mapping or WatchlistEntry.")

    unknown_keys = set(data.keys()) - _ENTRY_ALL_KEYS
    if unknown_keys:
        raise WatchlistError(f"Watchlist entry has unknown field(s): {sorted(unknown_keys)}.")

    missing_keys = _ENTRY_REQUIRED_KEYS - set(data.keys())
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
    chosen_theatres = _require_str_list(data["chosen_theatres"], "chosen_theatres")
    formats = _require_str_list(data["formats"], "formats")
    dates = _require_dates(data.get("dates"))
    weekdays = _require_weekdays(data.get("weekdays"))
    if not dates and not weekdays:
        raise WatchlistError("Watchlist entry must specify at least one date or weekday.")

    time_range = _require_time_range(data["time_range"])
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

    return WatchlistEntry(
        link=parsed_link.canonical_url,
        key=key_str,
        run_id=run_id,
        title=title,
        chosen_theatres=chosen_theatres,
        formats=formats,
        dates=dates,
        weekdays=weekdays,
        time_range=time_range,
        wanted_rows=wanted_rows,
        seat_number_range=seat_number_range,
        seats_together=seats_together,
        alert_style=alert_style,
        must_have_show=must_have_show,
    )


def build_watchlist_entry(
    *,
    link: str,
    run_id: str,
    title: str,
    chosen_theatres: Sequence[str],
    formats: Sequence[str],
    time_range: Mapping[str, str],
    wanted_rows: Sequence[str],
    seat_number_range: Mapping[str, int],
    seats_together: int,
    alert_style: str,
    dates: Sequence[str] | None = None,
    weekdays: Sequence[str] | None = None,
    must_have_show: str | None = None,
) -> WatchlistEntry:
    """Convenience constructor that derives ``key`` from ``link`` and validates all fields."""
    parsed = parse_movie_link(link)
    return validate_entry(
        {
            "link": parsed.canonical_url,
            "key": parsed.key,
            "run_id": run_id,
            "title": title,
            "chosen_theatres": list(chosen_theatres),
            "formats": list(formats),
            "dates": list(dates or ()),
            "weekdays": list(weekdays or ()),
            "time_range": dict(time_range),
            "wanted_rows": list(wanted_rows),
            "seat_number_range": dict(seat_number_range),
            "seats_together": seats_together,
            "alert_style": alert_style,
            "must_have_show": must_have_show,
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
        os.replace(tmp_path, target_path)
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
        raw_text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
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
    if isinstance(version, bool) or version != WATCHLIST_SCHEMA_VERSION:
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
    _atomic_write_json(target, payload)
    return target
