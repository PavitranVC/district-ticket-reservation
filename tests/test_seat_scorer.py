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


class TestPreferredRowsPriority:
    def test_preferred_rows_picks_h_center_over_g_center_when_both_open(self) -> None:
        cfg = SeatSelectionConfig(preferred_rows=["H", "F", "I", "G", "E"])
        # 15 rows (A..O): G(6/14=0.429), H(0.50), I(0.571), J(0.643); screen at bottom
        seats, screen = _make_grid(rows=15, cols=20, screen_at_bottom=True)
        res = select_best_seat(seats, cfg, screen)
        assert res.winner is not None
        assert res.winner.priority_tier == 0
        assert res.winner.zone_name == "preferred_row_center"
        assert res.winner.seat.row_label == "H"
        assert res.winner.seat.label in {"H10", "H11"}

        # Off-center H inside [0.25, 0.75] (col index 5 -> H6, col_ratio=5/19=0.2632) still beats dead-center F
        booked = {(7, c) for c in range(20) if c != 5}
        seats_off, screen_off = _make_grid(rows=15, cols=20, booked_coords=booked, screen_at_bottom=True)
        res_off = select_best_seat(seats_off, cfg, screen_off)
        assert res_off.winner is not None
        assert res_off.winner.priority_tier == 0
        assert res_off.winner.seat.label == "H6"

    def test_preferred_rows_fallback_order_and_normal_geometry(self) -> None:
        cfg = SeatSelectionConfig(preferred_rows=["h", "f", "i", "g", "e"])
        row_idx = {chr(ord("A") + r): r for r in range(15)}
        booked: set[tuple[int, int]] = set()

        for expected_row in ("F", "I", "G", "E"):
            # Book the previous top preferred row cleanly
            prev = {"F": "H", "I": "F", "G": "I", "E": "G"}[expected_row]
            for c in range(20):
                booked.add((row_idx[prev], c))
            seats, screen = _make_grid(rows=15, cols=20, booked_coords=booked, screen_at_bottom=True)
            res = select_best_seat(seats, cfg, screen)
            assert res.winner is not None
            assert res.winner.priority_tier == 0
            assert res.winner.zone_name == "preferred_row_center"
            assert res.winner.seat.row_label == expected_row
            assert res.winner.seat.label in {f"{expected_row}10", f"{expected_row}11"}

        # Book E too -> all preferred rows sold out -> falls back cleanly to normal middle_center (row J, ratio 9/14=0.643)
        for c in range(20):
            booked.add((row_idx["E"], c))
        seats, screen = _make_grid(rows=15, cols=20, booked_coords=booked, screen_at_bottom=True)
        res = select_best_seat(seats, cfg, screen)
        assert res.winner is not None
        assert res.winner.priority_tier == 1
        assert res.winner.zone_name == "middle_center"
        assert res.winner.seat.row_label == "J"

    def test_preferred_rows_rejects_outer_walls_wings_and_excluded_tiers_in_row_h(self) -> None:
        cfg = SeatSelectionConfig(preferred_rows=["H", "F", "I", "G", "E"])

        # Only outer 15% wall seats in row H (cols 0..2, 17..19) open
        booked = {(r, c) for r in range(15) for c in range(20) if not (r == 7 and c in (0, 1, 2, 17, 18, 19))}
        seats, screen = _make_grid(rows=15, cols=20, booked_coords=booked, screen_at_bottom=True)
        res = select_best_seat(seats, cfg, screen)
        assert res.winner is None
        assert res.excluded_wall_count == 6

        # Inner-wing H seat (col 4 -> H5, col_ratio=4/19=0.2105 < 0.25) must NOT win Priority 0 over middle_center J10
        booked.remove((7, 4))
        booked.remove((9, 9))
        seats_wing, screen_wing = _make_grid(rows=15, cols=20, booked_coords=booked, screen_at_bottom=True)
        res_wing = select_best_seat(seats_wing, cfg, screen_wing)
        assert res_wing.winner is not None
        assert res_wing.winner.priority_tier == 1
        assert res_wing.winner.seat.label == "J10"

        # Box/VIP/Recliner in row H must still be excluded and fall back to F
        for bad_tier in ("RECLINER", "VIP", "BOX"):
            seats_tier, screen_tier = _make_grid(
                rows=15,
                cols=20,
                row_tiers={7: bad_tier},
                screen_at_bottom=True,
            )
            res_tier = select_best_seat(seats_tier, cfg, screen_tier)
            assert res_tier.winner is not None
            assert res_tier.winner.priority_tier == 0
            assert res_tier.winner.seat.row_label == "F"
            assert res_tier.excluded_tier_count == 20

    def test_excluded_pattern_is_cached_and_evaluated_once_per_seat(self, monkeypatch) -> None:
        from src import seat_scorer

        p1 = seat_scorer._build_excluded_pattern(["Box", "VIP", "Recliner"])
        p2 = seat_scorer._build_excluded_pattern([" box ", "vip", "RECLINER"])
        assert p1 is not None and p1 is p2

        call_count = 0
        orig_match = seat_scorer._matches_excluded_pattern

        def counting_match(seat, pat):
            nonlocal call_count
            call_count += 1
            return orig_match(seat, pat)

        monkeypatch.setattr(seat_scorer, "_matches_excluded_pattern", counting_match)
        cfg = SeatSelectionConfig(excluded_tiers=["Box", "VIP", "Recliner"])
        seats, screen = _make_grid(rows=5, cols=6, row_tiers={0: "VIP"})
        res = select_best_seat(seats, cfg, screen)
        assert res.winner is not None
        assert res.excluded_tier_count == 6
        assert call_count == len(seats)

        # All-excluded hall still computes bounds cleanly without crashing
        all_vip, screen2 = _make_grid(rows=2, cols=4, row_tiers={0: "VIP", 1: "VIP"})
        res_empty = select_best_seat(all_vip, cfg, screen2)
        assert res_empty.winner is None
        assert res_empty.excluded_tier_count == 8
