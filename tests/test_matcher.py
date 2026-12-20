"""Unit tests for strict movie, theatre, format, date, and showtime matching."""

import pytest

from src.config import TargetConfig
from src.matcher import (
    ShowtimeCandidate,
    is_showtime_available,
    match_and_rank_showtimes,
    match_date_label,
    match_format,
    match_movie_title,
    match_theatre,
    parse_time_to_minutes,
)


def _prod_target() -> TargetConfig:
    return TargetConfig(
        movie_names=["Dune: Part Three", "Dune 3", "Dune Messiah", "Dune"],
        city="Chennai",
        format_strict="IMAX 2D",
        target_date="27",
        target_month_hint="Dec",
        preferred_time="1:05 PM",
        time_window_minutes_before=15,
        time_window_minutes_after=15,
    )


class TestMovieMatching:
    def test_matches_dune_variants(self) -> None:
        target = _prod_target()
        for title in (
            "Dune: Part Three",
            "Dune 3",
            "Dune Messiah",
            "Dune",
            "Dune: Part Three (IMAX 2D)",
            "dune part three",
        ):
            assert match_movie_title(title, target), f"Expected match for {title!r}"

    def test_rejects_unrelated_or_partial_word_movies(self) -> None:
        target = _prod_target()
        for title in ("Avengers: Doomsday", "Dunebuggy Racing", "Dunes of Mars", "Ramayana"):
            assert not match_movie_title(title, target), f"Unexpected match for {title!r}"

    def test_respects_excluded_keywords(self) -> None:
        target = _prod_target()
        target.movie_exclude_keywords = ["Re-Release"]
        assert not match_movie_title("Dune (Re-Release)", target)
        assert match_movie_title("Dune: Part Three", target)


class TestTheatreMatching:
    def test_accepts_palazzo_variants(self) -> None:
        target = _prod_target()
        for name in (
            "PVR: Palazzo, The Nexus Vijaya Mall, Vadapalani, Chennai",
            "PVR Palazzo - Nexus Vijaya Mall",
            "PVR Palazzo Chennai",
            "Palazzo Cinemas, The Nexus Vijaya Mall",
        ):
            assert match_theatre(name, target), f"Expected theatre match for {name!r}"

    def test_rejects_all_other_chennai_theatres(self) -> None:
        target = _prod_target()
        for name in (
            "PVR: VR Mall, Anna Nagar, Chennai",
            "PVR: Grand Galada, Pallavaram",
            "PVR: Aerohub, Chennai",
            "PVR: Heritage RSL, ECR",
            "INOX: Phoenix MarketCity, Velachery",
            "Cinepolis: BSR Mall, OMR",
            "AGS Cinemas: T. Nagar",
            "Sathyam Cinemas: Royapettah",
            "PVR: Ampa Skywalk",
        ):
            assert not match_theatre(name, target), f"Should strictly reject {name!r}"


class TestFormatMatching:
    def test_strict_imax_2d(self) -> None:
        assert match_format("IMAX 2D", "IMAX 2D")
        assert match_format("English • IMAX-2D", "IMAX 2D")
        assert match_format("IMAX 2D LASER", "IMAX 2D")

        for bad in ("IMAX 3D", "2D", "3D", "4DX", "Dolby Atmos 2D", "MS Infinity 3D", ""):
            assert not match_format(bad, "IMAX 2D"), f"Should reject format {bad!r}"

    def test_strict_standard_2d_rejects_imax_and_3d(self) -> None:
        assert match_format("2D", "2D")
        assert match_format("English 2D", "2D")
        assert match_format("2D Dolby Atmos", "2D")
        assert match_format("DOLBY ATMOS", "2D")
        assert match_format("", "2D")
        assert match_format("2D Price 250", "2D")
        assert not match_format("IMAX 2D", "2D")
        assert not match_format("3D", "2D")
        assert not match_format("4DX", "2D")
        assert not match_format("P[XL] 2D", "2D")
        assert not match_format("ICE", "2D")

    def test_none_format_allows_any(self) -> None:
        assert match_format("3D", None)
        assert match_format("IMAX 2D", None)


