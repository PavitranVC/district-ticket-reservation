"""Tests for Palazzo seat timeline storage, transition classification, analytics, HTML visualizer, alerts, and CLI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import subprocess
import webbrowser

import pytest

from src.config import NotificationConfig, load_config
from src.crypto_auth import generate_auth_key, verify_envelope
from src.seat_timeline import (
    ALERT_PRIME_ROWS,
    HOLD_RELEASE_WINDOW_MS,
    MAX_RELAY_PAYLOAD_BYTES,
    MAX_SEAT_FETCHES_PER_HOUR,
    PAST_GRACE_MS,
    PRIME_REOPEN_COOLDOWN_MS,
    PRIME_ROWS,
    RELAY_DEFAULT_INTERVAL_SECONDS,
    RELAY_MESSAGE_TYPE,
    RELAY_MIN_GAP_SECONDS,
    STATE_BLOCKED,
    STATE_BOOKED,
    STATE_OPEN,
    STATE_UNKNOWN,
    SeatTimelineStore,
    build_show_key,
    build_timeline_relay_payload,
    compute_show_recheck_interval_seconds,
    filter_and_prioritize_palazzo_shows,
    generate_timeline_html,
    is_district_https_url,
    is_palazzo_theatre,
    is_show_past,
    matches_alert_target,
    pack_occupancy,
    run_palazzo_seat_sweep,
    send_prime_reopen_alert_if_eligible,
    send_timeline_relay_if_eligible,
    should_send_timeline_relay,
    unpack_occupancy,
)
import track_pattern


def _make_seat(
    seat_id: str,
    row: str,
    col: int,
    *,
    state: int | None = None,
    is_available: bool | None = True,
    tier: str = "ELITE",
    x: float | None = None,
    y: float | None = None,
) -> dict:
    row_idx = ord(row[0].upper()) - ord("A")
    out: dict = {
        "label": seat_id,
        "row_label": row,
        "col": col,
        "tier_label": tier,
        "x": float(col * 28) if x is None else x,
        "y": float(row_idx * 30) if y is None else y,
        "width": 22.0,
        "height": 22.0,
    }
    if state is not None:
        out["state"] = state
    else:
        out["is_available"] = is_available
    return out


class TestOccupancyCodecAndLayoutDedup:
    @pytest.mark.parametrize("size", [0, 1, 2, 3, 4, 5, 7, 13, 442])
    def test_pack_unpack_roundtrip_all_states_and_odd_sizes(self, size: int) -> None:
        states = [(i * 3 + 1) % 4 for i in range(size)]
        blob = pack_occupancy(states)
        assert len(blob) == (size + 3) // 4
        assert unpack_occupancy(blob, size) == states

    def test_pack_unpack_explicit_four_states_and_validation(self) -> None:
        src = [STATE_OPEN, STATE_BOOKED, STATE_BLOCKED, STATE_UNKNOWN, STATE_UNKNOWN]
        blob = pack_occupancy(src)
        assert len(blob) == 2
        assert unpack_occupancy(blob, len(src)) == src

        with pytest.raises(ValueError):
            pack_occupancy([4])
        with pytest.raises(ValueError):
            pack_occupancy([-1])
        with pytest.raises(ValueError):
            pack_occupancy([True])  # type: ignore[list-item]
        with pytest.raises(ValueError):
            unpack_occupancy(b"\x00", 5)

    def test_layout_deduplication_ignores_dom_order_and_minor_jitter(self, tmp_path: Path) -> None:
        db = tmp_path / "seat_timeline.db"
        seats_a = [
            _make_seat("H1", "H", 1, state=STATE_OPEN, x=28.0, y=210.0),
            _make_seat("H2", "H", 2, state=STATE_BOOKED, x=56.0, y=210.0),
            _make_seat("I1", "I", 1, state=STATE_BLOCKED, x=28.0, y=240.0),
        ]
        # Same seats reversed and jittered by 1-2px (within 8px quantization bucket).
        seats_b = [
            _make_seat("I1", "I", 1, state=STATE_OPEN, x=29.5, y=241.0),
            _make_seat("H2", "H", 2, state=STATE_OPEN, x=55.0, y=209.0),
            _make_seat("H1", "H", 1, state=STATE_BOOKED, x=29.0, y=211.0),
        ]
        seats_c = seats_a + [_make_seat("I2", "I", 2, state=STATE_OPEN, x=56.0, y=240.0)]

        show_key = build_show_key("Dune: Part Three", "PVR Palazzo", "2026-12-20", "07:45 PM", "IMAX IMAX 2D")
        assert show_key.endswith("|2026-12-20|19:45|IMAX 2D")

        with SeatTimelineStore(db) as store:
            r1 = store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo, Nexus Vijaya Mall",
                movie_name="Dune: Part Three",
                format_label="IMAX IMAX 2D",
                show_date="2026-12-20",
                show_time="07:45 PM",
                raw_seats=seats_a,
                captured_at_ms=1_000_000,
            )
            r2 = store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo, Nexus Vijaya Mall",
                movie_name="Dune: Part Three",
                format_label="IMAX 2D",
                show_date="2026-12-20",
                show_time="07:45 PM",
                raw_seats=seats_b,
                captured_at_ms=1_300_000,
            )
            r3 = store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo, Nexus Vijaya Mall",
                movie_name="Dune: Part Three",
                format_label="IMAX 2D",
                show_date="2026-12-20",
                show_time="07:45 PM",
                raw_seats=seats_c,
                captured_at_ms=1_600_000,
            )
            assert r1.layout_created is True
            assert r2.layout_created is False
            assert r2.layout_hash == r1.layout_hash
            assert r3.layout_created is True
            assert r3.layout_hash != r1.layout_hash

            layout_count = store._conn.execute("SELECT COUNT(*) FROM seat_layouts").fetchone()[0]
            assert layout_count == 2


class TestTransitionClassificationAndAnalytics:
    def test_hold_released_vs_cancel_reopen_block_open_heavy_booking_and_prime_rows(self, tmp_path: Path) -> None:
        db = tmp_path / "classify.db"
        show_key = build_show_key("Dune 3", "PVR Palazzo", "2026-12-20", "11:00 PM", "IMAX 2D")
        t0 = 1_700_000_000_000

        def build_grid(overrides: dict[str, int]) -> list[dict]:
            seats = []
            for row in ("A", "B", "E", "F", "G", "H", "I"):
                for col in range(1, 5):
                    sid = f"{row}{col}"
                    seats.append(_make_seat(sid, row, col, state=overrides.get(sid, STATE_OPEN)))
            return seats

        with SeatTimelineStore(db) as store:
            # T0 baseline: A1/A2/H1/F1/I1 open, A3/A4/B1/B2 blocked, E1 unknown.
            store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo",
                movie_name="Dune 3",
                format_label="IMAX 2D",
                show_date="2026-12-20",
                show_time="11:00 PM",
                raw_seats=build_grid(
                    {
                        "A3": STATE_BLOCKED,
                        "A4": STATE_BLOCKED,
                        "B1": STATE_BLOCKED,
                        "B2": STATE_BLOCKED,
                        "E1": STATE_UNKNOWN,
                    }
                ),
                captured_at_ms=t0,
            )

            # T1 (+5m): book A1, A2 (single/non-wave -> BOOKED), and E1 UNKNOWN->OPEN (PRIME_ROW_OPENED).
            r1 = store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo",
                movie_name="Dune 3",
                format_label="IMAX 2D",
                show_date="2026-12-20",
                show_time="11:00 PM",
                raw_seats=build_grid(
                    {
                        "A1": STATE_BOOKED,
                        "A2": STATE_BOOKED,
                        "A3": STATE_BLOCKED,
                        "A4": STATE_BLOCKED,
                        "B1": STATE_BLOCKED,
                        "B2": STATE_BLOCKED,
                        "E1": STATE_OPEN,
                    }
                ),
                captured_at_ms=t0 + 5 * 60_000,
            )
            by_id_1 = {tr.seat_id: tr for tr in r1.transitions}
            assert by_id_1["A1"].event_type == "BOOKED"
            assert by_id_1["A2"].event_type == "BOOKED"
            assert by_id_1["E1"].event_type == "PRIME_ROW_OPENED"
            assert by_id_1["E1"].is_prime_row is True
            assert "PRIME_ROW_OPENED" in r1.wave_tags

            # T2 (+18m after T1 exact boundary): A1 reopens -> HOLD_RELEASED.
            r2 = store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo",
                movie_name="Dune 3",
                format_label="IMAX 2D",
                show_date="2026-12-20",
                show_time="11:00 PM",
                raw_seats=build_grid(
                    {
                        "A2": STATE_BOOKED,
                        "A3": STATE_BLOCKED,
                        "A4": STATE_BLOCKED,
                        "B1": STATE_BLOCKED,
                        "B2": STATE_BLOCKED,
                    }
                ),
                captured_at_ms=t0 + 5 * 60_000 + HOLD_RELEASE_WINDOW_MS,
            )
            assert {tr.seat_id: tr.event_type for tr in r2.transitions} == {"A1": "HOLD_RELEASED"}

            # T3 (+19m after T1): A2 reopens -> CANCEL_REOPEN.
            r3 = store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo",
                movie_name="Dune 3",
                format_label="IMAX 2D",
                show_date="2026-12-20",
                show_time="11:00 PM",
                raw_seats=build_grid(
                    {
                        "A3": STATE_BLOCKED,
                        "A4": STATE_BLOCKED,
                        "B1": STATE_BLOCKED,
                        "B2": STATE_BLOCKED,
                    }
                ),
                captured_at_ms=t0 + 24 * 60_000,
            )
            assert {tr.seat_id: tr.event_type for tr in r3.transitions} == {"A2": "CANCEL_REOPEN"}

            # T4 (+30m): 4 blocked seats open together -> BLOCK_OPENED wave.
            r4 = store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo",
                movie_name="Dune 3",
                format_label="IMAX 2D",
                show_date="2026-12-20",
                show_time="11:00 PM",
                raw_seats=build_grid({}),
                captured_at_ms=t0 + 30 * 60_000,
            )
            assert "BLOCK_OPENED" in r4.wave_tags
            assert len(r4.transitions) == 4
            assert all(tr.event_type == "BLOCK_OPENED" for tr in r4.transitions)

            # T5 (+40m): 6 seats close together -> HEAVY_BOOKING wave.
            r5 = store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo",
                movie_name="Dune 3",
                format_label="IMAX 2D",
                show_date="2026-12-20",
                show_time="11:00 PM",
                raw_seats=build_grid(
                    {
                        "H1": STATE_BOOKED,
                        "H2": STATE_BOOKED,
                        "H3": STATE_BOOKED,
                        "H4": STATE_BOOKED,
                        "F1": STATE_BOOKED,
                        "F2": STATE_BOOKED,
                    }
                ),
                captured_at_ms=t0 + 40 * 60_000,
            )
            assert "HEAVY_BOOKING" in r5.wave_tags
            assert len(r5.transitions) == 6
            assert all(tr.event_type == "HEAVY_BOOKING" for tr in r5.transitions)
            assert all(tr.is_prime_row is True for tr in r5.transitions)

            # Confirm all Palazzo preferred rows recognized.
            assert set(PRIME_ROWS) == {"H", "F", "I", "G", "E"}
            assert set(ALERT_PRIME_ROWS) == {"H", "F", "I"}

    def test_t50_t90_survival_analytics_and_palazzo_filtering(self, tmp_path: Path) -> None:
        assert is_palazzo_theatre("PVR Palazzo, The Nexus Vijaya Mall, Chennai") is True
        assert is_palazzo_theatre("INOX Phoenix Market City, Velachery, Chennai") is False
        assert is_palazzo_theatre("PVR VR Mall, Anna Nagar, Chennai") is False
        assert is_district_https_url("https://www.district.in/movies/dune-MV1") is True
        assert is_district_https_url("http://www.district.in/movies/dune-MV1") is False
        assert is_district_https_url("https://www.district.in:8443/movies/dune-MV1") is False
        assert is_district_https_url("https://user@www.district.in/movies/dune-MV1") is False
        assert is_district_https_url("https://evil.example/www.district.in") is False

        db = tmp_path / "analytics.db"
        t0 = 1_700_000_000_000
        show_key = build_show_key("Dune 3", "PVR Palazzo", "2026-12-20", "07:45 PM", "IMAX 2D")
        base_ids = [("H", 1), ("H", 2), ("F", 1), ("F", 2), ("I", 1), ("I", 2), ("G", 1), ("E", 1), ("A", 1), ("A", 2)]

        def make_frame(booked_ids: set[str]) -> list[dict]:
            return [
                _make_seat(f"{r}{c}", r, c, state=STATE_BOOKED if f"{r}{c}" in booked_ids else STATE_OPEN)
                for r, c in base_ids
            ]

        with SeatTimelineStore(db) as store:
            # 0% booked at T0
            store.record_snapshot(
                show_key=show_key, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=make_frame(set()), captured_at_ms=t0,
            )
            # 50% booked at T0 + 15m (H1, H2 sold out; F/I/G/E still open)
            store.record_snapshot(
                show_key=show_key, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=make_frame({"H1", "H2", "A1", "A2", "G1"}), captured_at_ms=t0 + 15 * 60_000,
            )
            # 90% booked at T0 + 45m (only I2 open)
            store.record_snapshot(
                show_key=show_key, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=make_frame({"H1", "H2", "F1", "F2", "I1", "G1", "E1", "A1", "A2"}),
                captured_at_ms=t0 + 45 * 60_000,
            )

            an = store.compute_show_analytics(show_key)
            rollup = store.get_rollup(show_key)
            assert an["t50_ms"] == 15 * 60_000
            assert an["t90_ms"] == 45 * 60_000
            assert an["row_survival_ms"]["H"] == 0
            assert an["row_survival_ms"]["F"] == 15 * 60_000
            assert an["row_survival_ms"]["I"] == 45 * 60_000
            assert an["row_still_open"]["I"] is True
            assert an["row_still_open"]["H"] is False
            assert rollup is not None
            assert rollup["t50_ms"] == 15 * 60_000
            assert rollup["t90_ms"] == 45 * 60_000
            assert rollup["h_survival_ms"] == 0
            assert rollup["f_survival_ms"] == 15 * 60_000
            assert rollup["i_survival_ms"] == 45 * 60_000

            # Filtering prioritizes Palazzo only and excludes Phoenix/VR Mall.
            candidates = [
                {"show_key": "other1", "theatre_name": "INOX Phoenix Market City", "show_date": "2026-12-20", "show_time": "07:25 PM"},
                {"show_key": show_key, "theatre_name": "PVR Palazzo, Nexus Vijaya Mall", "show_date": "2026-12-20", "show_time": "07:45 PM"},
                {"show_key": "other2", "theatre_name": "PVR VR Mall, Anna Nagar", "show_date": "2026-12-20", "show_time": "08:00 PM"},
                {"show_key": "pal-new", "theatre_name": "PVR Palazzo, Nexus Vijaya Mall", "show_date": "2026-12-21", "show_time": "01:05 PM"},
            ]
            due = filter_and_prioritize_palazzo_shows(candidates, store, now_ms=t0 + 120 * 60_000)
            assert [d["show_key"] for d in due] == ["pal-new", show_key]


class TestHtmlReportAndCli:
    def test_html_report_self_contained_xss_safe_and_valid_js(self, tmp_path: Path) -> None:
        db = tmp_path / "report.db"
        out_html = tmp_path / "timeline.html"
        xss_movie = 'Dune 3 </script><script>window.XSS=1</script><img src=x onerror=alert(1)>'
        xss_seat = 'H1</script><svg onload=alert(1)>'
        show_key = build_show_key("Dune 3", "PVR Palazzo", "2026-12-20", "07:45 PM", "IMAX 2D")
        t0 = 1_700_000_000_000

        with SeatTimelineStore(db) as store:
            store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo <b>Mall</b>",
                movie_name=xss_movie,
                format_label="IMAX 2D",
                show_date="2026-12-20",
                show_time="07:45 PM",
                raw_seats=[
                    _make_seat(xss_seat, "H", 1, state=STATE_BOOKED),
                    _make_seat("F1", "F", 1, state=STATE_OPEN),
                ],
                captured_at_ms=t0,
            )
            store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo <b>Mall</b>",
                movie_name=xss_movie,
                format_label="IMAX 2D",
                show_date="2026-12-20",
                show_time="07:45 PM",
                raw_seats=[
                    _make_seat(xss_seat, "H", 1, state=STATE_OPEN),
                    _make_seat("F1", "F", 1, state=STATE_OPEN),
                ],
                captured_at_ms=t0 + 25 * 60_000,
            )

        written = generate_timeline_html(db, out_html, show_key=show_key)
        assert written == out_html
        content = out_html.read_text(encoding="utf-8")

        # Zero external CDN / network URLs (only W3C SVG namespace literal allowed) or innerHTML usage.
        stripped = content.replace("http://www.w3.org/2000/svg", "")
        assert "http://" not in stripped
        assert "https://" not in stripped
        assert not re.search(r"<(?:script[^>]+src|link[^>]+href|img[^>]+src)\s*=", content, re.IGNORECASE)
        assert "innerHTML" not in content
        assert "Content-Security-Policy" in content

        # YouTube-style scrubber slider & all 5 color-coded dot hex codes exist.
        assert 'id="timeline-slider"' in content
        assert 'id="marker-layer"' in content
        assert 'id="seat-svg"' in content
        assert 'id="curve-svg"' in content
        for color in ("#22c55e", "#38bdf8", "#f59e0b", "#a855f7", "#ef4444"):
            assert color in content

        # Safe JSON escaping prevents </script> breakout and round-trips cleanly.
        assert "</script><script>window.XSS=1" not in content
        m_data = re.search(
            r'<script type="application/json" id="timeline-data">(.*?)</script>',
            content,
            flags=re.DOTALL,
        )
        assert m_data is not None
        parsed = json.loads(m_data.group(1))
        assert parsed["shows"][0]["movie_name"] == xss_movie
        assert parsed["shows"][0]["frames"][1]["dot"] == "PRIME_ROW_OPENED"

        # Syntax-check inline JS with Node when available.
        scripts = re.findall(r"<script>(.*?)</script>", content, flags=re.DOTALL)
        assert len(scripts) == 1
        node_check = subprocess.run(
            ["node", "--check", "-e", scripts[0]],
            capture_output=True,
            text=True,
            check=False,
        )
        # Fallback if node --check rejects -e: compile via new Function.
        if node_check.returncode != 0:
            fn_check = subprocess.run(
                ["node", "-e", "let s='';process.stdin.on('data',d=>s+=d).on('end',()=>{new Function(s);});"],
                input=scripts[0],
                capture_output=True,
                text=True,
                check=False,
            )
            assert fn_check.returncode == 0, fn_check.stderr

    def test_empty_db_html_report_and_cli_seat_report_no_browser(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db = tmp_path / "empty.db"
        out_html = tmp_path / "empty.html"
        opened_urls: list[str] = []
        monkeypatch.setattr(webbrowser, "open", lambda url, *a, **kw: opened_urls.append(url))

        exit_code = track_pattern.main(
            ["--config", "config.prod.json", "--seat-db", str(db), "--seat-report", str(out_html)]
        )
        assert exit_code == 0
        assert opened_urls == []
        assert out_html.exists()
        assert "No Palazzo seat snapshots recorded yet" in out_html.read_text(encoding="utf-8")
        stdout = capsys.readouterr().out
        assert "Offline seat timeline report written to" in stdout


class TestSilentAlertsAndSweepGuards:
    def test_silent_prime_reopen_alert_encrypted_v2_and_30m_cooldown(self, tmp_path: Path) -> None:
        db = tmp_path / "alerts.db"
        master_key = generate_auth_key()
        ncfg = NotificationConfig(
            ntfy_topic="palazzo-test-topic",
            auth_key=master_key,
            remote_pin=master_key,
        )
        show_key = build_show_key("Dune 3", "PVR Palazzo", "2026-12-20", "07:45 PM", "IMAX 2D")
        t0 = 1_700_000_000_000
        sent_payloads = []

        async def fake_sender(payload) -> bool:
            sent_payloads.append(payload)
            return True

        with SeatTimelineStore(db) as store:
            # Baseline: H12 booked -> must NOT alert.
            ing0 = store.record_snapshot(
                show_key=show_key, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=[_make_seat("H12", "H", 12, state=STATE_BOOKED)],
                captured_at_ms=t0,
            )
            assert ing0.prime_alert_seats == []

            # +25m: H12 reopens -> MUST send silent default-priority encrypted v2 alert.
            ing1 = store.record_snapshot(
                show_key=show_key, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=[_make_seat("H12", "H", 12, state=STATE_OPEN)],
                captured_at_ms=t0 + 25 * 60_000,
            )
            assert asyncio.run(
                send_prime_reopen_alert_if_eligible(
                    store, ncfg, ing1,
                    movie_name="Dune 3", theatre_name="PVR Palazzo",
                    show_date="2026-12-20", show_time="07:45 PM",
                    format_label="IMAX 2D", sender=fake_sender,
                )
            ) is True
            assert len(sent_payloads) == 1
            payload = sent_payloads[0]
            assert payload.priority == "default"
            assert payload.headers["Priority"] == "default"
            assert payload.alert_type == "STATUS"
            assert "SEAT_LOCKED" not in payload.plain_title

            # Verify v2 AES-GCM envelope with strict context binding.
            verified = verify_envelope(
                payload.body,
                master_key,
                expected_topic="palazzo-test-topic",
                expected_channel="ntfy-alert",
                require_context_binding=True,
                strict_v2_only=True,
            )
            assert verified.valid is True
            assert verified.payload is not None
            assert verified.payload["priority"] == "default"
            assert verified.payload["type"] == "STATUS"
            assert "H12" in verified.payload["message"]

            # Re-book and reopen within 10m (< 30m cooldown) -> MUST suppress.
            store.record_snapshot(
                show_key=show_key, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=[_make_seat("H12", "H", 12, state=STATE_BOOKED)],
                captured_at_ms=t0 + 30 * 60_000,
            )
            ing2 = store.record_snapshot(
                show_key=show_key, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=[_make_seat("H12", "H", 12, state=STATE_OPEN)],
                captured_at_ms=t0 + 35 * 60_000,
            )
            assert asyncio.run(
                send_prime_reopen_alert_if_eligible(
                    store, ncfg, ing2,
                    movie_name="Dune 3", theatre_name="PVR Palazzo",
                    show_date="2026-12-20", show_time="07:45 PM",
                    format_label="IMAX 2D", sender=fake_sender,
                )
            ) is False
            assert len(sent_payloads) == 1

            # After full 30m cooldown -> MUST send again.
            store.record_snapshot(
                show_key=show_key, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=[_make_seat("H12", "H", 12, state=STATE_BOOKED)],
                captured_at_ms=t0 + 50 * 60_000,
            )
            ing3 = store.record_snapshot(
                show_key=show_key, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=[_make_seat("H12", "H", 12, state=STATE_OPEN)],
                captured_at_ms=t0 + 25 * 60_000 + PRIME_REOPEN_COOLDOWN_MS,
            )
            assert asyncio.run(
                send_prime_reopen_alert_if_eligible(
                    store, ncfg, ing3,
                    movie_name="Dune 3", theatre_name="PVR Palazzo",
                    show_date="2026-12-20", show_time="07:45 PM",
                    format_label="IMAX 2D", sender=fake_sender,
                )
            ) is True
            assert len(sent_payloads) == 2

    def test_sweep_respects_hourly_budget_and_pauses_on_captcha(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        cfg = load_config("config.prod.json", headless_override=True)
        cfg.browser.profile_dir = str(tmp_path / "ff")
        cfg.safety.save_screenshots = False
        db = tmp_path / "sweep.db"

        # Seed hourly budget exhaustion (18 fetches in last hour).
        now_ms = int(__import__("time").time() * 1000)
        with SeatTimelineStore(db) as store:
            store.record_sweep_run(
                started_at_ms=now_ms - 60_000,
                finished_at_ms=now_ms - 30_000,
                shows_scanned=MAX_SEAT_FETCHES_PER_HOUR,
                fetch_count=MAX_SEAT_FETCHES_PER_HOUR,
                status="OK",
            )

        class FakePage:
            url = "https://www.district.in/movies/dune-MV1"

        class FakeContext:
            pages = [FakePage()]

            async def close(self) -> None:
                pass

        class FakePlaywrightCM:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, *_a):
                pass

        async def fake_launch(*_a, **_kw):
            return FakeContext()

        async def fake_primary(ctx, _cfg):
            return ctx.pages[0]

        async def fake_discover(*_a, **_kw):
            return "https://www.district.in/movies/dune-MV1"

        monkeypatch.setattr("src.seat_timeline.async_playwright", lambda: FakePlaywrightCM())
        monkeypatch.setattr("src.seat_timeline._launch_firefox_context", fake_launch)
        monkeypatch.setattr("src.seat_timeline._get_primary_page", fake_primary)
        monkeypatch.setattr("src.seat_timeline._discover_movie_url", fake_discover)

        res_cap = asyncio.run(run_palazzo_seat_sweep(cfg, db_path=db, once=True))
        assert res_cap.success is True
        assert res_cap.status == "BUDGET_CAP"
        assert res_cap.fetch_count == 0

        # Fresh DB: CAPTCHA triggers immediate pause + ntfy alert (never bypassed).
        db2 = tmp_path / "sweep_captcha.db"
        from src.pattern_tracker import _CaptchaBlockError

        async def fake_collect_blocked(*_a, **_kw):
            raise _CaptchaBlockError("Cloudflare / Turnstile verification detected", "https://www.district.in/")

        ntfy_sent = []

        async def fake_ntfy(payload) -> bool:
            ntfy_sent.append(payload)
            return True

        monkeypatch.setattr("src.seat_timeline._collect_palazzo_show_links", fake_collect_blocked)
        monkeypatch.setattr("src.seat_timeline.send_ntfy", fake_ntfy)

        res_blk = asyncio.run(run_palazzo_seat_sweep(cfg, db_path=db2, once=True))
        assert res_blk.success is False
        assert res_blk.status == "CAPTCHA_PAUSE"
        assert "never bypassed" in res_blk.reason
        assert len(ntfy_sent) == 1
        assert "CAPTCHA" in ntfy_sent[0].headers["Title"]


class TestPhoneTimelineRelayAndAtomicReport:
    def test_relay_payload_size_guard_and_v2_encrypted_roundtrip(self, tmp_path: Path) -> None:
        db = tmp_path / "relay.db"
        master_key = generate_auth_key()
        ncfg = NotificationConfig(
            ntfy_topic="palazzo-relay-topic",
            auth_key=master_key,
            remote_pin=master_key,
        )
        show_key = build_show_key("Dune: Part Three", "PVR Palazzo", "2026-12-20", "07:45 PM", "IMAX 2D")
        t0 = 1_700_000_000_000

        # Build realistic 442-seat Palazzo grid (17 rows x 26 seats)
        def make_442(overrides: dict[str, int]) -> list[dict]:
            seats = []
            for r_idx in range(17):
                row_lbl = chr(ord("A") + r_idx)
                for col in range(1, 27):
                    sid = f"{row_lbl}{col}"
                    seats.append(_make_seat(sid, row_lbl, col, state=overrides.get(sid, STATE_BOOKED)))
            return seats

        with SeatTimelineStore(db) as store:
            store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo, Nexus Vijaya Mall",
                movie_name="Dune: Part Three",
                format_label="IMAX 2D",
                show_date="2026-12-20",
                show_time="07:45 PM",
                raw_seats=make_442({"F10": STATE_OPEN, "F11": STATE_OPEN, "F12": STATE_OPEN}),
                captured_at_ms=t0,
            )
            ing1 = store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo, Nexus Vijaya Mall",
                movie_name="Dune: Part Three",
                format_label="IMAX 2D",
                show_date="2026-12-20",
                show_time="07:45 PM",
                raw_seats=make_442({"F10": STATE_OPEN, "F11": STATE_OPEN, "F12": STATE_OPEN, "H12": STATE_OPEN, "H13": STATE_OPEN}),
                captured_at_ms=t0 + 25 * 60_000,
            )

            sent_payloads = []

            async def fake_sender(payload) -> bool:
                sent_payloads.append(payload)
                return True

            ok = asyncio.run(
                send_timeline_relay_if_eligible(store, ncfg, ing1, interval_seconds=30.0, sender=fake_sender)
            )
            assert ok is True
            assert len(sent_payloads) == 1
            ntfy = sent_payloads[0]
            assert ntfy.priority == "default"
            assert ntfy.headers["Priority"] == "default"
            assert ntfy.headers["Title"] == "Encrypted Ticket Alert"
            assert ntfy.headers["Tags"] == "lock"
            assert "Click" not in ntfy.headers
            assert len(ntfy.body.encode("utf-8")) < MAX_RELAY_PAYLOAD_BYTES

            verified = verify_envelope(
                ntfy.body,
                master_key,
                expected_topic="palazzo-relay-topic",
                expected_channel="ntfy-alert",
                require_context_binding=True,
                strict_v2_only=True,
            )
            assert verified.valid is True
            data = verified.payload
            assert data is not None
            assert data["type"] == RELAY_MESSAGE_TYPE
            assert data["show_key"] == show_key
            assert data["open_count"] == 5
            assert data["prime_rows"]["H"]["open"] == 2
            assert data["prime_rows"]["H"]["max_run"] == 2
            assert data["prime_rows"]["F"]["open"] == 3
            assert data["prime_rows"]["F"]["max_run"] == 3
            assert data["events"][0]["event_type"] == "PRIME_ROW_OPENED"
            assert "H12" in data["events"][0]["seat_ids"]
            assert "occupancy_b64" in data
            assert "layout_rows" in data
            assert sum(r["n"] for r in data["layout_rows"]) == 442
            assert "analytics" in data
            assert "book_score" in data["analytics"]
            assert "verdict" in data["analytics"]

        # Unpaired config MUST refuse to send plaintext relay.
        unpaired = NotificationConfig(ntfy_topic="palazzo-relay-topic", auth_key=None, remote_pin=None)
        with SeatTimelineStore(db) as store:
            assert asyncio.run(
                send_timeline_relay_if_eligible(store, unpaired, ing1, sender=fake_sender)
            ) is False
            assert len(sent_payloads) == 1

    def test_relay_drops_occupancy_grid_when_seat_map_exceeds_size_limit(self, tmp_path: Path) -> None:
        db = tmp_path / "relay_huge.db"
        master_key = generate_auth_key()
        show_key = build_show_key("Huge Hall Movie", "PVR Palazzo", "2026-12-21", "09:00 PM", "IMAX 2D")

        # 6,000+ seats guarantees 2-bit base64 alone > 2 KB and encrypted > 3.5 KB -> must fall back.
        huge_seats = []
        for r_idx in range(26):
            row_lbl = chr(ord("A") + r_idx)
            for col in range(1, 261):
                huge_seats.append(_make_seat(f"{row_lbl}{col}", row_lbl, col, state=STATE_OPEN if col % 5 == 0 else STATE_BOOKED))

        with SeatTimelineStore(db) as store:
            store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo, Nexus Vijaya Mall",
                movie_name="Huge Hall Movie",
                format_label="IMAX 2D",
                show_date="2026-12-21",
                show_time="09:00 PM",
                raw_seats=huge_seats,
                captured_at_ms=1_700_000_000_000,
            )
            relay = build_timeline_relay_payload(
                store,
                show_key,
                auth_key=master_key,
                topic="palazzo-relay-topic",
                max_bytes=MAX_RELAY_PAYLOAD_BYTES,
            )
            assert relay["type"] == RELAY_MESSAGE_TYPE
            assert "occupancy_b64" not in relay
            assert "layout_rows" not in relay
            assert "row_counts" in relay
            assert relay["open_count"] == 26 * 52
            from src.crypto_auth import sign_envelope

            env = sign_envelope(relay, master_key, topic="palazzo-relay-topic", channel="ntfy-alert")
            assert len(env.encode("utf-8")) < MAX_RELAY_PAYLOAD_BYTES

    def test_relay_interval_gate_significant_bypass_and_min_gap_floor(self, tmp_path: Path) -> None:
        db = tmp_path / "relay_gate.db"
        show_key = build_show_key("Dune 3", "PVR Palazzo", "2026-12-20", "07:45 PM", "IMAX 2D")
        t0 = 1_700_000_000_000

        with SeatTimelineStore(db) as store:
            assert should_send_timeline_relay(store, show_key, t0, interval_seconds=30.0) == (True, "initial")
            store.mark_relay_sent(show_key, t0)

            # Hard 15s floor blocks even significant events.
            assert should_send_timeline_relay(
                store,
                show_key,
                t0 + int((RELAY_MIN_GAP_SECONDS * 1000) - 1),
                wave_tags=["PRIME_ROW_OPENED"],
                interval_seconds=30.0,
            ) == (False, "min_gap")

            # At 15s, routine update still waits for 30s aggressive interval (or 300s balanced).
            assert should_send_timeline_relay(
                store, show_key, t0 + 15_000, wave_tags=[], interval_seconds=30.0
            ) == (False, "interval_wait")
            assert should_send_timeline_relay(
                store, show_key, t0 + 30_000, wave_tags=[], interval_seconds=30.0
            ) == (True, "interval")
            assert should_send_timeline_relay(
                store, show_key, t0 + 120_000, wave_tags=[], interval_seconds=300.0
            ) == (False, "interval_wait")

            # Significant events bypass long interval once 15s hard floor elapsed.
            for sig_tag in ("PRIME_ROW_OPENED", "BLOCK_OPENED", "CANCEL_REOPEN", "HEAVY_BOOKING"):
                assert should_send_timeline_relay(
                    store, show_key, t0 + 16_000, wave_tags=[sig_tag], interval_seconds=900.0
                ) == (True, "significant")

    def test_atomic_html_report_write_and_cli_relay_flags(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        db = tmp_path / "atomic.db"
        out_html = tmp_path / "report.html"
        replace_calls: list[tuple[Path, Path]] = []
        real_replace = __import__("os").replace

        def spy_replace(src, dst) -> None:
            replace_calls.append((Path(src), Path(dst)))
            real_replace(src, dst)

        monkeypatch.setattr("src.seat_timeline.os.replace", spy_replace)
        written = generate_timeline_html(db, out_html)
        assert written == out_html
        assert out_html.exists()
        assert len(replace_calls) == 1
        src_p, dst_p = replace_calls[0]
        assert ".tmp." in src_p.name
        assert dst_p == out_html
        assert not src_p.exists()

        # Verify CLI parser defaults and validation.
        parser = track_pattern.build_parser()
        args = parser.parse_args(["--track-seats", "--phone-relay"])
        assert args.phone_relay is True
        assert args.relay_interval_seconds == RELAY_DEFAULT_INTERVAL_SECONDS
        with pytest.raises(ValueError):
            asyncio.run(track_pattern._async_main(parser.parse_args(["--track-seats", "--relay-interval-seconds", "0"])))

    def test_relay_prime_reopens_sold_out_cadence_budget_button_warn_and_perf(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from src import crypto_auth, seat_timeline

        db = tmp_path / "perf.db"
        master_key = generate_auth_key()
        ncfg = NotificationConfig(ntfy_topic="palazzo-relay-topic", auth_key=master_key, remote_pin=master_key)
        sk = build_show_key("Dune 3", "PVR Palazzo", "2026-12-20", "07:45 PM", "IMAX 2D")
        t0 = 1_700_000_000_000

        def make_frame(open_ids: set[str]) -> list[dict]:
            ids = [("A", 1), ("A", 2), ("A", 3), ("H", 10), ("H", 11), ("F", 5)]
            return [_make_seat(f"{r}{c}", r, c, state=STATE_OPEN if f"{r}{c}" in open_ids else STATE_BOOKED) for r, c in ids]

        with SeatTimelineStore(db) as store:
            # Frame 0: all booked (SOLD_OUT in show_meta!)
            store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=make_frame(set()), captured_at_ms=t0,
            )
            assert store.get_show_meta(sk)["status"] == "SOLD_OUT"

            # P1-7(a): filter reads show_meta SOLD_OUT status (60-120m cadence) and maps is_available=="0" -> SOLD_OUT
            due_sold_out = filter_and_prioritize_palazzo_shows(
                [{"show_key": sk, "theatre_name": "PVR Palazzo, Nexus Vijaya Mall", "show_date": "2026-12-20", "show_time": "07:45 PM"}],
                store,
                now_ms=t0 + 1800_000,  # 30m < 60m sold-out cadence
            )
            assert due_sold_out == []
            due_after_60m = filter_and_prioritize_palazzo_shows(
                [{"show_key": sk, "theatre_name": "PVR Palazzo, Nexus Vijaya Mall", "show_date": "2026-12-20", "show_time": "07:45 PM"}],
                store,
                now_ms=t0 + 3600_000,
            )
            assert len(due_after_60m) == 1

            # P1-2(Py): 5-seat wave including H10, H11 populates prime_reopened_seats without BLOCK_OPENED masking
            ing1 = store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=make_frame({"A1", "A2", "A3", "H10", "H11"}), captured_at_ms=t0 + 25 * 60_000,
            )
            summaries = store.get_recent_event_summaries(sk, limit=3)
            assert summaries[0]["event_type"] == "BLOCK_OPENED"
            assert summaries[0]["prime_reopened_seats"] == ["H10", "H11"]
            assert summaries[0]["seat_ids"][:2] == ["H10", "H11"]

            # P2-3(a): Incremental rollup matches full analytics
            an = store.compute_show_analytics(sk)
            ro = store.get_rollup(sk)
            assert ro is not None
            assert ro["t50_ms"] == an["t50_ms"]
            assert ro["t90_ms"] == an["t90_ms"]
            assert ro["h_survival_ms"] == an["row_survival_ms"]["H"]
            assert ro["total_reopens"] == an["total_reopens"] == 5

            # P1-7(b): count_recent_fetches = max(sweep_runs_sum, keyframes_count_1h)
            assert store.count_recent_fetches(t0 + 30 * 60_000) == 2

            # P2-3(b): Relay sizes deterministically and calls sign_envelope EXACTLY ONCE
            sign_calls = {"n": 0}
            orig_sign = crypto_auth.sign_envelope

            def spy_sign(*args, **kwargs):
                sign_calls["n"] += 1
                return orig_sign(*args, **kwargs)

            monkeypatch.setattr("src.notifier.sign_envelope", spy_sign)
            sent = []

            async def fake_send(p) -> bool:
                sent.append(p)
                return True

            relay_dict = build_timeline_relay_payload(store, sk, keyframe_id=ing1.keyframe_id, auth_key=master_key, topic="palazzo-relay-topic")
            assert relay_dict["prime_reopened_seats"] == ["H10", "H11"]
            assert sign_calls["n"] == 0

            est_bytes = seat_timeline._measure_relay_bytes(relay_dict, auth_key=master_key, topic="palazzo-relay-topic")
            ok = asyncio.run(send_timeline_relay_if_eligible(store, ncfg, ing1, sender=fake_send))
            assert ok is True
            assert sign_calls["n"] == 1
            actual_bytes = len(sent[0].body.encode("utf-8"))
            assert abs(est_bytes - actual_bytes) <= 2

            # P2-3(c): generate_timeline_html accepts store= and _HTML_TEMPLATE updates cursor in O(1)
            report_path = tmp_path / "reuse.html"
            generate_timeline_html(db, report_path, store=store)
            html_text = report_path.read_text(encoding="utf-8")
            assert "updateTimelineCursor" in html_text
            assert "renderMarkers();" in html_text and "renderCurve();" in html_text

            # is_available=="0" forces SOLD_OUT cadence even when DB status is OPEN
            due_avail0 = filter_and_prioritize_palazzo_shows(
                [{"show_key": sk, "theatre_name": "PVR Palazzo, Nexus Vijaya Mall", "show_date": "2026-12-20", "show_time": "07:45 PM", "is_available": "0"}],
                store,
                now_ms=t0 + 40 * 60_000,
            )
            assert due_avail0 == []

        # P2-3(c): run_palazzo_seat_sweep skips report regen when wake_scanned==0 and report file exists
        regen_calls = {"n": 0}
        monkeypatch.setattr(seat_timeline, "generate_timeline_html", lambda *a, **kw: regen_calls.__setitem__("n", regen_calls["n"] + 1))

        class EmptySweepPage:
            url = "https://www.district.in/movies/dune-MV1"
            async def goto(self, url: str, **_kw):
                self.url = url
                return type("Resp", (), {"status": 200})()
            async def wait_for_timeout(self, _ms: int) -> None:
                pass
            async def wait_for_selector(self, _sel: str, timeout: int = 8000) -> None:
                pass
            async def evaluate(self, script: str):
                if "edgesuite" in script:
                    return None
                if "rate_limit" in script:
                    return {"rate_limit": False, "empty_hydration": False}
                if "document.querySelector('h1')" in script:
                    return "Dune 3"
                if "data-bot-date-idx" in script:
                    return [{"text": "20 Sun", "href": "?fromdate=2026-12-20", "is_active": True, "dom_idx": 0}]
                if "data-bot-show-idx" in script:
                    return [{"theatre_name": "PVR Palazzo, Nexus Vijaya Mall", "time_text": "07:45 PM", "format_text": "IMAX 2D", "href": ""}]
                return []

        # v2.8.2: button-only Palazzo showtime is retained with seat_url="" for click fallback
        cfg = load_config("config.prod.json", headless_override=True)
        _, links = asyncio.run(seat_timeline._collect_palazzo_show_links(EmptySweepPage(), cfg, "https://www.district.in/movies/dune-MV1"))
        assert len(links) == 1
        assert links[0]["seat_url"] == ""
        assert links[0]["date_label"] == "20 Sun"
        assert links[0]["date_href"] == "?fromdate=2026-12-20"
        assert links[0]["dom_index"] == ""

        # Skip regen on wake_scanned==0 when file already exists
        class FakeCtx:
            pages = [EmptySweepPage()]
            async def close(self) -> None:
                pass
        class FakePW:
            async def __aenter__(self):
                return object()
            async def __aexit__(self, *_a):
                pass
        async def fake_launch(*_a, **_kw):
            return FakeCtx()
        async def fake_primary(ctx, _cfg):
            return ctx.pages[0]
        async def fake_discover(*_a, **_kw):
            return "https://www.district.in/movies/dune-MV1"

        existing_report = tmp_path / "existing.html"
        existing_report.write_text("<html></html>", encoding="utf-8")
        monkeypatch.setattr("src.seat_timeline.async_playwright", lambda: FakePW())
        monkeypatch.setattr("src.seat_timeline._launch_firefox_context", fake_launch)
        monkeypatch.setattr("src.seat_timeline._get_primary_page", fake_primary)
        monkeypatch.setattr("src.seat_timeline._discover_movie_url", fake_discover)
        cfg.browser.profile_dir = str(tmp_path / "ff")
        cfg.safety.save_screenshots = False
        asyncio.run(run_palazzo_seat_sweep(cfg, db_path=db, report_path=existing_report, once=True))
        assert regen_calls["n"] == 0

    def test_out_of_order_backfill_preserves_rollup_accuracy(self, tmp_path: Path) -> None:
        db = tmp_path / "backfill.db"
        sk = build_show_key("Dune 3", "PVR Palazzo", "2026-12-20", "07:45 PM", "IMAX 2D")
        t0 = 1_700_000_000_000
        ids = [("H", 1), ("H", 2), ("F", 1), ("F", 2), ("I", 1), ("I", 2), ("A", 1), ("A", 2)]

        def make_frame(booked_ids: set[str]) -> list[dict]:
            return [
                _make_seat(f"{r}{c}", r, c, state=STATE_BOOKED if f"{r}{c}" in booked_ids else STATE_OPEN)
                for r, c in ids
            ]

        with SeatTimelineStore(db) as store:
            # Record chronological snapshots at t0+10m (50% booked), t0+25m (reopen H1), t0+40m (all booked except I2).
            store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=make_frame({"H1", "H2", "A1", "A2"}), captured_at_ms=t0 + 10 * 60_000,
            )
            store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=make_frame({"H2", "A1", "A2"}), captured_at_ms=t0 + 25 * 60_000,
            )
            store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=make_frame({"H1", "H2", "F1", "F2", "I1", "A1", "A2"}), captured_at_ms=t0 + 40 * 60_000,
            )

            # Now insert an EARLIER backfill snapshot at t0 (0% booked). prev_row is None, MUST NOT clobber rollup!
            store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=make_frame(set()), captured_at_ms=t0,
            )

            an = store.compute_show_analytics(sk)
            rollup = store.get_rollup(sk)
            assert rollup is not None
            assert an["t50_ms"] == 10 * 60_000
            assert an["total_reopens"] == 1
            assert rollup["t50_ms"] == an["t50_ms"]
            assert rollup["t90_ms"] == an["t90_ms"]
            assert rollup["h_survival_ms"] == an["row_survival_ms"]["H"]
            assert rollup["f_survival_ms"] == an["row_survival_ms"]["F"]
            assert rollup["i_survival_ms"] == an["row_survival_ms"]["I"]
            assert rollup["total_reopens"] == an["total_reopens"] == 1
            assert rollup["last_updated_ms"] == t0 + 40 * 60_000

    def test_keyframe_dedup_heartbeat_and_single_pass_report_export(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from src import seat_timeline

        db = tmp_path / "dedup.db"
        sk = build_show_key("Dune 3", "PVR Palazzo", "2026-12-20", "07:45 PM", "IMAX 2D")
        t0 = 1_700_000_000_000
        heartbeat_ms = 6 * 3600_000
        seats_v1 = [_make_seat("H1", "H", 1, state=STATE_OPEN), _make_seat("F1", "F", 1, state=STATE_BOOKED)]
        seats_v2 = [_make_seat("H1", "H", 1, state=STATE_BOOKED), _make_seat("F1", "F", 1, state=STATE_BOOKED)]

        with SeatTimelineStore(db) as store:
            r0 = store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=seats_v1, captured_at_ms=t0,
            )
            assert r0.deduplicated is False

            # Identical frame 10m later -> deduplicated! Updates last_seen_ms & last_updated_ms.
            r1 = store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=seats_v1, captured_at_ms=t0 + 10 * 60_000,
            )
            assert r1.deduplicated is True
            assert r1.keyframe_id == r0.keyframe_id
            assert store._conn.execute("SELECT COUNT(*) FROM seat_keyframes").fetchone()[0] == 1
            assert store.get_show_meta(sk)["last_seen_ms"] == t0 + 10 * 60_000
            assert store.get_rollup(sk)["last_updated_ms"] == t0 + 10 * 60_000

            # count_recent_fetches still reflects sweep_runs even when keyframes are deduplicated.
            store.record_sweep_run(
                started_at_ms=t0, finished_at_ms=t0 + 1000, shows_scanned=2, fetch_count=2, status="OK"
            )
            assert store.count_recent_fetches(t0 + 15 * 60_000) == 2

            # Unchanged frame at exact 6h heartbeat writes a new keyframe!
            r2 = store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=seats_v1, captured_at_ms=t0 + heartbeat_ms,
            )
            assert r2.deduplicated is False
            assert r2.keyframe_id != r0.keyframe_id
            assert store._conn.execute("SELECT COUNT(*) FROM seat_keyframes").fetchone()[0] == 2

            # Changed frame writes normally.
            r3 = store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=seats_v2, captured_at_ms=t0 + heartbeat_ms + 5 * 60_000,
            )
            assert r3.deduplicated is False
            assert store._conn.execute("SELECT COUNT(*) FROM seat_keyframes").fetchone()[0] == 3

            # unchanged_dedup=False writes duplicate frame normally.
            r4 = store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="07:45 PM",
                raw_seats=seats_v2, captured_at_ms=t0 + heartbeat_ms + 10 * 60_000,
                unchanged_dedup=False,
            )
            assert r4.deduplicated is False
            assert store._conn.execute("SELECT COUNT(*) FROM seat_keyframes").fetchone()[0] == 4

            # Single-pass export_report_payload matches compute_show_analytics 100% and unpacks once per frame!
            expected_an = store.compute_show_analytics(sk)
            unpack_calls = {"n": 0}
            orig_unpack = seat_timeline.unpack_occupancy

            def spy_unpack(*args, **kwargs):
                unpack_calls["n"] += 1
                return orig_unpack(*args, **kwargs)

            monkeypatch.setattr(seat_timeline, "unpack_occupancy", spy_unpack)
            report = store.export_report_payload(selected_show_key=sk)
            assert unpack_calls["n"] == 4
            assert report["shows"][0]["analytics"] == expected_an
            assert len(report["shows"][0]["frames"]) == 4

            # build_timeline_relay_payload also unpacks each frame only once (no double-unpack of target keyframe).
            unpack_calls["n"] = 0
            relay = build_timeline_relay_payload(store, sk, keyframe_id=r3.keyframe_id)
            assert unpack_calls["n"] == 4
            assert relay["booked_count"] == 2

    def test_deduped_sweep_skips_html_regen_and_redundant_relay(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from src import seat_timeline

        db = tmp_path / "dedup_sweep.db"
        report_file = tmp_path / "dedup_report.html"
        report_file.write_text("<html>existing</html>", encoding="utf-8")
        sk = build_show_key("Dune 3", "PVR Palazzo", "2026-12-20", "07:45 PM", "IMAX 2D")
        raw_seats = [
            _make_seat("H1", "H", 1, state=STATE_OPEN),
            _make_seat("F1", "F", 1, state=STATE_BOOKED),
        ]
        show_entry = {
            "show_key": sk,
            "theatre_name": "PVR Palazzo, Nexus Vijaya Mall",
            "movie_name": "Dune 3",
            "format_label": "IMAX 2D",
            "show_date": "2026-12-20",
            "show_time": "07:45 PM",
            "seat_url": "https://www.district.in/seat-layout/palazzo-1",
            "is_available": "1",
        }

        # Seed initial snapshot 5m ago (no relay sent yet).
        with SeatTimelineStore(db) as store:
            store.record_snapshot(
                show_key=sk,
                theatre_name=show_entry["theatre_name"],
                movie_name=show_entry["movie_name"],
                format_label=show_entry["format_label"],
                show_date=show_entry["show_date"],
                show_time=show_entry["show_time"],
                raw_seats=raw_seats,
                captured_at_ms=seat_timeline._now_ms() - 5 * 60_000,
                seat_url=show_entry["seat_url"],
            )

        regen_calls = {"n": 0}
        relay_calls = {"n": 0}

        def spy_regen(*_a, **_kw):
            regen_calls["n"] += 1
            report_file.write_text("<html>regen</html>", encoding="utf-8")
            return report_file

        async def spy_relay(store, _cfg, ingest, **_kw) -> bool:
            relay_calls["n"] += 1
            store.mark_relay_sent(ingest.show_key, ingest.captured_at_ms)
            return True

        class FakePage:
            url = "https://www.district.in/movies/dune-MV1"

        class FakeCtx:
            pages = [FakePage()]

            async def close(self) -> None:
                pass

        class FakePW:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, *_a):
                pass

        async def fake_launch(*_a, **_kw):
            return FakeCtx()

        async def fake_primary(ctx, _cfg):
            return ctx.pages[0]

        async def fake_discover(*_a, **_kw):
            return "https://www.district.in/movies/dune-MV1"

        async def fake_collect(*_a, **_kw):
            return "Dune 3", [show_entry]

        async def fake_read_seats(*_a, **_kw):
            return raw_seats, "bottom"

        monkeypatch.setattr("src.seat_timeline.async_playwright", lambda: FakePW())
        monkeypatch.setattr("src.seat_timeline._launch_firefox_context", fake_launch)
        monkeypatch.setattr("src.seat_timeline._get_primary_page", fake_primary)
        monkeypatch.setattr("src.seat_timeline._discover_movie_url", fake_discover)
        monkeypatch.setattr("src.seat_timeline._collect_palazzo_show_links", fake_collect)
        monkeypatch.setattr("src.seat_timeline.filter_and_prioritize_palazzo_shows", lambda shows, *_a, **_kw: list(shows))
        monkeypatch.setattr("src.seat_timeline._read_seat_map_readonly", fake_read_seats)
        monkeypatch.setattr("src.seat_timeline.generate_timeline_html", spy_regen)
        monkeypatch.setattr("src.seat_timeline.send_timeline_relay_if_eligible", spy_relay)

        cfg = load_config("config.prod.json", headless_override=True)
        cfg.browser.profile_dir = str(tmp_path / "ff")
        cfg.safety.save_screenshots = False

        # Sweep 1: deduped frame, existing report, NO prior relay -> initial relay sent, HTML regen skipped.
        res1 = asyncio.run(
            run_palazzo_seat_sweep(cfg, db_path=db, report_path=report_file, once=True, phone_relay=True)
        )
        assert res1.success is True
        assert res1.shows_scanned == 1
        assert res1.relays_sent == 1
        assert relay_calls["n"] == 1
        assert regen_calls["n"] == 0

        # Sweep 2: deduped frame, existing report, relay already sent -> both relay and HTML regen skipped.
        res2 = asyncio.run(
            run_palazzo_seat_sweep(cfg, db_path=db, report_path=report_file, once=True, phone_relay=True)
        )
        assert res2.success is True
        assert res2.shows_scanned == 1
        assert res2.relays_sent == 0
        assert relay_calls["n"] == 1
        assert regen_calls["n"] == 0

        # Sweep 3: deduped frame, report deleted -> HTML regenerated, redundant relay still suppressed.
        report_file.unlink()
        res3 = asyncio.run(
            run_palazzo_seat_sweep(cfg, db_path=db, report_path=report_file, once=True, phone_relay=True)
        )
        assert res3.success is True
        assert relay_calls["n"] == 1
        assert regen_calls["n"] == 1


class TestButtonOnlyClickFallback:
    def test_collect_palazzo_show_links_keeps_button_only_and_rejects_untrusted_href(self) -> None:
        from src import seat_timeline

        class MixedPage:
            url = "https://www.district.in/movies/dune-MV1"

            async def goto(self, url: str, **_kw):
                self.url = url
                return type("Resp", (), {"status": 200})()

            async def wait_for_timeout(self, _ms: int) -> None:
                pass

            async def wait_for_selector(self, _sel: str, timeout: int = 8000) -> None:
                pass

            async def evaluate(self, script: str):
                if "edgesuite" in script:
                    return None
                if "rate_limit" in script:
                    return {"rate_limit": False, "empty_hydration": False}
                if "document.querySelector('h1')" in script:
                    return "Dune 3"
                if "data-bot-date-idx" in script:
                    return [{"text": "20 Sun", "href": "?fromdate=2026-12-20", "is_active": True, "dom_idx": 0}]
                if "data-bot-show-idx" in script:
                    return [
                        {
                            "theatre_name": "PVR Palazzo, Nexus Vijaya Mall",
                            "time_text": "07:45 PM",
                            "format_text": "IMAX 2D",
                            "href": "",
                            "dom_index": 3,
                            "is_available": True,
                        },
                        {
                            "theatre_name": "PVR Palazzo, Nexus Vijaya Mall",
                            "time_text": "08:30 PM",
                            "format_text": "IMAX 2D",
                            "href": "http://www.district.in/seat-layout/insecure",
                            "dom_index": 4,
                            "is_available": True,
                        },
                        {
                            "theatre_name": "PVR Palazzo, Nexus Vijaya Mall",
                            "time_text": "09:15 PM",
                            "format_text": "IMAX 2D",
                            "href": "https://evil.example/seat-layout/spoof",
                            "dom_index": 5,
                            "is_available": True,
                        },
                        {
                            "theatre_name": "PVR Palazzo, Nexus Vijaya Mall",
                            "time_text": "11:00 PM",
                            "format_text": "IMAX 2D",
                            "href": "/seat-layout/palazzo-ok-1",
                            "dom_index": 6,
                            "is_available": True,
                        },
                    ]
                return []

        cfg = load_config("config.prod.json", headless_override=True)
        title, links = asyncio.run(
            seat_timeline._collect_palazzo_show_links(MixedPage(), cfg, "https://www.district.in/movies/dune-MV1")
        )
        assert title == "Dune 3"
        assert [item["show_time"] for item in links] == ["07:45 PM", "11:00 PM"]
        btn_only, with_href = links
        assert btn_only["seat_url"] == ""
        assert btn_only["date_label"] == "20 Sun"
        assert btn_only["date_href"] == "?fromdate=2026-12-20"
        assert btn_only["dom_index"] == "3"
        assert with_href["seat_url"] == "https://www.district.in/seat-layout/palazzo-ok-1"
        assert with_href["dom_index"] == "6"

    def test_read_seat_map_by_click_readonly_clicks_showtime_handles_modal_and_returns_url(self) -> None:
        from src import seat_timeline

        expected_seats = [
            _make_seat("H1", "H", 1, is_available=True),
            _make_seat("F1", "F", 1, is_available=False),
        ]

        class FakeLocator:
            def __init__(self, page: "ClickFlowPage", selector: str) -> None:
                self._page = page
                self._selector = selector
                self.first = self

            async def count(self) -> int:
                if 'text-is("1")' in self._selector or "Select Seats" in self._selector:
                    return 1 if self._page.modal_open else 0
                return 1

            async def click(self) -> None:
                self._page.clicks.append(self._selector)
                if self._selector == '[data-bot-date-idx="0"]':
                    self._page.active_date_idx = 0
                elif self._selector == '[data-bot-show-idx="2"]':
                    self._page.modal_open = True
                    self._page.url = "https://www.district.in/seat-layout/palazzo-btn-745"
                elif 'text-is("1")' in self._selector:
                    self._page.picked_seat_count = 1
                elif "Select Seats" in self._selector:
                    self._page.modal_open = False
                    self._page.seats_ready = True

        class ClickFlowPage:
            def __init__(self, *, format_override: str = "IMAX 2D") -> None:
                self.url = "https://www.district.in/movies/dune-MV1"
                self.active_date_idx = 1
                self.modal_open = False
                self.picked_seat_count: int | None = None
                self.seats_ready = False
                self.clicks: list[str] = []
                self.gotos: list[str] = []
                self._format_override = format_override

            async def goto(self, url: str, **_kw):
                self.gotos.append(url)
                self.url = url
                return type("Resp", (), {"status": 200})()

            async def wait_for_timeout(self, _ms: int) -> None:
                pass

            async def wait_for_selector(self, _sel: str, timeout: int = 8000) -> None:
                if "available-seat" in _sel and not self.seats_ready:
                    raise TimeoutError("seat grid not ready")

            async def wait_for_function(self, _expr: str, timeout: int = 12000) -> None:
                assert self.modal_open or self.seats_ready

            def locator(self, selector: str) -> FakeLocator:
                return FakeLocator(self, selector)

            async def evaluate(self, script: str):
                if "edgesuite" in script:
                    return None
                if "rate_limit" in script:
                    return {"rate_limit": False, "empty_hydration": False}
                if "data-bot-date-idx" in script:
                    return [
                        {"text": "20 Sun", "href": "?fromdate=2026-12-20", "is_active": self.active_date_idx == 0, "dom_idx": 0},
                        {"text": "21 Mon", "href": "?fromdate=2026-12-21", "is_active": self.active_date_idx == 1, "dom_idx": 1},
                    ]
                if "data-bot-show-idx" in script:
                    if self.active_date_idx != 0:
                        return []
                    return [
                        {"theatre_name": "INOX Phoenix Market City", "time_text": "07:45 PM", "format_text": "IMAX 2D", "href": "", "dom_index": 0, "is_available": True},
                        {"theatre_name": "PVR Palazzo, Nexus Vijaya Mall", "time_text": "04:00 PM", "format_text": "IMAX 2D", "href": "", "dom_index": 1, "is_available": True},
                        {"theatre_name": "PVR Palazzo, Nexus Vijaya Mall", "time_text": "07:45 PM", "format_text": self._format_override, "href": "", "dom_index": 2, "is_available": True},
                    ]
                if "how many seats" in script:
                    return self.modal_open
                if "seats" in script:
                    return {"seats": expected_seats, "screen": {"position": "bottom"}}
                return None

        cfg = load_config("config.prod.json", headless_override=True)
        show = {
            "show_key": build_show_key("Dune 3", "PVR Palazzo", "2026-12-20", "07:45 PM", "IMAX 2D"),
            "theatre_name": "PVR Palazzo, Nexus Vijaya Mall",
            "movie_name": "Dune 3",
            "format_label": "IMAX 2D",
            "show_date": "2026-12-20",
            "show_time": "07:45 PM",
            "seat_url": "",
            "date_label": "20 Sun",
            "date_href": "?fromdate=2026-12-20",
            "dom_index": "99",  # intentionally stale to prove re-match via fresh _EXTRACT_SESSIONS_JS
        }
        page = ClickFlowPage()
        raw_seats, screen_pos, resolved_url = asyncio.run(
            seat_timeline._read_seat_map_by_click_readonly(
                page, cfg, "https://www.district.in/movies/dune-MV1", show
            )
        )
        assert raw_seats == expected_seats
        assert screen_pos == "bottom"
        assert resolved_url == "https://www.district.in/seat-layout/palazzo-btn-745"
        assert page.picked_seat_count == 1
        assert page.gotos == ["https://www.district.in/movies/dune-MV1"]
        assert page.clicks[0] == '[data-bot-date-idx="0"]'
        assert page.clicks[1] == '[data-bot-show-idx="2"]'
        assert any('text-is("1")' in sel for sel in page.clicks)
        assert any("Select Seats" in sel for sel in page.clicks)
        assert not any("available-seat" in sel or "H1" in sel or "pay" in sel.lower() for sel in page.clicks)

        # Fallback match on (is_palazzo_theatre, time_text) when format label differs.
        page_fallback = ClickFlowPage(format_override="IMAX")
        _, _, resolved_fallback = asyncio.run(
            seat_timeline._read_seat_map_by_click_readonly(
                page_fallback, cfg, "https://www.district.in/movies/dune-MV1", show
            )
        )
        assert resolved_fallback == "https://www.district.in/seat-layout/palazzo-btn-745"
        assert '[data-bot-show-idx="2"]' in page_fallback.clicks

        # Rejects insecure movie_url.
        with pytest.raises(ValueError):
            asyncio.run(
                seat_timeline._read_seat_map_by_click_readonly(
                    page_fallback, cfg, "http://www.district.in/movies/dune-MV1", show
                )
            )

    def test_sweep_ingests_button_only_show_caches_seat_url_and_reuses_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from src.pattern_tracker import _CaptchaBlockError

        db = tmp_path / "btn_sweep.db"
        sk = build_show_key("Dune 3", "PVR Palazzo", "2026-12-20", "07:45 PM", "IMAX 2D")
        raw_seats = [
            _make_seat("H1", "H", 1, state=STATE_OPEN),
            _make_seat("F1", "F", 1, state=STATE_BOOKED),
        ]
        button_show = {
            "show_key": sk,
            "theatre_name": "PVR Palazzo, Nexus Vijaya Mall",
            "movie_name": "Dune 3",
            "format_label": "IMAX 2D",
            "show_date": "2026-12-20",
            "show_time": "07:45 PM",
            "seat_url": "",
            "date_label": "20 Sun",
            "date_href": "?fromdate=2026-12-20",
            "dom_index": "2",
            "is_available": "1",
        }
        cached_url = "https://www.district.in/seat-layout/palazzo-cached-1"
        refreshed_url = "https://www.district.in/seat-layout/palazzo-refreshed-2"

        class FakePage:
            url = "https://www.district.in/movies/dune-MV1"

        class FakeCtx:
            def __init__(self) -> None:
                self.pages = [FakePage()]

            async def close(self) -> None:
                pass

        class FakePW:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, *_a):
                pass

        async def fake_launch(*_a, **_kw):
            return FakeCtx()

        async def fake_primary(ctx, _cfg):
            return ctx.pages[0]

        async def fake_discover(*_a, **_kw):
            return "https://www.district.in/movies/dune-MV1"

        async def fake_collect(*_a, **_kw):
            return "Dune 3", [dict(button_show)]

        calls = {"direct": [], "click": 0}
        behavior = {"direct_err": None, "click_err": None, "click_url": cached_url}

        async def fake_direct(page, seat_url: str):
            calls["direct"].append(seat_url)
            if behavior["direct_err"] is not None:
                raise behavior["direct_err"]
            page.url = seat_url
            return raw_seats, "bottom"

        async def fake_click(_page, _cfg, _movie_url: str, _show):
            calls["click"] += 1
            if behavior["click_err"] is not None:
                raise behavior["click_err"]
            return raw_seats, "bottom", behavior["click_url"]

        ntfy_sent = []

        async def fake_ntfy(payload) -> bool:
            ntfy_sent.append(payload)
            return True

        monkeypatch.setattr("src.seat_timeline.async_playwright", lambda: FakePW())
        monkeypatch.setattr("src.seat_timeline._launch_firefox_context", fake_launch)
        monkeypatch.setattr("src.seat_timeline._get_primary_page", fake_primary)
        monkeypatch.setattr("src.seat_timeline._discover_movie_url", fake_discover)
        monkeypatch.setattr("src.seat_timeline._collect_palazzo_show_links", fake_collect)
        monkeypatch.setattr("src.seat_timeline.filter_and_prioritize_palazzo_shows", lambda shows, *_a, **_kw: list(shows))
        monkeypatch.setattr("src.seat_timeline._read_seat_map_readonly", fake_direct)
        monkeypatch.setattr("src.seat_timeline._read_seat_map_by_click_readonly", fake_click)
        monkeypatch.setattr("src.seat_timeline.send_ntfy", fake_ntfy)

        cfg = load_config("config.prod.json", headless_override=True)
        cfg.browser.profile_dir = str(tmp_path / "ff")
        cfg.safety.save_screenshots = False

        # Sweep 1: button-only slot uses click fallback and persists resolved /seat-layout/ URL.
        res1 = asyncio.run(run_palazzo_seat_sweep(cfg, db_path=db, once=True))
        assert res1.success is True
        assert res1.shows_scanned == 1
        assert calls["direct"] == []
        assert calls["click"] == 1
        with SeatTimelineStore(db) as store:
            assert store.get_show_meta(sk)["seat_url"] == cached_url

        # Sweep 2: still href-less in DOM, reuses cached show_meta.seat_url via _read_seat_map_readonly.
        res2 = asyncio.run(run_palazzo_seat_sweep(cfg, db_path=db, once=True))
        assert res2.success is True
        assert res2.shows_scanned == 1
        assert calls["direct"] == [cached_url]
        assert calls["click"] == 1

        # Sweep 3: stale cached URL fails without CAPTCHA -> falls back to click and refreshes seat_url.
        behavior["direct_err"] = RuntimeError("Timed out waiting for seat layout DOM")
        behavior["click_url"] = refreshed_url
        res3 = asyncio.run(run_palazzo_seat_sweep(cfg, db_path=db, once=True))
        assert res3.success is True
        assert res3.shows_scanned == 1
        assert calls["direct"] == [cached_url, cached_url]
        assert calls["click"] == 2
        with SeatTimelineStore(db) as store:
            assert store.get_show_meta(sk)["seat_url"] == refreshed_url

        # Sweep 4: CAPTCHA during click fallback immediately pauses and alerts human.
        behavior["click_err"] = _CaptchaBlockError("Cloudflare / Turnstile verification detected", "https://www.district.in/")
        res4 = asyncio.run(run_palazzo_seat_sweep(cfg, db_path=db, once=True))
        assert res4.success is False
        assert res4.status == "CAPTCHA_PAUSE"
        assert len(ntfy_sent) == 1
        assert "CAPTCHA" in ntfy_sent[0].headers["Title"]


class TestResumeStatePauseGapsAndFormatting:
    def test_short_formatting_and_ist_timestamp_no_year(self) -> None:
        from datetime import datetime
        from src.seat_timeline import (
            IST,
            format_ist_ms,
            format_short_show_date,
            format_short_show_time,
            format_seat_timeline_summary,
        )

        assert format_short_show_date("2026-12-23") == "23 Dec"
        assert format_short_show_date("invalid") == "invalid"
        assert format_short_show_time("19:45") == "7:45 PM"
        assert format_short_show_time("07:45 PM") == "7:45 PM"
        assert format_short_show_time("00:15") == "12:15 AM"

        ms = int(datetime(2026, 12, 20, 17, 30, 3, tzinfo=IST).timestamp() * 1000)
        assert format_ist_ms(ms) == "20 Dec, 5:30:03 PM"

        with SeatTimelineStore(":memory:") as store:
            sk = build_show_key("Dune 3", "PVR Palazzo", "2026-12-23", "19:45", "IMAX 2D")
            store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-23", show_time="19:45",
                raw_seats=[_make_seat("H1", "H", 1, state=STATE_OPEN)],
                captured_at_ms=ms,
            )
            summary = format_seat_timeline_summary(store)
            assert "23 Dec 7:45 PM" in summary
            assert "2026-12-23" not in summary

    def test_resume_state_pause_gap_labels_and_smart_cooldown_sleep(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from src import seat_timeline
        from src.seat_timeline import PAUSE_GAP_THRESHOLD_MS

        db = tmp_path / "resume_v29.db"
        t0 = 1_797_700_000_000  # ~2026-12-19
        sk = build_show_key("Dune 3", "PVR Palazzo", "2026-12-23", "19:45", "IMAX 2D")
        with SeatTimelineStore(db) as store:
            empty_rs = store.get_resume_state(now_ms=t0)
            assert empty_rs["show_count"] == 0
            assert empty_rs["last_activity_ms"] is None
            assert empty_rs["paused_ms"] is None
            assert empty_rs["next_due_in_ms"] is None

            store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-23", show_time="19:45",
                raw_seats=[_make_seat("H1", "H", 1, state=STATE_OPEN)],
                captured_at_ms=t0,
            )
            # Second frame 90m later triggers Paused 1h 30m label.
            t1 = t0 + 90 * 60_000
            store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-23", show_time="19:45",
                raw_seats=[_make_seat("H1", "H", 1, state=STATE_BOOKED)],
                captured_at_ms=t1,
            )
            payload = store.export_report_payload(selected_show_key=sk)
            frames = payload["shows"][0]["frames"]
            assert frames[0]["gapFromPrevMs"] == 0
            assert frames[0]["pausedGapLabel"] == ""
            assert frames[1]["gapFromPrevMs"] == 90 * 60_000
            assert frames[1]["pausedGapLabel"] == "Paused 1h 30m"

            rs = store.get_resume_state(now_ms=t1 + 60_000)
            assert rs["show_count"] == 1
            assert rs["last_activity_ms"] == t1
            assert rs["paused_ms"] == 60_000
            assert rs["next_due_in_ms"] is not None and rs["next_due_in_ms"] > 0

        # Verify smart cooldown sleep + RESUME sweep_runs entry when paused >= 45m.
        sleep_calls: list[float] = []
        now_box = {"ms": t1 + PAUSE_GAP_THRESHOLD_MS + 10_000}

        class _FakeCtx:
            async def close(self) -> None:
                pass

        class _FakePW:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *_a):
                return False

        async def _fake_launch(_p, _cfg):
            return _FakeCtx()

        async def _fake_page(_ctx, _cfg):
            return object()

        async def _fake_discover(_page, _cfg):
            return "https://www.district.in/movies/dune-3-MV207332"

        async def _fake_collect(_page, _cfg, _url):
            return 1, [{"show_key": sk, "theatre_name": "PVR Palazzo", "movie_name": "Dune 3",
                        "format_label": "IMAX 2D", "show_date": "2026-12-23", "show_time": "19:45",
                        "seat_url": "", "is_available": "1"}]

        async def _fake_sleep(secs: float) -> None:
            sleep_calls.append(secs)
            raise asyncio.CancelledError()

        monkeypatch.setattr(seat_timeline, "_now_ms", lambda: now_box["ms"])
        monkeypatch.setattr(seat_timeline, "async_playwright", lambda: _FakePW())
        monkeypatch.setattr(seat_timeline, "_launch_firefox_context", _fake_launch)
        monkeypatch.setattr(seat_timeline, "_get_primary_page", _fake_page)
        monkeypatch.setattr(seat_timeline, "_discover_movie_url", _fake_discover)
        monkeypatch.setattr(seat_timeline, "_collect_palazzo_show_links", _fake_collect)
        monkeypatch.setattr(seat_timeline, "filter_and_prioritize_palazzo_shows", lambda *_a, **_k: [])
        monkeypatch.setattr(
            seat_timeline,
            "compute_triangular_jitter_seconds",
            lambda lo, _hi, **_k: 5.0 if lo < 100.0 else 900.0,
        )
        monkeypatch.setattr(seat_timeline.asyncio, "sleep", _fake_sleep)
        # Put show just 90s away from being due so smart sleep picks ~95s instead of 900s!
        with SeatTimelineStore(db) as store:
            store.get_resume_state = lambda now_ms=None, **_k: {
                "show_count": 1, "last_activity_ms": t1,
                "paused_ms": PAUSE_GAP_THRESHOLD_MS + 10_000, "next_due_in_ms": 90_000,
            }
            orig_cls = seat_timeline.SeatTimelineStore

        # Run via monkeypatched get_resume_state on class
        monkeypatch.setattr(
            seat_timeline.SeatTimelineStore,
            "get_resume_state",
            lambda self, now_ms=None, **_k: {
                "show_count": 1, "last_activity_ms": t1,
                "paused_ms": PAUSE_GAP_THRESHOLD_MS + 10_000, "next_due_in_ms": 90_000,
            },
        )
        cfg = load_config("config.prod.json", headless_override=True)
        cfg.browser.profile_dir = str(tmp_path / "ff")
        cfg.safety.save_screenshots = False
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run_palazzo_seat_sweep(cfg, db_path=db, once=False))

        assert len(sleep_calls) == 1
        assert sleep_calls[0] == pytest.approx(95.0, abs=0.5)
        with orig_cls(db) as store:
            row = store._conn.execute(
                "SELECT status, note FROM sweep_runs WHERE status = 'RESUME' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            assert row is not None
            assert "Resumed after" in row["note"]

    def test_deduped_unchanged_show_uses_last_seen_ms_to_prevent_starvation(self) -> None:
        t0 = 1_797_700_000_000
        sk_a = build_show_key("Dune 3", "PVR Palazzo", "2026-12-22", "13:05", "IMAX 2D")
        sk_b = build_show_key("Dune 3", "PVR Palazzo", "2026-12-22", "16:30", "IMAX 2D")
        seats = [_make_seat("H1", "H", 1, state=STATE_OPEN)]
        show_a = {"show_key": sk_a, "theatre_name": "PVR Palazzo", "show_date": "2026-12-22", "show_time": "13:05"}
        show_b = {"show_key": sk_b, "theatre_name": "PVR Palazzo", "show_date": "2026-12-22", "show_time": "16:30"}

        with SeatTimelineStore(":memory:") as store:
            store.record_snapshot(
                show_key=sk_a, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-22", show_time="13:05",
                raw_seats=seats, captured_at_ms=t0,
            )
            store.record_snapshot(
                show_key=sk_b, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-22", show_time="16:30",
                raw_seats=seats, captured_at_ms=t0 + 60_000,
            )
            # Re-sweep show A 2h later with UNCHANGED seats (deduplicated -> keyframe stays at t0, last_seen_ms advances to t0+2h).
            dedup_ts = t0 + 2 * 3600_000
            ing = store.record_snapshot(
                show_key=sk_a, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-22", show_time="13:05",
                raw_seats=seats, captured_at_ms=dedup_ts,
            )
            assert ing.deduplicated is True

            # 5 minutes after dedup sweep: show A MUST NOT be due again, and show B MUST come first.
            due = filter_and_prioritize_palazzo_shows([show_a, show_b], store, now_ms=dedup_ts + 5 * 60_000)
            assert [s["show_key"] for s in due] == [sk_b]

            rs = store.get_resume_state(now_ms=dedup_ts + 5 * 60_000)
            assert rs["next_due_in_ms"] == 0  # show B is overdue right now


class TestArchiveSplitAndTargetAlerts:
    def test_is_show_past_and_mark_past_shows_preserves_archive(self, tmp_path: Path) -> None:
        from datetime import datetime
        from src.pattern_tracker import IST

        def _ist_ms(y: int, mo: int, d: int, h: int, mn: int) -> int:
            return int(datetime(y, mo, d, h, mn, tzinfo=IST).timestamp() * 1000)

        # 2026-12-20 13:05 IST -> past grace boundary at 13:35 IST
        before_start = _ist_ms(2026, 12, 20, 12, 50)
        within_grace = _ist_ms(2026, 12, 20, 13, 34)
        at_grace = _ist_ms(2026, 12, 20, 13, 35)
        after_grace = _ist_ms(2026, 12, 20, 14, 0)

        assert PAST_GRACE_MS == 30 * 60_000
        assert is_show_past("2026-12-20", "13:05", before_start) is False
        assert is_show_past("2026-12-20", "1:05 PM", within_grace) is False
        assert is_show_past("2026-12-20", "13:05", at_grace) is True
        assert is_show_past("2026-12-20", "01:05 PM", after_grace) is True
        assert is_show_past("bad-date", "13:05", after_grace) is False
        assert is_show_past("2026-12-20", "bad-time", after_grace) is False

        db = tmp_path / "archive.db"
        sk_past = build_show_key("Dune 3", "PVR Palazzo", "2026-12-20", "13:05", "IMAX 2D")
        sk_live = build_show_key("Dune 3", "PVR Palazzo", "2026-12-27", "13:05", "IMAX 2D")
        seats = [_make_seat("H1", "H", 1, state=STATE_OPEN)]

        with SeatTimelineStore(db) as store:
            store.record_snapshot(
                show_key=sk_past, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-20", show_time="01:05 PM",
                raw_seats=seats, captured_at_ms=before_start,
            )
            store.record_snapshot(
                show_key=sk_live, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-27", show_time="01:05 PM",
                raw_seats=seats, captured_at_ms=before_start,
            )

            flipped = store.mark_past_shows(after_grace)
            assert flipped == 1
            assert store.mark_past_shows(after_grace) == 0  # idempotent

            # Past show stays archived with keyframes intact.
            assert store.get_show_meta(sk_past)["status"] == "PAST"
            assert store.get_latest_keyframe_time(sk_past) == before_start
            assert store.get_show_meta(sk_live)["status"] == "OPEN"

            # Skipped by filter_and_prioritize_palazzo_shows (even for unseen past show).
            candidates = [
                {"show_key": sk_past, "theatre_name": "PVR Palazzo", "show_date": "2026-12-20", "show_time": "01:05 PM"},
                {"show_key": "unseen-past", "theatre_name": "PVR Palazzo", "show_date": "2026-12-19", "show_time": "09:40 AM"},
                {"show_key": sk_live, "theatre_name": "PVR Palazzo", "show_date": "2026-12-27", "show_time": "01:05 PM"},
            ]
            due = filter_and_prioritize_palazzo_shows(candidates, store, now_ms=after_grace)
            assert [s["show_key"] for s in due] == [sk_live]

            # Skipped by get_resume_state().
            rs = store.get_resume_state(now_ms=after_grace)
            assert rs["show_count"] == 2
            assert rs["next_due_in_ms"] is not None

            # Export payload tags is_past accurately and defaults selected_show_key to first live show.
            payload = store.export_report_payload(now_ms=after_grace)
            by_key = {s["show_key"]: s for s in payload["shows"]}
            assert by_key[sk_past]["is_past"] is True
            assert by_key[sk_live]["is_past"] is False
            assert payload["selected_show_key"] == sk_live

            out_html = tmp_path / "archive_report.html"
            generate_timeline_html(db, out_html, store=store)
            html_text = out_html.read_text(encoding="utf-8")
            assert 'id="tab-live"' in html_text
            assert 'id="tab-past"' in html_text
            assert "Past Archive" in html_text

    def test_target_only_alert_filter_suppresses_non_target_and_allows_match(self, tmp_path: Path) -> None:
        assert matches_alert_target("2026-12-27", "13:05", alert_show_date="2026-12-27", alert_show_time="13:05") is True
        assert matches_alert_target("2026-12-27", "1:05 PM", alert_show_date="2026-12-27", alert_show_time="13:05") is True
        assert matches_alert_target("2026-12-27", "13:05", alert_show_date="2026-12-27", alert_show_time="1:05 PM") is True
        assert matches_alert_target("2026-12-26", "13:05", alert_show_date="2026-12-27", alert_show_time="13:05") is False
        assert matches_alert_target("2026-12-27", "16:30", alert_show_date="2026-12-27", alert_show_time="13:05") is False
        assert matches_alert_target("2026-12-27", "invalid", alert_show_date="2026-12-27", alert_show_time="13:05") is False
        assert matches_alert_target("2026-12-26", "16:30") is True

        db = tmp_path / "target_alert.db"
        t0 = 1_797_700_000_000
        sk_other = build_show_key("Dune 3", "PVR Palazzo", "2026-12-26", "13:05", "IMAX 2D")
        sk_target = build_show_key("Dune 3", "PVR Palazzo", "2026-12-27", "13:05", "IMAX 2D")

        with SeatTimelineStore(db) as store:
            # Create booked baseline then reopen H12 on both shows.
            for sk, sd, st in [(sk_other, "2026-12-26", "01:05 PM"), (sk_target, "2026-12-27", "01:05 PM")]:
                store.record_snapshot(
                    show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                    format_label="IMAX 2D", show_date=sd, show_time=st,
                    raw_seats=[_make_seat("H12", "H", 12, state=STATE_BOOKED)],
                    captured_at_ms=t0,
                )
                store.record_snapshot(
                    show_key=sk, theatre_name="PVR Palazzo", movie_name="Dune 3",
                    format_label="IMAX 2D", show_date=sd, show_time=st,
                    raw_seats=[_make_seat("H12", "H", 12, state=STATE_OPEN)],
                    captured_at_ms=t0 + 60_000,
                )

            non_target_payload = build_timeline_relay_payload(
                store, sk_other, alert_show_date="2026-12-27", alert_show_time="13:05"
            )
            assert non_target_payload["prime_reopened_seats"] == []
            assert all("prime_reopened_seats" not in ev for ev in non_target_payload["events"])
            assert non_target_payload["open_count"] == 1

            target_payload = build_timeline_relay_payload(
                store, sk_target, alert_show_date="2026-12-27", alert_show_time="13:05"
            )
            assert target_payload["prime_reopened_seats"] == ["H12"]
            assert any(ev.get("prime_reopened_seats") == ["H12"] for ev in target_payload["events"])


class TestEdfAndAggressiveTargetCadence:
    def test_hourly_budget_and_two_tier_under_24h_cadence(self) -> None:
        assert MAX_SEAT_FETCHES_PER_HOUR == 36
        now_ms = 1_798_000_000_000
        under_24h = now_ms + 6 * 3600_000
        exact_24h = now_ms + 24 * 3600_000
        mid_48h = now_ms + 48 * 3600_000
        far_120h = now_ms + 120 * 3600_000

        # Target show <24h -> 2-4m even when SOLD_OUT.
        assert compute_show_recheck_interval_seconds(under_24h, now_ms, status="OPEN", is_target=True) == (120.0, 240.0)
        assert compute_show_recheck_interval_seconds(under_24h, now_ms, status="SOLD_OUT", is_target=True) == (120.0, 240.0)
        assert compute_show_recheck_interval_seconds(exact_24h, now_ms, status="SOLD_OUT", is_target=True) == (120.0, 240.0)

        # Non-target <24h: OPEN -> 6-10m, SOLD_OUT -> 60-120m.
        assert compute_show_recheck_interval_seconds(under_24h, now_ms, status="OPEN", is_target=False) == (360.0, 600.0)
        assert compute_show_recheck_interval_seconds(under_24h, now_ms, status="SOLD_OUT", is_target=False) == (3600.0, 7200.0)

        # Existing >24h tiers remain unchanged.
        assert compute_show_recheck_interval_seconds(mid_48h, now_ms, status="OPEN", is_target=False) == (1500.0, 2700.0)
        assert compute_show_recheck_interval_seconds(far_120h, now_ms, status="OPEN", is_target=False) == (3600.0, 7200.0)
        assert compute_show_recheck_interval_seconds(mid_48h, now_ms, status="SOLD_OUT", is_target=True) == (3600.0, 7200.0)

    def test_filter_prioritizes_due_target_show_ahead_of_older_non_targets(self) -> None:
        from datetime import datetime
        from src.pattern_tracker import IST

        now_ms = int(datetime(2026, 12, 27, 7, 0, tzinfo=IST).timestamp() * 1000)
        sk_other_old = build_show_key("Dune 3", "PVR Palazzo", "2026-12-27", "09:40", "IMAX 2D")
        sk_other_unseen = build_show_key("Dune 3", "PVR Palazzo", "2026-12-27", "16:30", "IMAX 2D")
        sk_target = build_show_key("Dune 3", "PVR Palazzo", "2026-12-27", "13:05", "IMAX 2D")
        seats = [_make_seat("H1", "H", 1, state=STATE_BOOKED)]

        with SeatTimelineStore(":memory:") as store:
            # Non-target scanned 3 hours ago (older).
            store.record_snapshot(
                show_key=sk_other_old, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-27", show_time="09:40 AM",
                raw_seats=seats, captured_at_ms=now_ms - 3 * 3600_000,
            )
            # Target SOLD_OUT show scanned just 3 minutes ago (due under 2-4m target tier!).
            store.record_snapshot(
                show_key=sk_target, theatre_name="PVR Palazzo", movie_name="Dune 3",
                format_label="IMAX 2D", show_date="2026-12-27", show_time="01:05 PM",
                raw_seats=seats, captured_at_ms=now_ms - 180_000,
            )
            candidates = [
                {"show_key": sk_other_old, "theatre_name": "PVR Palazzo", "show_date": "2026-12-27", "show_time": "09:40 AM", "is_available": "1"},
                {"show_key": sk_other_unseen, "theatre_name": "PVR Palazzo", "show_date": "2026-12-27", "show_time": "04:30 PM", "is_available": "1"},
                {"show_key": sk_target, "theatre_name": "PVR Palazzo", "show_date": "2026-12-27", "show_time": "01:05 PM", "is_available": "0"},
            ]
            due = filter_and_prioritize_palazzo_shows(
                candidates,
                store,
                now_ms=now_ms,
                alert_show_date="2026-12-27",
                alert_show_time="13:05",
            )
            assert [s["show_key"] for s in due] == [sk_target, sk_other_unseen, sk_other_old]

    def test_run_palazzo_seat_sweep_uses_edf_sleep_after_scanning_target_under_24h(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from datetime import datetime
        from src import seat_timeline
        from src.pattern_tracker import IST

        now_ms = int(datetime(2026, 12, 27, 7, 0, tzinfo=IST).timestamp() * 1000)  # ~6h before 13:05 IST
        db = tmp_path / "edf_sweep.db"
        sk_target = build_show_key("Dune 3", "PVR Palazzo", "2026-12-27", "13:05", "IMAX 2D")
        target_url = "https://www.district.in/movies/dune-3-seat-target"
        sleep_calls: list[float] = []

        class _FakeCtx:
            async def close(self) -> None:
                pass

        class _FakePW:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

        async def _fake_launch(_p, _cfg):
            return _FakeCtx()

        async def _fake_page(_ctx, _cfg):
            return type("P", (), {"url": target_url})()

        async def _fake_discover(_page, _cfg):
            return "https://www.district.in/movies/dune-3-MV207332"

        async def _fake_collect(_page, _cfg, _url):
            return 1, [
                {
                    "show_key": sk_target,
                    "theatre_name": "PVR Palazzo",
                    "movie_name": "Dune 3",
                    "format_label": "IMAX 2D",
                    "show_date": "2026-12-27",
                    "show_time": "01:05 PM",
                    "seat_url": target_url,
                    "is_available": "1",
                }
            ]

        async def _fake_read_seat_map(_page, _url):
            return ([_make_seat("H12", "H", 12, state=STATE_OPEN)], "top")

        async def _fake_sleep(secs: float) -> None:
            sleep_calls.append(secs)
            raise asyncio.CancelledError()

        monkeypatch.setattr(seat_timeline, "_now_ms", lambda: now_ms)
        monkeypatch.setattr(seat_timeline, "async_playwright", lambda: _FakePW())
        monkeypatch.setattr(seat_timeline, "_launch_firefox_context", _fake_launch)
        monkeypatch.setattr(seat_timeline, "_get_primary_page", _fake_page)
        monkeypatch.setattr(seat_timeline, "_discover_movie_url", _fake_discover)
        monkeypatch.setattr(seat_timeline, "_collect_palazzo_show_links", _fake_collect)
        monkeypatch.setattr(seat_timeline, "_read_seat_map_readonly", _fake_read_seat_map)
        monkeypatch.setattr(
            seat_timeline,
            "compute_triangular_jitter_seconds",
            lambda lo, _hi, **_k: 12.0 if lo < 100.0 else 750.0,
        )
        monkeypatch.setattr(seat_timeline.asyncio, "sleep", _fake_sleep)

        cfg = load_config("config.prod.json", headless_override=True)
        cfg.browser.profile_dir = str(tmp_path / "ff")
        cfg.safety.save_screenshots = False

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                run_palazzo_seat_sweep(
                    cfg,
                    db_path=db,
                    once=False,
                    alert_show_date="2026-12-27",
                    alert_show_time="13:05",
                )
            )

        assert len(sleep_calls) == 1
        # Target <24h cadence is 120s min + 12s jitter = 132s (well below 270s and 600-900s).
        assert sleep_calls[0] == pytest.approx(132.0, abs=0.5)
        assert sleep_calls[0] < 270.0
