"""Tests for IMAX release pattern summarization, diffing, prediction, markdown export, and CLI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from src.config import NotificationConfig, load_config
from src.matcher import ShowtimeCandidate
from src.pattern_tracker import (
    ReleaseEvent,
    analyze_booking_velocity,
    build_pattern_drop_payload,
    diff_snapshots,
    extract_iso_date_from_text_or_href,
    format_pattern_summary_markdown,
    predict_release_window,
    recommend_bot_settings,
    run_pattern_tracker,
    summarize_page_snapshot,
)
import track_pattern


class TestDateParsingAndSnapshotSummary:
    def test_extracts_iso_date_from_href_and_rollover_labels(self) -> None:
        from datetime import date

        ref = date(2026, 12, 14)
        assert (
            extract_iso_date_from_text_or_href(
                "16 Wed",
                "/movies/dune?frmtid=abc&fromdate=2026-12-16",
                reference_date=ref,
            )
            == "2026-12-16"
        )
        assert extract_iso_date_from_text_or_href("Sun 27 Dec", reference_date=ref) == "2026-12-27"
        assert extract_iso_date_from_text_or_href("21 Mon", reference_date=ref) == "2026-12-21"
        assert extract_iso_date_from_text_or_href("02 Jan", reference_date=date(2026, 12, 28)) == "2027-01-02"

    def test_summarize_page_snapshot_records_palazzo_and_chennai_comparison(self) -> None:
        dates = [
            {"text": "20 Sun", "href": "/movies/dune?fromdate=2026-12-20", "is_active": True},
            {"text": "21 Mon", "href": "/movies/dune?fromdate=2026-12-21", "is_active": False},
            {"text": "22 Tue", "href": "/movies/dune?fromdate=2026-12-22", "is_active": False},
        ]
        sessions_by_date = {
            "20 Sun": [
                {
                    "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                    "time_text": "01:05 PM",
                    "format_text": "IMAX IMAX 2D",
                    "is_available": True,
                },
                {
                    "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                    "time_text": "09:40 AM",
                    "format_text": "IMAX 2D",
                    "is_available": True,
                },
                {
                    "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                    "time_text": "04:30 PM",
                    "format_text": "IMAX 2D",
                    "status_text": "Sold Out",
                    "is_available": False,
                },
                {
                    "theatre_name": "INOX Phoenix Market City, Velachery, Chennai",
                    "time_text": "07:25 PM",
                    "format_text": "IMAX 2D",
                    "is_available": True,
                },
                {
                    "theatre_name": "PVR VR Mall, Anna Nagar, Chennai",
                    "time_text": "07:40 PM",
                    "format_text": "PXL",
                    "is_available": True,
                },
            ],
            "21 Mon": [
                ShowtimeCandidate(
                    time_text="07:25 PM",
                    format_text="IMAX 2D",
                    theatre_name="INOX Phoenix Market City, Velachery, Chennai",
                    is_available=True,
                ),
                ShowtimeCandidate(
                    time_text="01:05 PM",
                    format_text="4DX",
                    theatre_name="PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                    is_available=True,
                ),
            ],
            "22 Tue": [
                {
                    "theatre_name": "Vettri Theatres RGB Laser, Chrompet, Chennai",
                    "time_text": "07:00 PM",
                    "format_text": "2D",
                    "is_available": True,
                },
            ],
        }

        snap = summarize_page_snapshot(
            dates,
            sessions_by_date,
            "2026-12-14T18:07:42Z",  # 23:37 IST
            movie_title="Dune: Part Three",
        )

        assert snap["local_date"] == "2026-12-14"
        assert snap["local_time_hhmm"] == "23:37"
        assert snap["open_dates"] == ["20 Sun", "21 Mon", "22 Tue"]
        assert snap["open_iso_dates"] == ["2026-12-20", "2026-12-21", "2026-12-22"]
        assert snap["total_theatres"] == 4
        assert snap["imax_2d_open"] is True
        assert snap["palazzo_imax_open"] is True
        assert snap["palazzo_showtimes_by_date"]["20 Sun"] == ["09:40 AM", "01:05 PM"]
        assert snap["palazzo_showtimes_by_date"]["21 Mon"] == []
        assert snap["palazzo_showtimes_by_date"]["22 Tue"] == []

        day_20, day_21, day_22 = snap["dates"]
        assert day_20["palazzo_imax_open"] is True
        assert day_20["palazzo_all_formats"] == ["IMAX 2D"]
        assert day_20["palazzo_available_count"] == 2
        assert day_20["palazzo_total_count"] == 3
        assert day_20["imax_available_count"] == 3
        assert day_20["imax_total_count"] == 4
        assert day_20["other_imax_theatres"] == ["INOX Phoenix Market City, Velachery, Chennai"]
        assert day_21["imax_2d_open"] is True
        assert day_21["imax_available_count"] == 1
        assert day_21["imax_total_count"] == 1
        assert day_21["palazzo_open"] is True
        assert day_21["palazzo_imax_open"] is False
        assert day_21["palazzo_available_count"] == 0
        assert day_21["palazzo_total_count"] == 0
        assert day_22["imax_2d_open"] is False
        assert day_22["palazzo_imax_open"] is False
        assert snap["palazzo_available_count"] == 2
        assert snap["palazzo_total_count"] == 3
        assert snap["imax_available_count"] == 4
        assert snap["imax_total_count"] == 5


class TestSnapshotDiffing:
    def test_baseline_diff_returns_empty_and_detects_new_date_and_palazzo_drops(self) -> None:
        base_dates = [
            {"text": "20 Sun", "href": "/movies/dune?fromdate=2026-12-20"},
            {"text": "21 Mon", "href": "/movies/dune?fromdate=2026-12-21"},
        ]
        snap1 = summarize_page_snapshot(
            base_dates,
            {
                "20 Sun": [
                    {
                        "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                        "time_text": "01:05 PM",
                        "format_text": "IMAX 2D",
                    }
                ],
                "21 Mon": [
                    {
                        "theatre_name": "Vettri Theatres, Chrompet",
                        "time_text": "07:00 PM",
                        "format_text": "2D",
                    }
                ],
            },
            "2026-12-14T22:00:00+05:30",
        )

        # Very first baseline snapshot yields 0 drop events
        assert diff_snapshots(None, snap1, "2026-12-14T22:00:00+05:30") == []
        # Identical subsequent poll yields 0 drop events
        assert diff_snapshots(snap1, snap1, "2026-12-14T22:06:00+05:30") == []

        # Poll 2: 21 Mon opens Palazzo IMAX 2D, and 22 Tue opens for non-IMAX only
        snap2 = summarize_page_snapshot(
            [
                *base_dates,
                {"text": "22 Tue", "href": "/movies/dune?fromdate=2026-12-22"},
            ],
            {
                "20 Sun": [
                    {
                        "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                        "time_text": "01:05 PM",
                        "format_text": "IMAX 2D",
                    }
                ],
                "21 Mon": [
                    {
                        "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                        "time_text": "09:40 AM",
                        "format_text": "IMAX 2D",
                    },
                    {
                        "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                        "time_text": "01:05 PM",
                        "format_text": "IMAX 2D",
                    },
                ],
                "22 Tue": [
                    {
                        "theatre_name": "Vettri Theatres, Chrompet",
                        "time_text": "07:00 PM",
                        "format_text": "2D",
                    }
                ],
            },
            "2026-12-15T10:15:00+05:30",
        )
        events2 = diff_snapshots(snap1, snap2, "2026-12-15T10:15:00+05:30")
        assert [(e.event_type, e.date_label, e.local_time_hhmm, e.lead_days) for e in events2] == [
            ("PALAZZO_IMAX_OPENED", "21 Mon", "10:15", 6),
            ("NEW_DATE", "22 Tue", "10:15", 7),
        ]
        assert events2[0].palazzo_showtimes == ("09:40 AM", "01:05 PM")

        # Poll 3: 23 Wed opens brand new WITH Palazzo IMAX 2D immediately
        snap3 = summarize_page_snapshot(
            [
                *base_dates,
                {"text": "22 Tue", "href": "/movies/dune?fromdate=2026-12-22"},
                {"text": "23 Wed", "href": "/movies/dune?fromdate=2026-12-23"},
            ],
            {
                "20 Sun": [],
                "21 Mon": [
                    {
                        "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                        "time_text": "01:05 PM",
                        "format_text": "IMAX 2D",
                    }
                ],
                "22 Tue": [],
                "23 Wed": [
                    {
                        "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                        "time_text": "01:05 PM",
                        "format_text": "IMAX 2D",
                    }
                ],
            },
            "2026-12-16T11:05:00+05:30",
        )
        events3 = diff_snapshots(snap2, snap3, "2026-12-16T11:05:00+05:30")
        assert [(e.event_type, e.date_label, e.local_time_hhmm, e.lead_days) for e in events3] == [
            ("NEW_DATE", "23 Wed", "11:05", 7),
            ("PALAZZO_IMAX_OPENED", "23 Wed", "11:05", 7),
        ]


class TestReleaseWindowPrediction:
    def test_zero_events_returns_collecting_baseline_message(self) -> None:
        pred = predict_release_window([], target_date="2026-12-27")
        assert pred["has_prediction"] is False
        assert pred["status"] == "collecting_baseline"
        assert pred["sample_count"] == 0
        assert pred["message"] == "Collecting baseline — no new drop observed yet"

    def test_single_palazzo_event_prediction(self) -> None:
        ev = ReleaseEvent(
            event_type="PALAZZO_IMAX_OPENED",
            date_label="21 Mon",
            date_iso="2026-12-21",
            observed_at_iso="2026-12-14T10:15:00+05:30",
            local_time_hhmm="10:15",
            lead_days=7,
        )
        pred = predict_release_window([ev], target_date="2026-12-27")
        assert pred["has_prediction"] is True
        assert pred["source_event_type"] == "PALAZZO_IMAX_OPENED"
        assert pred["earliest_time_hhmm"] == "10:15"
        assert pred["latest_time_hhmm"] == "10:15"
        assert pred["median_time_hhmm"] == "10:15"
        assert pred["time_window_start_hhmm"] == "09:45"
        assert pred["time_window_end_hhmm"] == "10:45"
        assert pred["min_lead_days"] == 7
        assert pred["max_lead_days"] == 7
        assert pred["predicted_open_start_date"] == "2026-12-20"
        assert pred["predicted_open_end_date"] == "2026-12-20"

    def test_multiple_events_and_new_date_fallback(self) -> None:
        new_date_only = [
            ReleaseEvent(
                event_type="NEW_DATE",
                date_label="22 Tue",
                date_iso="2026-12-22",
                observed_at_iso="2026-12-15T09:30:00+05:30",
                local_time_hhmm="09:30",
                lead_days=7,
            )
        ]
        fallback_pred = predict_release_window(new_date_only, target_date="2026-12-27")
        assert fallback_pred["source_event_type"] == "NEW_DATE"
        assert "fallback" in fallback_pred["message"]

        mixed_events = [
            *new_date_only,
            ReleaseEvent(
                event_type="PALAZZO_IMAX_OPENED",
                date_label="21 Mon",
                date_iso="2026-12-21",
                observed_at_iso="2026-12-15T10:00:00+05:30",
                local_time_hhmm="10:00",
                lead_days=6,
            ),
            ReleaseEvent(
                event_type="PALAZZO_IMAX_OPENED",
                date_label="22 Tue",
                date_iso="2026-12-22",
                observed_at_iso="2026-12-15T10:00:00+05:30",
                local_time_hhmm="10:00",
                lead_days=7,
            ),
            ReleaseEvent(
                event_type="PALAZZO_IMAX_OPENED",
                date_label="23 Wed",
                date_iso="2026-12-23",
                observed_at_iso="2026-12-16T10:30:00+05:30",
                local_time_hhmm="10:30",
                lead_days=7,
            ),
            ReleaseEvent(
                event_type="PALAZZO_IMAX_OPENED",
                date_label="24 Thu",
                date_iso="2026-12-24",
                observed_at_iso="2026-12-16T11:00:00+05:30",
                local_time_hhmm="11:00",
                lead_days=8,
            ),
        ]
        pred = predict_release_window(mixed_events, target_date="2026-12-27")
        assert pred["source_event_type"] == "PALAZZO_IMAX_OPENED"
        assert pred["sample_count"] == 4
        assert pred["drop_batch_count"] == 3
        assert pred["earliest_time_hhmm"] == "10:00"
        assert pred["latest_time_hhmm"] == "11:00"
        assert pred["median_time_hhmm"] == "10:30"
        assert pred["time_window_start_hhmm"] == "09:30"
        assert pred["time_window_end_hhmm"] == "11:30"
        assert pred["min_lead_days"] == 6
        assert pred["max_lead_days"] == 8
        assert pred["median_lead_days"] == 7
        assert pred["predicted_open_start_date"] == "2026-12-19"
        assert pred["predicted_open_end_date"] == "2026-12-21"
        assert pred["predicted_open_median_date"] == "2026-12-20"


class TestVelocityAndRecommendations:
    def _make_palazzo_snap(self, observed_iso: str, *, avail: int, total: int) -> dict:
        sessions = []
        for i in range(total):
            is_avail = i < avail
            sessions.append(
                {
                    "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                    "time_text": f"0{i + 1}:00 PM" if i < 9 else "10:00 PM",
                    "format_text": "IMAX 2D",
                    "status_text": "Available" if is_avail else "Sold Out",
                    "is_available": is_avail,
                }
            )
        return summarize_page_snapshot(
            [{"text": "21 Mon", "href": "/movies/dune?fromdate=2026-12-21"}],
            {"21 Mon": sessions},
            observed_iso,
        )

    def test_booking_velocity_tiers_and_fill_metrics(self) -> None:
        # Single baseline snapshot with full availability -> LOW
        s0 = self._make_palazzo_snap("2026-12-15T10:00:00+05:30", avail=5, total=5)
        vel_low = analyze_booking_velocity([s0])
        assert vel_low["demand_tier"] == "LOW"
        assert vel_low["latest_palazzo_available"] == 5
        assert vel_low["latest_palazzo_total"] == 5
        assert vel_low["slots_filled_per_hour"] is None

        # 2 hours later, 1 of 5 sold out (0.5 slots/hr, 20% filled) -> MODERATE
        s_mod = self._make_palazzo_snap("2026-12-15T12:00:00+05:30", avail=4, total=5)
        vel_mod = analyze_booking_velocity([s0, s_mod])
        assert vel_mod["demand_tier"] == "MODERATE"
        assert vel_mod["slots_filled_per_hour"] == pytest.approx(0.5)
        assert vel_mod["minutes_to_50pct_full"] is None

        # 60 minutes later, 3 of 5 sold out (3.0 slots/hr, 60 min to 50% full) -> FAST
        s_fast = self._make_palazzo_snap("2026-12-15T11:00:00+05:30", avail=2, total=5)
        vel_fast = analyze_booking_velocity([s0, s_fast])
        assert vel_fast["demand_tier"] == "FAST"
        assert vel_fast["slots_filled_per_hour"] == pytest.approx(3.0)
        assert vel_fast["minutes_to_50pct_full"] == pytest.approx(60.0)

        # 15 minutes later, 4 of 5 sold out (16.0 slots/hr, 15 min to 50% full) -> HIGH_DEMAND
        s_hot = self._make_palazzo_snap("2026-12-15T10:15:00+05:30", avail=1, total=5)
        vel_hot = analyze_booking_velocity([s0, s_hot])
        assert vel_hot["demand_tier"] == "HIGH_DEMAND"
        assert vel_hot["slots_filled_per_hour"] == pytest.approx(16.0)
        assert vel_hot["minutes_to_50pct_full"] == pytest.approx(15.0)

    def test_recommend_bot_settings_for_baseline_fast_and_high_demand(self) -> None:
        baseline_pred = predict_release_window([], target_date="2026-12-27")
        rec_low = recommend_bot_settings(baseline_pred, {"demand_tier": "LOW"})
        assert rec_low["demand_tier"] == "LOW"
        assert rec_low["has_drop_window"] is False
        assert rec_low["normal_hours"]["jitterMin"] == 120
        assert rec_low["normal_hours"]["jitterMax"] == 240
        assert rec_low["timeWindowMinutes"] == 15
        assert rec_low["autoRebookOnExpire"] is True

        ev = ReleaseEvent(
            event_type="PALAZZO_IMAX_OPENED",
            date_label="21 Mon",
            date_iso="2026-12-21",
            observed_at_iso="2026-12-15T10:15:00+05:30",
            local_time_hhmm="10:15",
            lead_days=6,
        )
        pred = predict_release_window([ev], target_date="2026-12-27")

        rec_high = recommend_bot_settings(pred, {"demand_tier": "HIGH_DEMAND"})
        assert rec_high["demand_tier"] == "HIGH_DEMAND"
        assert rec_high["has_drop_window"] is True
        # [predicted_drop - 15m .. predicted_drop + 15m] -> 10:00..10:30
        assert rec_high["burst_window_start_hhmm"] == "10:00"
        assert rec_high["burst_window_end_hhmm"] == "10:30"
        assert rec_high["normal_hours"]["jitterMin"] == 45
        assert rec_high["normal_hours"]["jitterMax"] == 60
        assert rec_high["drop_window"]["jitterMin"] == 15
        assert rec_high["drop_window"]["jitterMax"] == 25
        assert rec_high["timeWindowMinutes"] == 30
        assert rec_high["autoRebookOnExpire"] is True
        assert rec_high["firefox_extension"]["jitterMinSeconds"] == 15
        assert rec_high["firefox_extension"]["jitterMaxSeconds"] == 25
        assert rec_high["python_bot"]["time_window_minutes_before"] == 30


class TestMarkdownAndCliIntegration:
    def test_format_pattern_summary_markdown_and_optional_write(self, tmp_path: Path) -> None:
        snap = summarize_page_snapshot(
            [{"text": "20 Sun", "href": "/movies/dune?fromdate=2026-12-20"}],
            {
                "20 Sun": [
                    {
                        "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                        "time_text": "01:05 PM",
                        "format_text": "IMAX 2D",
                    },
                    {
                        "theatre_name": "INOX Phoenix Market City, Velachery, Chennai",
                        "time_text": "07:25 PM",
                        "format_text": "IMAX 2D",
                    },
                ]
            },
            "2026-12-14T23:30:00+05:30",
            movie_title="Dune: Part Three",
        )
        baseline_pred = predict_release_window([], target_date="2026-12-27")
        md_baseline = format_pattern_summary_markdown(snap, [], baseline_pred)
        assert "Collecting baseline — no new drop observed yet" in md_baseline
        assert "PVR Palazzo IMAX 2D" in md_baseline
        assert "INOX Phoenix Market City, Velachery, Chennai" in md_baseline
        assert "01:05 PM" in md_baseline

        ev = ReleaseEvent(
            event_type="PALAZZO_IMAX_OPENED",
            date_label="21 Mon",
            date_iso="2026-12-21",
            observed_at_iso="2026-12-15T10:15:00+05:30",
            local_time_hhmm="10:15",
            lead_days=6,
            palazzo_showtimes=("09:40 AM", "01:05 PM"),
            total_theatres=6,
        )
        pred = predict_release_window([ev], target_date="2026-12-27")
        out_file = tmp_path / "release_pattern_summary.md"
        md_pred = format_pattern_summary_markdown(snap, [ev], pred, output_path=out_file)
        assert out_file.exists()
        assert out_file.read_text(encoding="utf-8") == md_pred
        assert "2026-12-21" in md_pred
        assert "09:45" in md_pred and "10:45" in md_pred
        assert "PALAZZO_IMAX_OPENED" in md_pred
        assert "Booking Velocity & Demand Tier" in md_pred
        assert "Recommended Bot & Firefox Extension Settings" in md_pred
        assert "10:00-10:30 IST" in md_pred
        assert "autoRebookOnExpire" in md_pred

    def test_gentle_drop_ntfy_payload_uses_default_priority_not_seat_locked(self) -> None:
        ncfg = NotificationConfig(ntfy_topic="test-pattern-topic")
        ev = ReleaseEvent(
            event_type="PALAZZO_IMAX_OPENED",
            date_label="21 Mon",
            date_iso="2026-12-21",
            observed_at_iso="2026-12-15T10:15:00+05:30",
            local_time_hhmm="10:15",
            lead_days=6,
            palazzo_showtimes=("01:05 PM",),
        )
        pred = predict_release_window([ev], target_date="2026-12-27")
        payload = build_pattern_drop_payload(
            ncfg,
            events=[ev],
            snapshot={"movie_title": "Dune: Part Three"},
            prediction=pred,
            target_date="2026-12-27",
            movie_url="https://www.district.in/movies/dune",
        )
        assert payload.headers["Priority"] == "default"
        assert "SEAT LOCKED" not in payload.headers["Title"]
        assert "Palazzo IMAX 2D Opened" in payload.headers["Title"]
        assert "01:05 PM" in payload.body

    def test_cli_summary_flag_prints_without_launching_browser(self, tmp_path: Path, capsys) -> None:
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        summary_file = logs_dir / "release_pattern_summary.md"
        summary_file.write_text("# IMAX Release Pattern Tracker — Summary\n\nMock report", encoding="utf-8")

        exit_code = track_pattern.main(
            [
                "--config",
                "config.prod.json",
                "--logs-dir",
                str(logs_dir),
                "--summary",
            ]
        )
        captured = capsys.readouterr()
        assert exit_code == 0
        assert "Mock report" in captured.out
        assert "Collecting baseline" in captured.out
        assert "Recommended Settings:" in captured.out
        assert "timeWindowMinutes=" in captured.out

    def test_cli_url_override_replaces_direct_movie_url(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        captured_urls: list[str | None] = []

        async def fake_run_tracker(cfg, **_kwargs):
            from src.pattern_tracker import PatternTrackerResult

            captured_urls.append(cfg.target.direct_movie_url)
            return PatternTrackerResult(
                success=True,
                reason="Mocked OK",
                polls_completed=1,
                latest_snapshot={
                    "movie_title": "Custom Movie",
                    "movie_url": cfg.target.direct_movie_url,
                    "local_date": "2026-12-14",
                    "local_time_hhmm": "23:45",
                    "open_dates": ["16 Wed"],
                    "total_theatres": 2,
                    "imax_2d_open": True,
                    "imax_2d_theatres": ["PVR Palazzo"],
                    "imax_available_count": 3,
                    "imax_total_count": 3,
                    "palazzo_imax_open": True,
                    "palazzo_available_count": 3,
                    "palazzo_total_count": 3,
                },
                prediction={"message": "Collecting baseline — no new drop observed yet"},
                velocity_stats={"demand_tier": "LOW"},
                recommendations={
                    "normal_hours": {"jitterMin": 120, "jitterMax": 240},
                    "drop_window": {"jitterMin": 45, "jitterMax": 60},
                    "timeWindowMinutes": 15,
                    "autoRebookOnExpire": True,
                },
                summary_path=str(tmp_path / "summary.md"),
            )

        monkeypatch.setattr(track_pattern, "run_pattern_tracker", fake_run_tracker)
        custom_url = "https://www.district.in/movies/interstellar-movie-tickets-in-chennai-MV999999"
        exit_code = track_pattern.main(
            [
                "--config",
                "config.prod.json",
                "--url",
                custom_url,
                "--logs-dir",
                str(tmp_path / "logs"),
                "--once",
                "--headless",
            ]
        )
        assert exit_code == 0
        assert captured_urls == [custom_url]

    def test_run_pattern_tracker_persists_jsonl_and_handles_captcha_backoff(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        cfg = load_config("config.prod.json", headless_override=True)
        cfg.browser.profile_dir = str(tmp_path / "ff")
        cfg.safety.save_screenshots = False
        logs_dir = tmp_path / "logs"

        class FakePage:
            def __init__(self) -> None:
                self.url = cfg.target.direct_movie_url or "https://www.district.in/movies/dune"

        class FakeContext:
            def __init__(self) -> None:
                self.pages = [FakePage()]

            async def close(self) -> None:
                pass

        class FakePlaywrightCM:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, *_args):
                pass

        # Seed baseline snapshot before second poll triggers a new Palazzo drop
        seed_snap = summarize_page_snapshot(
            [{"text": "20 Sun", "href": "/movies/dune?fromdate=2026-12-20"}],
            {
                "20 Sun": [
                    {
                        "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                        "time_text": "01:05 PM",
                        "format_text": "IMAX 2D",
                    }
                ]
            },
            "2026-12-14T22:00:00+05:30",
            movie_title="Dune: Part Three",
        )
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "release_pattern.jsonl").write_text(json.dumps(seed_snap) + "\n", encoding="utf-8")

        async def fake_launch(*_a, **_kw):
            return FakeContext()

        async def fake_primary(ctx, _cfg):
            return ctx.pages[0]

        async def fake_collect(_page, _cfg, *, movie_url: str):
            return (
                "Dune: Part Three",
                [
                    {"text": "20 Sun", "href": "/movies/dune?fromdate=2026-12-20", "is_active": True},
                    {"text": "21 Mon", "href": "/movies/dune?fromdate=2026-12-21", "is_active": False},
                ],
                {
                    "20 Sun": [
                        {
                            "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                            "time_text": "01:05 PM",
                            "format_text": "IMAX 2D",
                            "is_available": True,
                        }
                    ],
                    "21 Mon": [
                        {
                            "theatre_name": "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                            "time_text": "01:05 PM",
                            "format_text": "IMAX 2D",
                            "is_available": True,
                        }
                    ],
                },
            )

        ntfy_sent = []

        async def fake_send_ntfy(payload) -> bool:
            ntfy_sent.append(payload)
            return True

        monkeypatch.setattr("src.pattern_tracker.async_playwright", lambda: FakePlaywrightCM())
        monkeypatch.setattr("src.pattern_tracker._launch_firefox_context", fake_launch)
        monkeypatch.setattr("src.pattern_tracker._get_primary_page", fake_primary)
        monkeypatch.setattr("src.pattern_tracker.collect_movie_dates_and_sessions", fake_collect)
        monkeypatch.setattr("src.pattern_tracker.send_ntfy", fake_send_ntfy)

        result = asyncio.run(
            run_pattern_tracker(
                cfg,
                min_interval_seconds=300.0,
                max_interval_seconds=420.0,
                once=True,
                notify_on_drop=True,
                logs_dir=logs_dir,
            )
        )

        assert result.success is True
        assert result.polls_completed == 1
        assert result.events_detected == 2  # NEW_DATE + PALAZZO_IMAX_OPENED for 21 Mon
        assert len(ntfy_sent) == 1
        assert ntfy_sent[0].headers["Priority"] == "default"
        assert (logs_dir / "release_pattern.jsonl").exists()
        assert (logs_dir / "release_events.jsonl").exists()
        assert (logs_dir / "release_pattern_summary.md").exists()

        # Verify CAPTCHA block triggers ntfy alert and returns cleanly without bypassing on --once
        from src.pattern_tracker import _CaptchaBlockError

        async def fake_collect_blocked(*_a, **_kw):
            raise _CaptchaBlockError("Cloudflare / Turnstile verification detected", "https://www.district.in/")

        ntfy_sent.clear()
        monkeypatch.setattr("src.pattern_tracker.collect_movie_dates_and_sessions", fake_collect_blocked)
        blocked_res = asyncio.run(
            run_pattern_tracker(
                cfg,
                once=True,
                logs_dir=logs_dir,
            )
        )
        assert blocked_res.success is False
        assert "never bypassed" in blocked_res.reason
        assert len(ntfy_sent) == 1
        assert "CAPTCHA / Verification needed" in ntfy_sent[0].headers["Title"]

    def test_activate_date_pill_uses_urljoin_and_history_deque_bounded(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from src import pattern_tracker

        cfg = load_config("config.prod.json", headless_override=True)
        cfg.browser.profile_dir = str(tmp_path / "ff")
        cfg.safety.save_screenshots = False
        goto_urls: list[str] = []

        class PillPage:
            url = "https://www.district.in/movies/dune-MV207332"

            async def goto(self, url: str, **_kw):
                goto_urls.append(url)
                self.url = url
                return type("Resp", (), {"status": 200})()

            async def wait_for_timeout(self, _ms: int) -> None:
                pass

            async def evaluate(self, script: str):
                if "data-bot-date-idx" in script:
                    return []
                if "edgesuite" in script:
                    return None
                return {"rate_limit": False, "empty_hydration": False}

        page = PillPage()
        asyncio.run(
            pattern_tracker._activate_date_pill(
                page, cfg, {"text": "27 Dec", "href": "?fromdate=2026-12-27"}
            )
        )
        assert goto_urls == ["https://www.district.in/movies/dune-MV207332?fromdate=2026-12-27"]

        with pytest.raises(ValueError, match="Refusing non-District"):
            asyncio.run(
                pattern_tracker._activate_date_pill(
                    page, cfg, {"text": "27 Dec", "href": "https://evil.example/movies/dune"}
                )
            )

        # P2-4: movie_snapshots bounded to maxlen=500 even when >500 records seeded
        logs_dir = tmp_path / "logs_cap"
        logs_dir.mkdir(parents=True, exist_ok=True)
        lines = []
        for i in range(520):
            snap = summarize_page_snapshot(
                [{"text": "20 Sun", "href": "/movies/dune?fromdate=2026-12-20"}],
                {"20 Sun": []},
                f"2026-12-14T10:{i % 60:02d}:00+05:30",
                movie_url="https://www.district.in/movies/dune-MV207332",
            )
            lines.append(json.dumps(snap))
        (logs_dir / "release_pattern.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

        captured_len: list[int] = []
        orig_analyze = pattern_tracker.analyze_booking_velocity

        def spy_analyze(snaps):
            if type(snaps).__name__ == "deque":
                captured_len.append(len(snaps))
                assert snaps.maxlen == 500
            return orig_analyze(snaps)

        class FakeCtx:
            pages = [page]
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

        async def fake_collect(*_a, **_kw):
            return "Dune: Part Three", [{"text": "20 Sun", "href": "?fromdate=2026-12-20", "is_active": True}], {"20 Sun": []}

        monkeypatch.setattr("src.pattern_tracker.analyze_booking_velocity", spy_analyze)
        monkeypatch.setattr("src.pattern_tracker.async_playwright", lambda: FakePW())
        monkeypatch.setattr("src.pattern_tracker._launch_firefox_context", fake_launch)
        monkeypatch.setattr("src.pattern_tracker._get_primary_page", fake_primary)
        monkeypatch.setattr("src.pattern_tracker.collect_movie_dates_and_sessions", fake_collect)

        res = asyncio.run(run_pattern_tracker(cfg, once=True, logs_dir=logs_dir))
        assert res.success is True
        assert captured_len == [500]
