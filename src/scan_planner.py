"""Fixed rate-limited scan planner for the multi-movie read-only seat tracker."""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
import time
from typing import Mapping, Sequence

from src.watchlist import WatchlistEntry


# Hard, non-configurable rate limits (must never become runtime parameters).
MAX_SEAT_READS_PER_HOUR = 36
MAX_TOTAL_PAGE_LOADS_PER_HOUR = 60

# Fixed overhead accounting constants.
MOVIE_PAGE_LOADS_PER_HOUR_EACH = 3.0  # refresh each movie page every ~20 minutes
CLICK_FALLBACK_RATE = 0.10  # 10% of seat reads reserved for button click fallbacks
FAILED_LOAD_RATE = 0.10  # 10% buffer over (movie + seat + fallback) for failed loads
TIGHT_UTILIZATION_RATIO = 0.85
OVERLOAD_DEMAND_RATIO = 2.0
MUST_HAVE_MAX_STRETCH_FACTOR = 1.5
GIVE_WAY_MAX_GAP_MINUTES = 30.0  # what other shows may stretch to while something is starred
MAX_FINITE_GAP_MINUTES = 360.0  # strict finite anti-starvation ceiling (6 hours)

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
TWO_HOURS_MS = 2 * HOUR_MS

STATUS_OK = "OK"
STATUS_TIGHT = "TIGHT"
STATUS_TOO_MUCH = "TOO MUCH"


@dataclass(frozen=True)
class ScanModeSpec:
    """Immutable capacity definition for a tracker scan mode."""

    name: str
    slug: str
    max_movie_pages: int
    max_shows: int


SCAN_MODES: dict[str, ScanModeSpec] = {
    "more_snapshots": ScanModeSpec(
        name="More snapshots",
        slug="more_snapshots",
        max_movie_pages=1,
        max_shows=8,
    ),
    "balanced": ScanModeSpec(
        name="Balanced",
        slug="balanced",
        max_movie_pages=2,
        max_shows=16,
    ),
    "more_movies": ScanModeSpec(
        name="More movies",
        slug="more_movies",
        max_movie_pages=4,
        max_shows=40,
    ),
}

_MODE_NORMALIZE_RE = re.compile(r"[\s-]+")


def resolve_scan_mode(mode: str | ScanModeSpec) -> ScanModeSpec:
    """Resolve a scan mode name or slug (case-insensitive) to its fixed spec."""
    if isinstance(mode, ScanModeSpec):
        spec = SCAN_MODES.get(mode.slug)
        if spec is None or spec != mode:
            raise ValueError(f"Unsupported scan mode specification: {mode!r}.")
        return spec
    if not isinstance(mode, str) or not mode.strip():
        raise ValueError(
            "Scan mode must be one of: 'More snapshots', 'Balanced', 'More movies'."
        )
    normalized = _MODE_NORMALIZE_RE.sub("_", mode.strip().lower()).strip("_")
    spec = SCAN_MODES.get(normalized)
    if spec is None:
        valid = ", ".join(repr(item.name) for item in SCAN_MODES.values())
        raise ValueError(f"Invalid scan mode {mode!r}. Expected one of: {valid}.")
    return spec


@dataclass(frozen=True)
class PlannedShow:
    """Show metadata passed into the read-only scan planner."""

    show_key: str
    run_id: str
    title: str
    theatre_name: str
    start_ms: int
    first_seen_ms: int | None = None
    is_must_have: bool = False
    seen_on_first_scan: bool = False
    seen_after_interruption: bool = False
    date_label: str = ""
    show_time_label: str = ""
    format_label: str = ""


@dataclass(frozen=True)
class ShowScanPlan:
    """Planned scan cadence for a single show."""

    show_key: str
    run_id: str
    title: str
    theatre_name: str
    tier: str
    is_must_have: bool
    treated_as_new: bool
    is_starred: bool
    target_min_gap_min: float | None
    target_max_gap_min: float | None
    expected_gap_min: float | None
    reads_per_hour: float
    stretched: bool


@dataclass(frozen=True)
class LoadsBreakdown:
    """Transparent hourly page-load budget accounting."""

    movie_pages_per_hour: float
    seat_reads_per_hour: float
    click_fallbacks_per_hour: float
    failed_loads_per_hour: float
    total_loads_per_hour: float
    requested_seat_reads_per_hour: float
    requested_total_loads_per_hour: float
    max_seat_reads_per_hour: int = MAX_SEAT_READS_PER_HOUR
    max_total_page_loads_per_hour: int = MAX_TOTAL_PAGE_LOADS_PER_HOUR