class TestDateAndTimeParsing:
    def test_date_label_matching(self) -> None:
        assert match_date_label("27", "27", "Dec")
        assert match_date_label("Sun\n27\nDEC", "27", "Dec")
        assert match_date_label("27 Dec", "27", "Dec")
        assert match_date_label("2026-12-27", "27", "Dec")
        assert not match_date_label("2026-11-27", "27", "Dec")

        assert not match_date_label("26", "27", "Dec")
        assert not match_date_label("28", "27", "Dec")
        assert not match_date_label("1:27 PM", "27", "Dec")
        assert not match_date_label("27 Jan", "27", "Dec")

        # ISO target_date matching (C4)
        assert match_date_label("Sun 27 Dec", "2026-12-27")
        assert match_date_label("2026-12-27", "2026-12-27")
        assert not match_date_label("27 Nov", "2026-12-27")
        assert match_date_label("27", "2026-12-27")

    def test_parse_time_to_minutes(self) -> None:
        assert parse_time_to_minutes("1:05 PM") == 13 * 60 + 5
        assert parse_time_to_minutes("12:50 PM") == 12 * 60 + 50
        assert parse_time_to_minutes("1:20 PM") == 13 * 60 + 20
        assert parse_time_to_minutes("13:05") == 13 * 60 + 5
        assert parse_time_to_minutes("12:00 AM") == 0
        assert parse_time_to_minutes("12:00 PM") == 12 * 60
        assert parse_time_to_minutes("Sold Out") is None


class TestShowtimeWindowRanking:
    def test_prefers_exact_time_and_rejects_invalid_candidates(self) -> None:
        target = _prod_target()
        candidates = [
            ShowtimeCandidate(
                time_text="1:05 PM",
                format_text="IMAX 3D",
                theatre_name="PVR: Palazzo, The Nexus Vijaya Mall",
                is_available=True,
                dom_index=0,
            ),
            ShowtimeCandidate(
                time_text="1:05 PM",
                format_text="IMAX 2D",
                theatre_name="PVR: VR Mall, Anna Nagar",
                is_available=True,
                dom_index=1,
            ),
            ShowtimeCandidate(
                time_text="1:05 PM",
                format_text="IMAX 2D",
                theatre_name="PVR: Palazzo, The Nexus Vijaya Mall",
                status_text="Sold Out",
                is_available=True,
                dom_index=2,
            ),
            ShowtimeCandidate(
                time_text="1:15 PM",
                format_text="IMAX 2D",
                theatre_name="PVR: Palazzo, The Nexus Vijaya Mall",
                is_available=True,
                dom_index=3,
            ),
            ShowtimeCandidate(
                time_text="1:00 PM",
                format_text="IMAX 2D",
                theatre_name="PVR: Palazzo, The Nexus Vijaya Mall",
                is_available=True,
                dom_index=4,
            ),
            ShowtimeCandidate(
                time_text="1:05 PM",
                format_text="IMAX 2D",
                theatre_name="PVR: Palazzo, The Nexus Vijaya Mall",
                status_text="Filling Fast",
                is_available=True,
                dom_index=5,
            ),
        ]

        ranked = match_and_rank_showtimes(candidates, target)
        assert len(ranked) == 3
        assert ranked[0].candidate.time_text == "1:05 PM"
        assert ranked[0].exact_time_match is True
        assert ranked[1].candidate.time_text == "1:00 PM"
        assert ranked[2].candidate.time_text == "1:15 PM"

    def test_inclusive_window_boundaries(self) -> None:
        target = _prod_target()
        candidates = [
            ShowtimeCandidate("12:49 PM", "IMAX 2D", "PVR Palazzo Nexus Vijaya Mall", dom_index=0),
            ShowtimeCandidate("12:50 PM", "IMAX 2D", "PVR Palazzo Nexus Vijaya Mall", dom_index=1),
            ShowtimeCandidate("1:20 PM", "IMAX 2D", "PVR Palazzo Nexus Vijaya Mall", dom_index=2),
            ShowtimeCandidate("1:21 PM", "IMAX 2D", "PVR Palazzo Nexus Vijaya Mall", dom_index=3),
        ]
        ranked = match_and_rank_showtimes(candidates, target)
        assert [m.candidate.time_text for m in ranked] == ["12:50 PM", "1:20 PM"]

    def test_availability_flag_and_markers(self) -> None:
        assert is_showtime_available(ShowtimeCandidate("1:05 PM", status_text="Filling Fast", is_available=True))
        assert not is_showtime_available(ShowtimeCandidate("1:05 PM", status_text="Housefull", is_available=True))
        assert not is_showtime_available(ShowtimeCandidate("1:05 PM", is_available=False))

    def test_empty_theatre_name_is_strictly_rejected(self) -> None:
        target = _prod_target()
        candidates = [
            ShowtimeCandidate("1:05 PM", "IMAX 2D", theatre_name="", is_available=True, dom_index=0),
        ]
        assert match_and_rank_showtimes(candidates, target) == []

