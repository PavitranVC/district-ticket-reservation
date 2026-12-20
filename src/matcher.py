"""Strict matching logic for movies, theatres, formats, dates, and showtime windows."""

from __future__ import annotations

from dataclasses import dataclass
import re

from src.config import TargetConfig


_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_TIME_12H_RE = re.compile(r"\b(\d{1,2})[:.](\d{2})\s*([AaPp][Mm])\b")
_TIME_24H_RE = re.compile(r"\b([01]?\d|2[0-3])[:.](\d{2})\b")
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_WORD_NUM_RE = re.compile(r"\b(\d{1,2})\b")

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

_SOLD_OUT_MARKERS = (
    "sold out",
    "housefull",
    "house full",
    "unavailable",
    "not available",
    "booking closed",
    "closed",
    "disabled",
)

_KNOWN_OTHER_FORMATS = (
    "imax 3d",
    "4dx",
    "screenx",
    "mx4d",
    "ms infinity",
    "infinity vision",
    "insignia",
    "p xl",
    "pxl",
    "ice",
)


@dataclass(frozen=True, slots=True)
class ShowtimeCandidate:
    """A candidate showtime slot scraped from a theatre listing."""

    time_text: str
    format_text: str = ""
    theatre_name: str = ""
    status_text: str = ""
    is_available: bool = True
    dom_index: int = -1
    href: str | None = None


@dataclass(frozen=True, slots=True)
class MatchedShowtime:
    """A showtime candidate validated against target rules and ranked by preference."""

    candidate: ShowtimeCandidate
    minutes_from_midnight: int
    delta_minutes: int
    exact_time_match: bool


def normalize_text(text: str) -> str:
    """Lowercase and collapse punctuation/whitespace into single spaces."""
    return _NON_ALNUM_RE.sub(" ", text.lower()).strip()


def _has_normalized_phrase(cand_tokens: list[str], phrase: str) -> bool:
    """Return True if ``phrase`` appears as a contiguous token sequence in ``cand_tokens``."""
    phrase_tokens = phrase.split()
    if not phrase_tokens or len(phrase_tokens) > len(cand_tokens):
        return False
    if len(phrase_tokens) == 1:
        return phrase_tokens[0] in cand_tokens
    n = len(phrase_tokens)
    for idx in range(len(cand_tokens) - n + 1):
        if cand_tokens[idx : idx + n] == phrase_tokens:
            return True
    return False


def match_movie_title(candidate_title: str, target: TargetConfig) -> bool:
    """Return True if ``candidate_title`` matches configured movie aliases.

    Handles variants such as ``Dune: Part Three``, ``Dune 3``, ``Dune Messiah``,
    and ``Dune (IMAX 2D)`` while rejecting titles containing excluded keywords.
    """
    norm_candidate = normalize_text(candidate_title)
    if not norm_candidate:
        return False

    for bad in target.movie_exclude_keywords:
        norm_bad = normalize_text(bad)
        if norm_bad and norm_bad in norm_candidate:
            return False

    candidate_tokens = norm_candidate.split()
    for alias in target.movie_names:
        norm_alias = normalize_text(alias)
        if not norm_alias:
            continue
        if norm_candidate == norm_alias or _has_normalized_phrase(candidate_tokens, norm_alias):
            return True
    return False


def match_theatre(theatre_name: str, target: TargetConfig) -> bool:
    """Strictly verify theatre matches target rules and rejects excluded venues."""
    norm = normalize_text(theatre_name)
    if not norm:
        return False

    for excluded in target.theatre_exclude:
        norm_ex = normalize_text(excluded)
        if norm_ex and norm_ex in norm:
            return False

    for req in target.theatre_required_all:
        norm_req = normalize_text(req)
        if norm_req and norm_req not in norm:
            return False

    if target.theatre_required_any:
        if not any(normalize_text(tok) in norm for tok in target.theatre_required_any if normalize_text(tok)):
            return False

    return True


def match_format(format_text: str, required_format: str | None) -> bool:
    """Strictly validate screen format while supporting standard 2D Dolby Atmos and untagged 2D buttons."""
    if required_format is None or normalize_text(required_format) in {"", "any", "all"}:
        return True

    norm_req = normalize_text(required_format)
    norm_cand = normalize_text(format_text)
    cand_tokens = norm_cand.split() if norm_cand else []

    if norm_req == "imax 2d":
        if not norm_cand:
            return False
        has_imax = "imax" in cand_tokens
        has_2d = "2d" in cand_tokens
        has_3d = "3d" in cand_tokens
        if not (has_imax and has_2d) or has_3d:
            return False
        for other in ("4dx", "mx4d", "screenx", "ice"):
            if _has_normalized_phrase(cand_tokens, other):
                return False
        return True

    req_tokens = norm_req.split()
    if len(req_tokens) == 1:
        tok = req_tokens[0]
        if tok in {"2d", "3d"}:
            if any(_has_normalized_phrase(cand_tokens, other) for other in _KNOWN_OTHER_FORMATS) or "imax" in cand_tokens:
                return False
            # District often omits "2D" on standard 2D showtime buttons (e.g. "1:05 PM" or "DOLBY ATMOS")
            if tok == "2d" and "3d" not in cand_tokens:
                return True
        if not norm_cand:
            return False
        return tok in cand_tokens

    if not norm_cand:
        return False

    if "2d" in req_tokens and "3d" in cand_tokens:
        return False
    if "3d" in req_tokens and "2d" in cand_tokens:
        return False
    return all(tok in cand_tokens for tok in req_tokens)