@dataclass(frozen=True)
class DropSuggestion:
    """Concrete suggestion of what to drop when status is TIGHT or TOO MUCH."""

    kind: str  # "movie" or "show"
    identifier: str
    label: str
    reason: str
    estimated_loads_saved_per_hour: float


@dataclass(frozen=True)
class ScanPlan:
    """Output of :func:`plan_scans`."""

    mode: ScanModeSpec
    status: str
    can_start: bool
    movie_count: int
    active_show_count: int
    loads: LoadsBreakdown
    show_plans: tuple[ShowScanPlan, ...]
    suggestions: tuple[DropSuggestion, ...]
    reasons: tuple[str, ...]


def _run_flag_is_set(
    flag: Mapping[str, bool] | set[str] | frozenset[str] | bool | None,
    run_id: str,
) -> bool:
    if flag is None or flag is False:
        return False
    if flag is True:
        return True
    if isinstance(flag, Mapping):
        return bool(flag.get(run_id, False))
    return run_id in flag


def _classify_show_tier(
    show: PlannedShow,
    *,
    now_ms: int,
    suppress_new: bool,
    is_must_have: bool,
    is_starred: bool,
) -> tuple[str, float, float, float, bool]:
    """Return ``(tier, target_min_min, target_max_min, nominal_min, treated_as_new)``."""
    time_to_start_ms = show.start_ms - now_ms
    in_last_24h = 0 < time_to_start_ms <= DAY_MS

    is_new_0_2h = False
    is_new_2_24h = False
    if not suppress_new and show.first_seen_ms is not None and now_ms >= show.first_seen_ms:
        age_ms = now_ms - show.first_seen_ms
        if age_ms < TWO_HOURS_MS:
            is_new_0_2h = True
        elif age_ms < DAY_MS:
            is_new_2_24h = True

    if is_must_have and in_last_24h:
        return ("must_have_last_24h", 2.0, 4.0, 3.0, is_new_0_2h or is_new_2_24h)
    # Stars aim for frequent snapshots with relaxed upper limits. When the hour is full they
    # stretch equally instead of making the tracker refuse to start.
    if is_starred and in_last_24h:
        return ("starred_last_24h", 2.0, 10.0, 3.0, is_new_0_2h or is_new_2_24h)
    if is_starred:
        return ("starred", 5.0, 8.0 if is_new_0_2h else 30.0, 6.0, is_new_0_2h or is_new_2_24h)
    if is_new_0_2h:
        return ("new_0_2h", 5.0, 8.0, 6.5, True)
    if in_last_24h:
        return ("last_24h", 6.0, 10.0, 8.0, is_new_2_24h)
    if is_new_2_24h:
        return ("new_2_24h", 20.0, 30.0, 25.0, True)
    return ("baseline", 60.0, 120.0, 90.0, False)


def _compute_loads(
    movie_loads: float,
    seat_reads: float,
    *,
    extra_click_fallbacks: float = 0.0,
    extra_failed_loads: float = 0.0,
) -> tuple[float, float, float]:
    """Return ``(click_fallbacks, failed_loads, total_loads)`` per hour."""
    click_fallbacks = seat_reads * CLICK_FALLBACK_RATE + extra_click_fallbacks
    failed_loads = (movie_loads + seat_reads + click_fallbacks) * FAILED_LOAD_RATE + extra_failed_loads
    total = movie_loads + seat_reads + click_fallbacks + failed_loads
    return click_fallbacks, failed_loads, total


def _seat_multiplier() -> float:
    return (1.0 + CLICK_FALLBACK_RATE) * (1.0 + FAILED_LOAD_RATE)


