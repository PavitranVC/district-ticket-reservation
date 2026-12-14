"""Unit tests for the anti-parallelogram single-seat geometric scorer."""

from src.config import SeatSelectionConfig
from src.seat_scorer import RawSeat, ScreenBounds, is_excluded_seat, select_best_seat


def _make_grid(
    rows: int = 10,
    cols: int = 20,
    *,
    booked_coords: set[tuple[int, int]] | None = None,
    row_tiers: dict[int, str] | None = None,
    screen_at_bottom: bool = False,
) -> tuple[list[RawSeat], ScreenBounds]:
    """Generate a synthetic cinema grid with realistic x/y coordinates."""
    booked_coords = booked_coords or set()
    row_tiers = row_tiers or {}
    seats: list[RawSeat] = []

    for r in range(rows):
        row_letter = chr(ord("A") + r)
        tier = row_tiers.get(r, "PRIME" if 3 <= r <= 7 else "CLASSIC")
        y = 120.0 + ((rows - 1 - r) * 40.0 if screen_at_bottom else r * 40.0)
        for c in range(cols):
            x = 100.0 + c * 36.0
            is_avail = (r, c) not in booked_coords
            seats.append(
                RawSeat(
                    dom_id=f"r{r}-c{c}",
                    label=f"{row_letter}{c + 1}",
                    x=x,
                    y=y,
                    width=28.0,
                    height=28.0,
                    is_available=is_avail,
                    row_label=row_letter,
                    tier_label=tier,
                )
            )

    screen_y = 600.0 if screen_at_bottom else 30.0
    screen = ScreenBounds(
        x=150.0,
        y=screen_y,
        width=600.0,
        height=24.0,
        position="bottom" if screen_at_bottom else "top",
    )
    return seats, screen


class TestSeatExclusion:
    def test_excludes_box_vip_recliner_case_insensitively(self) -> None:
        cfg = SeatSelectionConfig()
        assert is_excluded_seat(
            RawSeat("1", "R1", 0, 0, 20, 20, True, tier_label="Gold Recliner"),
            cfg.excluded_tiers,
        )
        assert is_excluded_seat(
            RawSeat("2", "V4", 0, 0, 20, 20, True, tier_label="VIP Lounge"),
            cfg.excluded_tiers,
        )
        assert is_excluded_seat(
            RawSeat("3", "B2", 0, 0, 20, 20, True, tier_label="Balcony Box"),
            cfg.excluded_tiers,
        )
        assert not is_excluded_seat(
            RawSeat("4", "G10", 0, 0, 20, 20, True, tier_label="IMAX Executive"),
            cfg.excluded_tiers,
        )


class TestSeatPriorities:
    def test_priority_1_selects_middle_row_dead_center(self) -> None:
        cfg = SeatSelectionConfig()
        seats, screen = _make_grid(rows=10, cols=20)
        res = select_best_seat(seats, cfg, screen)
        assert res.winner is not None
        assert res.winner.priority_tier == 1
        assert res.winner.zone_name == "middle_center"
        assert 0.40 <= res.winner.row_ratio <= 0.70
        # Col 10 or 11 (0-indexed 9 or 10) in row F (index 5, ratio 5/9=0.5556)
        assert res.winner.seat.row_label == "F"
        assert res.winner.seat.label in {"F10", "F11"}

    def test_priority_2_prefers_adjacent_center_and_avoids_wings(self) -> None:
        cfg = SeatSelectionConfig()
        # Book ALL seats in rows E, F, G (indices 4, 5, 6 -> middle rows 0.44..0.67)
        booked = {(r, c) for r in (4, 5, 6) for c in range(20)}
        # Also leave only wing seats and front seats elsewhere EXCEPT one adjacent row H center seat
        # Book rows C (2), D (3), H (7) except wing cols (0..2, 17..19) and ONE adjacent center (7, 10)
        for r in (2, 3, 7, 8):
            for c in range(20):
                if not (r == 7 and c == 10) and not (c in (1, 18)):
                    booked.add((r, c))

        seats, screen = _make_grid(rows=10, cols=20, booked_coords=booked)
        res = select_best_seat(seats, cfg, screen)
        assert res.winner is not None
        assert res.winner.priority_tier == 2
        assert res.winner.zone_name == "adjacent_center"
        assert res.winner.seat.label == "H11"

    def test_priority_3_front_row_fallback_excludes_outer_15_percent_walls(self) -> None:
        cfg = SeatSelectionConfig()
        # Book everything in rows 2..9 except outer wall columns (0, 1, 2, 17, 18, 19)
        booked: set[tuple[int, int]] = set()
        for r in range(2, 10):
            for c in range(3, 17):
                booked.add((r, c))
        # In front rows 0..1, leave only outer walls AND one center-ish front seat (row 0, col 9)
        for r in (0, 1):
            for c in range(3, 17):
                if not (r == 0 and c == 9):
                    booked.add((r, c))

        seats, screen = _make_grid(rows=10, cols=20, booked_coords=booked)
        res = select_best_seat(seats, cfg, screen)
        assert res.winner is not None
        assert res.winner.priority_tier == 3
        assert res.winner.seat.label == "A10"
        assert 0.15 <= res.winner.col_ratio <= 0.85

    def test_rejects_when_only_outer_wall_seats_remain(self) -> None:
        cfg = SeatSelectionConfig()
        # Book all inner columns 3..16 across every row, leaving only outer walls (0..2, 17..19)
        booked = {(r, c) for r in range(10) for c in range(3, 17)}
        seats, screen = _make_grid(rows=10, cols=20, booked_coords=booked)
        res = select_best_seat(seats, cfg, screen)
        assert res.winner is None
        assert res.excluded_wall_count == 60

    def test_excludes_recliner_vip_box_even_if_in_middle(self) -> None:
        cfg = SeatSelectionConfig()
        row_tiers = {
            4: "VIP",
            5: "RECLINER",
            6: "BOX",
        }
        seats, screen = _make_grid(rows=10, cols=20, row_tiers=row_tiers)
        res = select_best_seat(seats, cfg, screen)
        assert res.winner is not None
        assert res.winner.seat.row_label not in {"E", "F", "G"}
        assert res.excluded_tier_count == 60

    def test_screen_at_bottom_flips_row_orientation_correctly(self) -> None:
        cfg = SeatSelectionConfig()
        # Book all except row A (front near screen, index 0 -> ratio 0.0) and row F (middle index 5 -> ratio 0.56)
        booked = {(r, c) for r in range(10) for c in range(20) if not (r in (0, 5) and c == 10)}
        seats, screen = _make_grid(rows=10, cols=20, booked_coords=booked, screen_at_bottom=True)
        res = select_best_seat(seats, cfg, screen)
        assert res.screen_position == "bottom"
        assert res.winner is not None
        assert res.winner.seat.label == "F11"
        assert 0.40 <= res.winner.row_ratio <= 0.70

    def test_booked_left_wing_does_not_shift_hall_center(self) -> None:
        cfg = SeatSelectionConfig()
        # Book cols 0..9 across the entire hall; only cols 10..19 are available.
        # True hall center is between col 9 and 10 (0-indexed), so col 10 (label 11) must win, NOT col 14!
        booked = {(r, c) for r in range(10) for c in range(10)}
        seats, screen = _make_grid(rows=10, cols=20, booked_coords=booked)
        res = select_best_seat(seats, cfg, screen)
        assert res.winner is not None
        assert res.winner.seat.label == "F11"