def match_date_label(date_text: str, target_date: str, month_hint: str | None = None) -> bool:
    """Return True if a date pill/tab label represents ``target_date`` (e.g., ``27``).

    Matches formats like ``27``, ``Sun 27``, ``27 Dec``, ``DEC 27``, ``2026-12-27``,
    while ignoring clock times (``1:27 PM``) and verifying ISO month hints.
    """
    cleaned = date_text.strip()
    if not cleaned:
        return False

    if _TIME_12H_RE.search(cleaned):
        return False

    effective_month_hint = (month_hint or "").strip()
    target_iso_match = _ISO_DATE_RE.search(target_date)
    if target_iso_match:
        target_month_idx = int(target_iso_match.group(2)) - 1
        target_day_int: int | None = int(target_iso_match.group(3))
        if not effective_month_hint and 0 <= target_month_idx < 12:
            effective_month_hint = _MONTHS[target_month_idx]
    else:
        day_match = _WORD_NUM_RE.search(target_date)
        target_day_int = int(day_match.group(1)) if day_match else None
    if target_day_int is None:
        return normalize_text(target_date) == normalize_text(cleaned)

    if not effective_month_hint:
        norm_target = normalize_text(target_date)
        for m in _MONTHS:
            if any(tok.startswith(m) for tok in norm_target.split()):
                effective_month_hint = m
                break
    hint_norm = normalize_text(effective_month_hint)[:3] if effective_month_hint else ""

    iso_match = _ISO_DATE_RE.search(cleaned)
    if iso_match:
        iso_month_idx = int(iso_match.group(2)) - 1
        iso_day = int(iso_match.group(3))
        if iso_day != target_day_int:
            return False
        if hint_norm and 0 <= iso_month_idx < 12:
            return _MONTHS[iso_month_idx] == hint_norm
        return True

    scrubbed = re.sub(r"\d{1,2}[:.]\d{2}", " ", cleaned)
    day_numbers = [int(m.group(1)) for m in _WORD_NUM_RE.finditer(scrubbed)]
    if target_day_int not in day_numbers:
        return False

    if hint_norm:
        norm = normalize_text(cleaned)
        tokens = norm.split()
        found_months = [m for m in _MONTHS if m in tokens or any(tok.startswith(m) for tok in tokens)]
        if found_months and hint_norm not in found_months:
            return False

    return True


def parse_time_to_minutes(time_text: str) -> int | None:
    """Parse ``1:05 PM``, ``01:05PM``, or ``13:05`` into minutes since midnight."""
    s = time_text.strip()
    if not s:
        return None

    m12 = _TIME_12H_RE.search(s)
    if m12:
        hour = int(m12.group(1))
        minute = int(m12.group(2))
        meridiem = m12.group(3).lower()
        if not (1 <= hour <= 12 and 0 <= minute <= 59):
            return None
        if meridiem == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
        return hour * 60 + minute

    m24 = _TIME_24H_RE.search(s)
    if m24:
        hour = int(m24.group(1))
        minute = int(m24.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        return hour * 60 + minute

    return None


def is_showtime_available(candidate: ShowtimeCandidate) -> bool:
    """Check whether a showtime candidate is open/bookable (not sold out or closed)."""
    if not candidate.is_available:
        return False
    combined = normalize_text(f"{candidate.status_text} {candidate.time_text}")
    for marker in _SOLD_OUT_MARKERS:
        if marker in combined:
            return False
    return True


def match_and_rank_showtimes(
    candidates: list[ShowtimeCandidate],
    target: TargetConfig,
) -> list[MatchedShowtime]:
    """Filter candidates by theatre, format, availability, and time window, ordered best-first."""
    preferred_mins = parse_time_to_minutes(target.preferred_time)
    if preferred_mins is None:
        raise ValueError(f"Invalid target.preferred_time: {target.preferred_time!r}")

    min_allowed = preferred_mins - target.time_window_minutes_before
    max_allowed = preferred_mins + target.time_window_minutes_after

    matches: list[MatchedShowtime] = []
    for cand in candidates:
        if not match_theatre(cand.theatre_name, target):
            continue
        if not match_format(cand.format_text, target.format_strict):
            continue
        if not is_showtime_available(cand):
            continue

        cand_mins = parse_time_to_minutes(cand.time_text)
        if cand_mins is None:
            continue

        if not (min_allowed <= cand_mins <= max_allowed):
            continue

        delta = abs(cand_mins - preferred_mins)
        matches.append(
            MatchedShowtime(
                candidate=cand,
                minutes_from_midnight=cand_mins,
                delta_minutes=delta,
                exact_time_match=(delta == 0),
            )
        )

    matches.sort(
        key=lambda m: (
            0 if m.exact_time_match else 1,
            m.delta_minutes,
            m.minutes_from_midnight,
            m.candidate.dom_index,
        )
    )
    return matches