def _build_suggestions(
    *,
    mode: ScanModeSpec,
    entries: Sequence[WatchlistEntry],
    active_items: Sequence[tuple[PlannedShow, str, bool, float, float]],
    movie_count: int,
    seat_budget: float,
    total_min_acceptable_reads: float,
) -> tuple[DropSuggestion, ...]:
    suggestions: list[DropSuggestion] = []
    suggested_movies: set[str] = set()
    suggested_shows: set[str] = set()

    shows_by_run: dict[str, list[tuple[PlannedShow, str, bool, float, float]]] = {}
    for item in active_items:
        shows_by_run.setdefault(item[0].run_id, []).append(item)

    if movie_count > mode.max_movie_pages:
        excess_movies = movie_count - mode.max_movie_pages
        ranked_entries = sorted(
            entries,
            key=lambda e: (
                1 if (e.must_have_show or any(it[2] for it in shows_by_run.get(e.run_id, []))) else 0,
                1 if any(it[1] == "must_have_last_24h" for it in shows_by_run.get(e.run_id, [])) else 0,
                len(shows_by_run.get(e.run_id, [])),
                e.key,
            ),
        )
        for entry in ranked_entries[:excess_movies]:
            run_shows = shows_by_run.get(entry.run_id, [])
            saved_seat_reads = sum(60.0 / it[4] for it in run_shows)
            saved_total = MOVIE_PAGE_LOADS_PER_HOUR_EACH * (1.0 + FAILED_LOAD_RATE) + saved_seat_reads * _seat_multiplier()
            suggested_movies.add(entry.key)
            suggestions.append(
                DropSuggestion(
                    kind="movie",
                    identifier=entry.key,
                    label=entry.title,
                    reason=(
                        f"Exceeds {mode.name} limit of {mode.max_movie_pages} movie page(s) "
                        f"({movie_count} configured)."
                    ),
                    estimated_loads_saved_per_hour=round(saved_total, 2),
                )
            )

    tier_drop_order = {
        "baseline": 0,
        "new_2_24h": 1,
        "last_24h": 2,
        "new_0_2h": 3,
        "starred": 4,
        "starred_last_24h": 5,
        "must_have_last_24h": 6,
    }
    ranked_shows = sorted(
        active_items,
        key=lambda it: (
            1 if it[2] else 0,  # protect must-have shows
            tier_drop_order.get(it[1], 0),
            -it[0].start_ms,  # drop farthest future shows first
            it[0].show_key,
        ),
    )

    excess_shows = max(0, len(active_items) - mode.max_shows)
    for show, tier, is_must_have, _t_min, t_max in ranked_shows:
        if len(suggested_shows) >= excess_shows:
            break
        saved_total = (60.0 / t_max) * _seat_multiplier()
        suggested_shows.add(show.show_key)
        when_label = " ".join(p for p in (show.date_label, show.show_time_label) if p)
        suggestions.append(
            DropSuggestion(
                kind="show",
                identifier=show.show_key,
                label=f"{show.title} @ {show.theatre_name}" + (f" ({when_label})" if when_label else ""),
                reason=(
                    f"Exceeds {mode.name} limit of {mode.max_shows} show(s) "
                    f"({len(active_items)} active)."
                ),
                estimated_loads_saved_per_hour=round(saved_total, 2),
            )
        )

    # Recommend additional shows to drop if load remains tight or above budget.
    target_reads = seat_budget * TIGHT_UTILIZATION_RATIO
    remaining_reads = total_min_acceptable_reads - sum(
        60.0 / it[4] for it in active_items if it[0].show_key in suggested_shows
    )
    if remaining_reads > target_reads:
        for show, tier, is_must_have, _t_min, t_max in ranked_shows:
            if remaining_reads <= target_reads:
                break
            if show.show_key in suggested_shows:
                continue
            rate = 60.0 / t_max
            saved_total = rate * _seat_multiplier()
            remaining_reads -= rate
            suggested_shows.add(show.show_key)
            when_label = " ".join(p for p in (show.date_label, show.show_time_label) if p)
            suggestions.append(
                DropSuggestion(
                    kind="show",
                    identifier=show.show_key,
                    label=f"{show.title} @ {show.theatre_name}" + (f" ({when_label})" if when_label else ""),
                    reason=(
                        f"Reduces {tier} seat-read demand ({rate:.1f}/hr) "
                        f"to restore comfortable headroom."
                    ),
                    estimated_loads_saved_per_hour=round(saved_total, 2),
                )
            )

    return tuple(suggestions)


def plan_scans(
    entries: Sequence[WatchlistEntry],
    shows: Sequence[PlannedShow],
    mode: str | ScanModeSpec,
    *,
    now_ms: int | None = None,
    first_scan_for_run: Mapping[str, bool] | set[str] | frozenset[str] | bool = False,
    interrupted_runs: Mapping[str, bool] | set[str] | frozenset[str] | bool = False,
    observed_extra_click_fallbacks_per_hour: float = 0.0,
    observed_extra_failed_loads_per_hour: float = 0.0,
) -> ScanPlan:
    """Plan rate-limited scan gaps for the given watchlist entries, shows, and mode.

    Rate limits are enforced strictly from module constants
    (``MAX_SEAT_READS_PER_HOUR = 36`` and ``MAX_TOTAL_PAGE_LOADS_PER_HOUR = 60``)
    and cannot be overridden through this API.
    """
    spec = resolve_scan_mode(mode)
    current_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    extra_fallbacks = max(0.0, float(observed_extra_click_fallbacks_per_hour))
    extra_failed = max(0.0, float(observed_extra_failed_loads_per_hour))
    if not math.isfinite(extra_fallbacks) or not math.isfinite(extra_failed):
        raise ValueError("Observed overhead rates must be finite numbers.")

    stars = {(entry.run_id, key) for entry in entries for key in entry.stars}
    # Shows starred together are equals; a lone must-have from an older file keeps its strict rule.
    equal_stars = {(entry.run_id, key) for entry in entries if entry.starred for key in entry.stars}
    must_have_by_run: dict[str, str] = {}
    for entry in entries:
        if entry.must_have_show:
            must_have_by_run[entry.run_id] = entry.must_have_show

    unique_movie_keys = {entry.key for entry in entries}
    movie_count = len(unique_movie_keys)
    movie_page_loads = movie_count * MOVIE_PAGE_LOADS_PER_HOUR_EACH

    # Classify shows into active vs already-started.
    any_starred = any(
        (show.run_id, show.show_key) in equal_stars and show.start_ms > current_ms for show in shows
    )
    active_items: list[tuple[PlannedShow, str, bool, float, float, float, bool]] = []
    started_items: list[PlannedShow] = []
    for show in shows:
        is_must_have = (show.run_id, show.show_key) not in equal_stars and bool(
            show.is_must_have
            or must_have_by_run.get(show.run_id) == show.show_key
        )
        if show.start_ms <= current_ms:
            started_items.append(show)
            continue
        suppress_new = (
            show.seen_on_first_scan
            or show.seen_after_interruption
            or _run_flag_is_set(first_scan_for_run, show.run_id)
            or _run_flag_is_set(interrupted_runs, show.run_id)
        )
        tier, t_min, t_max, t_nom, treated_as_new = _classify_show_tier(
            show,
            now_ms=current_ms,
            suppress_new=suppress_new,
            is_must_have=is_must_have,
            is_starred=(show.run_id, show.show_key) in stars,
        )
        if any_starred and not is_must_have and (show.run_id, show.show_key) not in stars:
            t_max = max(t_max, GIVE_WAY_MAX_GAP_MINUTES)
        active_items.append((show, tier, is_must_have, t_min, t_max, t_nom, treated_as_new))
    starred_indices = [
        i for i, item in enumerate(active_items)
        if not item[2] and (item[0].run_id, item[0].show_key) in stars
    ]

    # Fixed overhead leaves remaining hourly seat-read budget within BOTH hard limits.
    base_movie_total = movie_page_loads * (1.0 + FAILED_LOAD_RATE)
    extra_total_overhead = extra_fallbacks * (1.0 + FAILED_LOAD_RATE) + extra_failed
    remaining_for_seats = (MAX_TOTAL_PAGE_LOADS_PER_HOUR - base_movie_total - extra_total_overhead) / _seat_multiplier()
    seat_budget = max(0.0, min(float(MAX_SEAT_READS_PER_HOUR), remaining_for_seats))

    nominal_rates = [60.0 / item[5] for item in active_items]
    min_acceptable_rates = [60.0 / item[4] for item in active_items]
    total_nominal_reads = sum(nominal_rates)
    total_min_acceptable_reads = sum(min_acceptable_rates)

    # Allocate rates fairly with must-have priority and strict finite max gap (anti-starvation).
    allocated_rates = [0.0] * len(active_items)
    if active_items and seat_budget > 0.0:
        if total_nominal_reads <= seat_budget:
            allocated_rates = list(nominal_rates)
        elif total_min_acceptable_reads <= seat_budget:
            # All shows stay inside their target [min, max] band.
            allocated_rates = list(min_acceptable_rates)
            extra = seat_budget - total_min_acceptable_reads
            headrooms = [max(0.0, nom - mn) for nom, mn in zip(nominal_rates, min_acceptable_rates)]
            must_have_indices = [i for i, item in enumerate(active_items) if item[2]]
            other_indices = [
                i for i, item in enumerate(active_items) if not item[2] and i not in starred_indices
            ]

            for group in (must_have_indices, starred_indices, other_indices):
                group_headroom = sum(headrooms[i] for i in group)
                if extra <= 0.0 or group_headroom <= 0.0:
                    continue
                if group_headroom <= extra:
                    for i in group:
                        allocated_rates[i] += headrooms[i]
                    extra -= group_headroom
                else:
                    scale = extra / group_headroom
                    for i in group:
                        allocated_rates[i] += headrooms[i] * scale
                    extra = 0.0
        else:
            # Demand exceeds relaxed target ceilings: reserve finite anti-starvation floor first.
            floor_rate = 60.0 / MAX_FINITE_GAP_MINUTES
            total_floor = floor_rate * len(active_items)
            if total_floor >= seat_budget:
                # Even anti-starvation floor exceeds budget (huge show count): equal strictly finite share.
                equal_rate = seat_budget / len(active_items)
                allocated_rates = [equal_rate] * len(active_items)
            else:
                allocated_rates = [floor_rate] * len(active_items)
                rem = seat_budget - total_floor

                # 1) Prioritize must-have shows (last-24h first, then soonest start).
                mh_indices = sorted(
                    [i for i, item in enumerate(active_items) if item[2]],
                    key=lambda i: (0 if active_items[i][1] == "must_have_last_24h" else 1, active_items[i][0].start_ms),
                )
                mh_needs = {i: max(0.0, min_acceptable_rates[i] - floor_rate) for i in mh_indices}
                mh_total_need = sum(mh_needs.values())
                if rem > 0.0 and mh_total_need > 0.0:
                    if mh_total_need <= rem:
                        for i in mh_indices:
                            allocated_rates[i] += mh_needs[i]
                        rem -= mh_total_need
                    else:
                        scale = rem / mh_total_need
                        for i in mh_indices:
                            allocated_rates[i] += mh_needs[i] * scale
                        rem = 0.0

                # 2) Then the other starred shows.
                star_needs = {i: max(0.0, min_acceptable_rates[i] - floor_rate) for i in starred_indices}
                star_total_need = sum(star_needs.values())
                if rem > 0.0 and star_total_need > 0.0:
                    scale = min(1.0, rem / star_total_need)
                    for i in starred_indices:
                        allocated_rates[i] += star_needs[i] * scale
                    rem -= star_total_need * scale

                # 3) Distribute remaining capacity fairly across non-must-have shows by target urgency.
                other_indices = [
                    i for i, item in enumerate(active_items) if not item[2] and i not in starred_indices
                ]
                other_needs = {i: max(0.0, min_acceptable_rates[i] - floor_rate) for i in other_indices}
                other_total_need = sum(other_needs.values())
                if rem > 0.0 and other_total_need > 0.0:
                    scale = min(1.0, rem / other_total_need)
                    for i in other_indices:
                        allocated_rates[i] += other_needs[i] * scale
                    rem -= sum(other_needs[i] * scale for i in other_indices)

    show_plans: list[ShowScanPlan] = []
    must_have_last_24h_overstretched = False
    for idx, item in enumerate(active_items):
        show, tier, is_must_have, t_min, t_max, _t_nom, treated_as_new = item
        rate = allocated_rates[idx]
        expected_gap: float | None = (60.0 / rate) if rate > 0.0 else None
        stretched = expected_gap is None or expected_gap > t_max + 1e-6
        if tier == "must_have_last_24h" and (
            expected_gap is None or expected_gap > t_max * MUST_HAVE_MAX_STRETCH_FACTOR + 1e-6
        ):
            must_have_last_24h_overstretched = True
        show_plans.append(
            ShowScanPlan(
                show_key=show.show_key,
                run_id=show.run_id,
                title=show.title,
                theatre_name=show.theatre_name,
                tier=tier,
                is_must_have=is_must_have,
                treated_as_new=treated_as_new,
                is_starred=(show.run_id, show.show_key) in stars,
                target_min_gap_min=t_min,
                target_max_gap_min=t_max,
                expected_gap_min=round(expected_gap, 2) if expected_gap is not None else None,
                reads_per_hour=round(rate, 3),
                stretched=stretched,
            )
        )

    for show in started_items:
        is_must_have = bool(
            show.is_must_have or must_have_by_run.get(show.run_id) == show.show_key
        )
        show_plans.append(
            ShowScanPlan(
                show_key=show.show_key,
                run_id=show.run_id,
                title=show.title,
                theatre_name=show.theatre_name,
                tier="started",
                is_must_have=is_must_have,
                treated_as_new=False,
                is_starred=(show.run_id, show.show_key) in stars,
                target_min_gap_min=None,
                target_max_gap_min=None,
                expected_gap_min=None,
                reads_per_hour=0.0,
                stretched=False,
            )
        )

    scheduled_seat_reads = sum(allocated_rates)
    click_fallbacks, failed_loads, total_loads = _compute_loads(
        movie_page_loads,
        scheduled_seat_reads,
        extra_click_fallbacks=extra_fallbacks,
        extra_failed_loads=extra_failed,
    )
    _, _, requested_total_loads = _compute_loads(
        movie_page_loads,
        total_nominal_reads,
        extra_click_fallbacks=extra_fallbacks,
        extra_failed_loads=extra_failed,
    )

    reasons: list[str] = []
    too_much = False
    tight = False

    if movie_count > spec.max_movie_pages:
        too_much = True
        reasons.append(
            f"{movie_count} movie page(s) exceeds {spec.name} limit of {spec.max_movie_pages}."
        )
    if len(active_items) > spec.max_shows:
        too_much = True
        reasons.append(
            f"{len(active_items)} active show(s) exceeds {spec.name} limit of {spec.max_shows}."
        )
    if active_items and seat_budget <= 0.0:
        too_much = True
        reasons.append("No remaining hourly page-load budget for seat reads after overhead.")
    if seat_budget > 0.0 and total_min_acceptable_reads > seat_budget * OVERLOAD_DEMAND_RATIO + 1e-6:
        too_much = True
        reasons.append(
            f"Minimum target demand ({total_min_acceptable_reads:.1f} seat reads/hr) "
            f"exceeds {OVERLOAD_DEMAND_RATIO:.1f}x available budget ({seat_budget:.1f}/hr)."
        )
    if must_have_last_24h_overstretched:
        too_much = True
        reasons.append(
            "Must-have show(s) in their last 24h cannot stay within 1.5x of their 2-4 min target gap."
        )

    if not too_much:
        if total_nominal_reads > seat_budget + 1e-6:
            tight = True
            reasons.append(
                f"Target seat demand ({total_nominal_reads:.1f}/hr) exceeds budget ({seat_budget:.1f}/hr); gaps stretched fairly."
            )
        if scheduled_seat_reads > MAX_SEAT_READS_PER_HOUR * TIGHT_UTILIZATION_RATIO + 1e-6:
            tight = True
            reasons.append(
                f"Seat reads ({scheduled_seat_reads:.1f}/hr) exceed {int(TIGHT_UTILIZATION_RATIO * 100)}% of {MAX_SEAT_READS_PER_HOUR}/hr limit."
            )
        if total_loads > MAX_TOTAL_PAGE_LOADS_PER_HOUR * TIGHT_UTILIZATION_RATIO + 1e-6:
            tight = True
            reasons.append(
                f"Total page loads ({total_loads:.1f}/hr) exceed {int(TIGHT_UTILIZATION_RATIO * 100)}% of {MAX_TOTAL_PAGE_LOADS_PER_HOUR}/hr limit."
            )

    if too_much:
        status = STATUS_TOO_MUCH
        can_start = False
    elif tight:
        status = STATUS_TIGHT
        can_start = True
    else:
        status = STATUS_OK
        can_start = True

    suggestions: tuple[DropSuggestion, ...] = ()
    if status in (STATUS_TIGHT, STATUS_TOO_MUCH):
        suggestions = _build_suggestions(
            mode=spec,
            entries=entries,
            active_items=[
                (it[0], it[1], it[2] or i in starred_indices, it[3], it[4]) for i, it in enumerate(active_items)
            ],
            movie_count=movie_count,
            seat_budget=seat_budget,
            total_min_acceptable_reads=total_min_acceptable_reads,
        )

    loads = LoadsBreakdown(
        movie_pages_per_hour=round(movie_page_loads, 2),
        seat_reads_per_hour=round(scheduled_seat_reads, 2),
        click_fallbacks_per_hour=round(click_fallbacks, 2),
        failed_loads_per_hour=round(failed_loads, 2),
        total_loads_per_hour=round(total_loads, 2),
        requested_seat_reads_per_hour=round(total_nominal_reads, 2),
        requested_total_loads_per_hour=round(requested_total_loads, 2),
    )

    return ScanPlan(
        mode=spec,
        status=status,
        can_start=can_start,
        movie_count=movie_count,
        active_show_count=len(active_items),
        loads=loads,
        show_plans=tuple(show_plans),
        suggestions=suggestions,
        reasons=tuple(reasons),
    )
