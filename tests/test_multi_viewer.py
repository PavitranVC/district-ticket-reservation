"""Comprehensive unit and integration tests for Task 4 (src/multi_viewer.py)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time

import pytest

from src.multi_viewer import (
    DEFAULT_REPORT_DIR,
    MAX_RUN_PAGE_BYTES,
    REBUILD_MIN_INTERVAL_MS,
    STALE_WARNING_MS,
    MultiViewer,
    _resolve_within,
    _safe_filename_part,
    build_archive_report,
    read_run_detail_payload,
    read_run_summary,
    render_index_html,
    render_run_page_html,
)
from src.run_catalog import (
    INCOMPLETE_SHOW_LABEL,
    USER_CHOICE_ACTIVE,
    USER_CHOICE_ARCHIVED,
    USER_CHOICE_PAUSED,
    RunCatalog,
)
from src.seat_timeline import (
    IST,
    REPORT_CSP_CONTENT,
    STATE_BOOKED,
    STATE_OPEN,
    SeatTimelineStore,
    generate_timeline_html,
)
from src.watchlist import build_watchlist_entry


def _ist_ms(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=IST).timestamp() * 1000)


def _extract_embedded_json(html_text: str, script_id: str) -> dict:
    pattern = rf'<script type="application/json" id="{re.escape(script_id)}">(.*?)</script>'
    match = re.search(pattern, html_text, flags=re.DOTALL)
    assert match is not None, f"Missing embedded JSON script #{script_id}"
    return json.loads(match.group(1))


def _seed_show(
    db_path: Path,
    *,
    show_key: str,
    movie_name: str,
    theatre_name: str,
    format_label: str,
    show_date: str,
    show_time: str,
    snapshots: list[tuple[int, dict[str, int]]],
    rows: tuple[str, ...] = ("B", "C", "D"),
) -> None:
    """Populate a run's SeatTimelineStore with realistic seat layouts & snapshots."""
    raw_seats_template = []
    y = 0
    for row_label in rows:
        x = 0
        for col in range(1, 5):
            raw_seats_template.append(
                {
                    "id": f"{row_label}{col}",
                    "row_label": row_label,
                    "seat_number": col,
                    "x": x,
                    "y": y,
                    "w": 24,
                    "h": 24,
                    "tier": "STANDARD",
                }
            )
            x += 28
        y += 30

    with SeatTimelineStore(db_path) as store:
        for ts_ms, state_map in snapshots:
            seats = []
            for s in raw_seats_template:
                st = state_map.get(s["id"], STATE_OPEN)
                seats.append(
                    {
                        "label": s["id"],
                        "row_label": s["row_label"],
                        "col": s["seat_number"],
                        "x": float(s["x"]),
                        "y": float(s["y"]),
                        "width": float(s["w"]),
                        "height": float(s["h"]),
                        "tier_label": s["tier"],
                        "is_available": (st == STATE_OPEN),
                        "state": st,
                    }
                )
            store.record_snapshot(
                show_key=show_key,
                theatre_name=theatre_name,
                movie_name=movie_name,
                format_label=format_label,
                show_date=show_date,
                show_time=show_time,
                raw_seats=seats,
                captured_at_ms=ts_ms,
                seat_url="",
            )


def _assert_no_external_urls(html_text: str) -> None:
    # Strip the single required SVG XML namespace constant before checking URLs.
    cleaned = html_text.replace("http://www.w3.org/2000/svg", "")
    assert "http://" not in cleaned.lower(), "Unexpected http:// URL in generated HTML"
    assert "https://" not in cleaned.lower(), "Unexpected https:// URL in generated HTML"
    assert "//fonts." not in cleaned.lower(), "Unexpected external font URL"
    assert "cdn." not in cleaned.lower(), "Unexpected CDN reference"


def _assert_no_inner_html_sinks(html_text: str) -> None:
    assert "innerHTML" not in html_text
    assert "outerHTML" not in html_text
    assert "document.write(" not in html_text


def _make_catalog(tmp_path: Path) -> RunCatalog:
    return RunCatalog(
        tmp_path / "catalog.db",
        runs_dir=tmp_path / "runs",
        reports_dir=tmp_path / "report" / "runs",
    )


def test_index_tabs_search_cards_and_status_reasons(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as catalog:
        now = _ist_ms(2026, 12, 20, 18, 0)
        r_scan = catalog.create_run(
            title="Aurora Rising",
            movie_id="1001",
            city="chennai",
            start_date="2026-12-18",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=now - 3600_000,
        )
        _seed_show(
            r_scan.db_path,
            show_key="aurora|sathyam|2026-12-22|19:00|IMAX 2D",
            movie_name="Aurora Rising",
            theatre_name="Sathyam Cinemas",
            format_label="IMAX 2D",
            show_date="2026-12-22",
            show_time="19:00",
            snapshots=[
                (_ist_ms(2026, 12, 20, 16, 0), {"B1": STATE_OPEN, "B2": STATE_OPEN}),
                (_ist_ms(2026, 12, 20, 17, 30), {"B1": STATE_BOOKED, "B2": STATE_OPEN}),
            ],
        )
        catalog.record_scan_outcome(
            r_scan.run_id, status="ok", upcoming_shows_count=1, last_show_date="2026-12-22", now_ms=now - 60_000
        )

        r_pause = catalog.create_run(
            title="Solar Drift",
            movie_id="1002",
            city="bengaluru",
            start_date="2026-12-19",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=now - 3600_000,
        )
        catalog.pause_run(r_pause.run_id, reason="user_paused_travel", now_ms=now - 300_000)

        r_block = catalog.create_run(
            title="Comet Watch",
            movie_id="1003",
            city="mumbai",
            start_date="2026-12-19",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=now - 3600_000,
        )
        catalog.mark_blocked(r_block.run_id, reason="http_429_rate_limit", now_ms=now - 120_000)

        r_intr = catalog.create_run(
            title="Orbit Echo",
            movie_id="1004",
            city="hyderabad",
            start_date="2026-12-19",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=now - 3600_000,
        )
        catalog.mark_interrupted(r_intr.run_id, reason="network_drop", now_ms=now - 180_000)

        r_arch = catalog.create_run(
            title="Final Nebula",
            movie_id="1005",
            city="chennai",
            start_date="2026-11-01",
            user_choice=USER_CHOICE_ARCHIVED,
            now_ms=now - 86400_000 * 30,
        )

        viewer = MultiViewer(catalog, report_dir=tmp_path / "report", clock_ms=lambda: now)
        res = viewer.build_index(force=True)
        assert res.status == "built"
        assert res.path is not None and res.path.is_file()
        assert res.path == tmp_path / "report" / "index.html"

        content = res.path.read_text(encoding="utf-8")
        assert REPORT_CSP_CONTENT in content
        _assert_no_external_urls(content)
        _assert_no_inner_html_sinks(content)
        assert "cursor:pointer" in content
        assert "Open seat timeline" in content
        assert 'card.addEventListener("click"' in content
        assert 'id="tab-live"' in content
        assert 'id="tab-archive"' in content
        assert 'id="search-input"' in content
        assert "Live (4)" in content
        assert "Archive (1)" in content

        data = _extract_embedded_json(content, "index-data")
        assert len(data["runs"]) == 5
        by_id = {r["run_id"]: r for r in data["runs"]}

        # Summary card fields verified on scanning run.
        s = by_id[r_scan.run_id]
        assert s["title"] == "Aurora Rising"
        assert s["city"] == "chennai"
        assert s["theatres"] == ["Sathyam Cinemas"]
        assert s["formats"] == ["IMAX 2D"]
        assert s["release_dates_label"] == "2026-12-22"
        assert s["first_scan_ist"] != "—"
        assert s["last_scan_ist"] != "—"
        assert s["show_count"] == 1
        assert s["snapshot_count"] == 2
        assert s["db_size_bytes"] > 0
        assert s["status_label"] == "Scanning"
        assert s["section"] == "live"
        assert s["report_href"] == f"runs/{r_scan.run_id}.html"

        assert by_id[r_pause.run_id]["status_label"] == "Paused"
        assert by_id[r_pause.run_id]["status_reason"] == "user_paused_travel"
        assert by_id[r_block.run_id]["status_label"] == "Blocked"
        assert by_id[r_block.run_id]["status_reason"] == "http_429_rate_limit"
        assert by_id[r_intr.run_id]["status_label"] == "Interrupted"
        assert by_id[r_intr.run_id]["status_reason"] == "network_drop"
        assert by_id[r_arch.run_id]["status_label"] == "Archived"
        assert by_id[r_arch.run_id]["section"] == "archive"

        # Ensure index holds summaries ONLY (no layouts, occupancy blobs, or frames).
        raw_json_str = json.dumps(data)
        for forbidden in ("occupancy_blob", "seats_json", '"frames"', '"layouts"', '"occ"'):
            assert forbidden not in raw_json_str


def test_200_run_index_is_summary_only_fast_and_compact(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as catalog:
        base_ms = _ist_ms(2026, 12, 1, 10, 0)
        for i in range(200):
            choice = USER_CHOICE_ARCHIVED if i % 2 == 0 else USER_CHOICE_ACTIVE
            catalog.create_run(
                title=f"Sample Feature {i}",
                movie_id=str(2000 + i),
                city="chennai",
                start_date="2026-12-01",
                user_choice=choice,
                suffix=f"r{i:03d}",
                now_ms=base_ms + i * 1000,
            )

        viewer = MultiViewer(catalog, report_dir=tmp_path / "report", clock_ms=lambda: base_ms + 500_000)
        t0 = time.perf_counter()
        res = viewer.build_index(force=True)
        elapsed_s = time.perf_counter() - t0

        assert res.status == "built"
        assert res.run_count == 200
        assert res.byte_size < 400_000, f"Index unexpectedly large: {res.byte_size} bytes"
        assert elapsed_s < 10.0, f"200-run index build too slow: {elapsed_s:.2f}s"

        content = res.path.read_text(encoding="utf-8")
        assert "Live (100)" in content
        assert "Archive (100)" in content
        data = _extract_embedded_json(content, "index-data")
        assert len(data["runs"]) == 200
        assert '"frames"' not in content
        assert '"layouts"' not in content
        assert "occupancy_blob" not in content


def test_release_labels_and_related_run_links(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as catalog:
        r1 = catalog.create_run(
            title="Starlight Odyssey",
            movie_id="5001",
            city="chennai",
            start_date="2026-12-18",
            user_choice=USER_CHOICE_ARCHIVED,
            now_ms=_ist_ms(2026, 12, 18, 9, 0),
        )
        _seed_show(
            r1.db_path,
            show_key="starlight|forum|2026-12-18|18:00|2D",
            movie_name="Starlight Odyssey",
            theatre_name="Forum Mall",
            format_label="2D",
            show_date="2026-12-18",
            show_time="18:00",
            snapshots=[(_ist_ms(2026, 12, 18, 12, 0), {"B1": STATE_OPEN})],
        )
        r2 = catalog.start_new_release(
            title="Starlight Odyssey",
            movie_id="5099",  # different MV ID, same normalized title!
            city="chennai",
            start_date="2027-05-14",
            previous_run_id=r1.run_id,
            now_ms=_ist_ms(2027, 5, 1, 9, 0),
        )
        _seed_show(
            r2.db_path,
            show_key="starlight|forum|2027-05-14|20:00|IMAX 2D",
            movie_name="Starlight Odyssey",
            theatre_name="Forum Mall",
            format_label="IMAX 2D",
            show_date="2027-05-14",
            show_time="20:00",
            snapshots=[(_ist_ms(2027, 5, 1, 12, 0), {"B1": STATE_OPEN})],
        )

        viewer = MultiViewer(catalog, report_dir=tmp_path / "report")
        rep = viewer.rebuild_changed(force=True, include_archived=True)
        index_data = _extract_embedded_json(rep.index.path.read_text(encoding="utf-8"), "index-data")
        by_id = {r["run_id"]: r for r in index_data["runs"]}

        assert by_id[r1.run_id]["release_label"] == "Release 1 (Dec 2026)"
        assert by_id[r2.run_id]["release_label"] == "Release 2 (May 2027)"
        assert by_id[r1.run_id]["related_runs"][0]["run_id"] == r2.run_id
        assert by_id[r1.run_id]["related_runs"][0]["href"] == f"runs/{r2.run_id}.html"
        assert by_id[r2.run_id]["related_runs"][0]["run_id"] == r1.run_id
        assert by_id[r2.run_id]["related_runs"][0]["href"] == f"runs/{r1.run_id}.html"

        r2_html = rep.runs[r2.run_id].main_path.read_text(encoding="utf-8")
        assert "Release 2 (May 2027)" in r2_html
        assert f'href="{r1.run_id}.html"' in r2_html
        assert "Related: Release 1 (Dec 2026)" in r2_html


def test_run_page_controls_real_title_wanted_rows_and_tabs(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as catalog:
        now = _ist_ms(2026, 12, 20, 12, 0)
        run = catalog.create_run(
            title="Crimson Horizon",
            movie_id="7777",
            city="chennai",
            link="https://www.district.in/movies/crimson-horizon-movie-tickets-in-chennai-MV7777",
            start_date="2026-12-20",
            user_choice=USER_CHOICE_ARCHIVED,
            now_ms=now,
        )
        entry = build_watchlist_entry(
            link="https://www.district.in/movies/crimson-horizon-movie-tickets-in-chennai-MV7777",
            run_id=run.run_id,
            title="Crimson Horizon",
            chosen_theatres=["Grand Cineplex"],
            formats=["Dolby Atmos"],
            dates=["2026-12-19", "2026-12-25"],
            time_range={"start": "10:00", "end": "23:00"},
            wanted_rows=["C", "D"],
            seat_number_range={"min": 1, "max": 4},
            seats_together=2,
            alert_style="silent",
        )
        _seed_show(
            run.db_path,
            show_key="crimson|grand|2026-12-25|19:30|Dolby Atmos",
            movie_name="Crimson Horizon",
            theatre_name="Grand Cineplex",
            format_label="Dolby Atmos",
            show_date="2026-12-25",
            show_time="19:30",
            snapshots=[
                (_ist_ms(2026, 12, 20, 10, 0), {"C1": STATE_OPEN, "C2": STATE_OPEN, "D1": STATE_BOOKED}),
                (_ist_ms(2026, 12, 20, 11, 0), {"C1": STATE_BOOKED, "C2": STATE_OPEN, "D1": STATE_OPEN}),
            ],
            rows=("A", "B", "C", "D", "E"),
        )
        _seed_show(
            run.db_path,
            show_key="crimson|grand|2026-12-19|15:00|Dolby Atmos",
            movie_name="Crimson Horizon",
            theatre_name="Grand Cineplex",
            format_label="Dolby Atmos",
            show_date="2026-12-19",
            show_time="15:00",
            snapshots=[
                (_ist_ms(2026, 12, 19, 10, 0), {"C1": STATE_OPEN, "D1": STATE_OPEN}),
            ],
            rows=("A", "B", "C", "D", "E"),
        )

        viewer = MultiViewer(catalog, report_dir=tmp_path / "report", watchlist=[entry], clock_ms=lambda: now)
        res = viewer.build_run_page(run.run_id, force=True, include_archived=True)
        assert res.status == "built"
        html_doc = res.main_path.read_text(encoding="utf-8")

        assert REPORT_CSP_CONTENT in html_doc
        _assert_no_external_urls(html_doc)
        _assert_no_inner_html_sinks(html_doc)

        # Real title and NO hardcoded Palazzo / Dune / H/F/I/G/E defaults!
        assert "Crimson Horizon" in html_doc
        assert "palazzo" not in html_doc.lower()
        assert "dune" not in html_doc.lower()
        assert "H / F / I" not in html_doc
        assert "H/F/I/G/E" not in html_doc
        assert "Wanted Rows (C / D)" in html_doc

        # Cascading selectors & playback controls.
        for element_id in (
            "theatre-select", "date-select", "show-select",
            "btn-play", "btn-step-back", "btn-step-fwd",
            "speed-select", "timeline-slider", "btn-refresh",
            "tab-upcoming", "tab-ended",
        ):
            assert f'id="{element_id}"' in html_doc

        # Separate movie Archived status vs show Upcoming / Ended tabs.
        assert '<span class="badge badge-archived">Archived</span>' in html_doc
        assert "Upcoming (0)" in html_doc
        assert "Ended (0)" in html_doc
        assert "Past Archive" not in html_doc

        data = _extract_embedded_json(html_doc, "timeline-data")
        assert data["wanted_rows"] == ["C", "D"]
        assert data["user_choice"] == "ARCHIVED"
        upcoming = [s for s in data["shows"] if not s["is_past"]]
        ended = [s for s in data["shows"] if s["is_past"]]
        assert len(upcoming) == 1
        assert len(ended) == 1
        # Analytics track wanted rows C and D (not H/F/I).
        assert set(upcoming[0]["analytics"]["row_survival_ms"].keys()) == {"C", "D"}
        assert set(upcoming[0]["frames"][0]["wanted"].keys()) == {"C", "D"}


def test_gaps_incomplete_shows_and_no_synthetic_frames(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as catalog:
        now = _ist_ms(2026, 12, 21, 12, 0)
        run = catalog.create_run(
            title="Glass Harbour",
            movie_id="8888",
            city="chennai",
            start_date="2026-12-20",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=now,
        )
        t1 = _ist_ms(2026, 12, 20, 10, 0)
        gap_start = _ist_ms(2026, 12, 20, 11, 0)
        gap_end = _ist_ms(2026, 12, 20, 17, 0)
        t2 = _ist_ms(2026, 12, 20, 18, 0)
        _seed_show(
            run.db_path,
            show_key="glass|lux|2026-12-20|15:00|2D",
            movie_name="Glass Harbour",
            theatre_name="Lux Cinema",
            format_label="2D",
            show_date="2026-12-20",
            show_time="15:00",
            snapshots=[(t1, {"B1": STATE_OPEN})],
        )
        _seed_show(
            run.db_path,
            show_key="glass|lux|2026-12-20|21:00|2D",
            movie_name="Glass Harbour",
            theatre_name="Lux Cinema",
            format_label="2D",
            show_date="2026-12-20",
            show_time="21:00",
            snapshots=[(t1, {"B1": STATE_OPEN}), (t2, {"B1": STATE_BOOKED})],
        )
        catalog.record_gap(run.run_id, started_at_ms=gap_start, ended_at_ms=gap_end, reason="power_outage", now_ms=now)
        flagged = catalog.flag_shows_ended_during_gap(
            run.run_id, gap_start, gap_end, reason="power_outage", now_ms=now
        )
        assert len(flagged) == 1

        viewer = MultiViewer(catalog, report_dir=tmp_path / "report", clock_ms=lambda: now)
        res = viewer.build_run_page(run.run_id, force=True)
        html_doc = res.main_path.read_text(encoding="utf-8")
        data = _extract_embedded_json(html_doc, "timeline-data")

        # Exactly 2 real frames on the 21:00 show and 1 on the 15:00 show — NO invented frames!
        assert len(data["shows"]) == 2
        by_key = {s["show_key"]: s for s in data["shows"]}
        show_ended_in_gap = by_key["glass|lux|2026-12-20|15:00|2D"]
        show_spanning_gap = by_key["glass|lux|2026-12-20|21:00|2D"]
        assert [fr["ts"] for fr in show_ended_in_gap["frames"]] == [t1]
        assert show_ended_in_gap["incomplete_data"] is True
        assert show_ended_in_gap["incomplete_label"] == INCOMPLETE_SHOW_LABEL
        assert [fr["ts"] for fr in show_spanning_gap["frames"]] == [t1, t2]
        assert "IST" in show_spanning_gap["frames"][0]["istFull"]
        assert show_spanning_gap["incomplete_data"] is False

        assert len(data["gaps"]) == 1
        gap = data["gaps"][0]
        assert gap["label"].startswith("No data from ")
        assert "(power_outage)" in gap["label"]
        assert "gapPauseTimer" in html_doc
        assert "findGapBetween" in html_doc


def test_throttling_selective_rebuild_archived_skip_and_error_isolation(tmp_path: Path) -> None:
    clock = [_ist_ms(2026, 12, 20, 12, 0)]
    with _make_catalog(tmp_path) as catalog:
        r_live = catalog.create_run(
            title="Live Alpha",
            movie_id="3001",
            city="chennai",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=clock[0],
        )
        r_other = catalog.create_run(
            title="Live Beta",
            movie_id="3002",
            city="chennai",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=clock[0],
        )
        r_arch = catalog.create_run(
            title="Archived Gamma",
            movie_id="3003",
            city="chennai",
            user_choice=USER_CHOICE_ARCHIVED,
            now_ms=clock[0],
        )
        _seed_show(
            r_live.db_path,
            show_key="alpha|t1|2026-12-22|18:00|2D",
            movie_name="Live Alpha",
            theatre_name="T1",
            format_label="2D",
            show_date="2026-12-22",
            show_time="18:00",
            snapshots=[(clock[0], {"B1": STATE_OPEN})],
        )

        viewer = MultiViewer(
            catalog,
            report_dir=tmp_path / "report",
            rebuild_min_interval_ms=REBUILD_MIN_INTERVAL_MS,
            clock_ms=lambda: clock[0],
        )
        rep1 = viewer.rebuild_changed()
        assert rep1.runs[r_live.run_id].status == "built"
        assert rep1.runs[r_other.run_id].status == "built"
        assert rep1.runs[r_arch.run_id].status == "skipped_archived"
        assert rep1.index.status == "built"
        # No temp files left behind after atomic writes.
        leftover_tmps = list((tmp_path / "report").rglob("*.tmp"))
        assert leftover_tmps == []

        # Second call with no changes: everything skipped.
        rep2 = viewer.rebuild_changed()
        assert rep2.runs[r_live.run_id].status == "skipped_unchanged"
        assert rep2.runs[r_other.run_id].status == "skipped_unchanged"
        assert rep2.runs[r_arch.run_id].status == "skipped_archived"
        assert rep2.index.status == "skipped_unchanged"

        # Mutate ONLY r_live within 5 minutes -> throttled!
        clock[0] += 60_000
        _seed_show(
            r_live.db_path,
            show_key="alpha|t1|2026-12-22|18:00|2D",
            movie_name="Live Alpha",
            theatre_name="T1",
            format_label="2D",
            show_date="2026-12-22",
            show_time="18:00",
            snapshots=[(clock[0], {"B1": STATE_BOOKED})],
        )
        rep3 = viewer.rebuild_changed()
        assert rep3.runs[r_live.run_id].status == "skipped_throttled"
        assert rep3.runs[r_other.run_id].status == "skipped_unchanged"
        assert rep3.runs[r_arch.run_id].status == "skipped_archived"
        # Index STILL updates when summary changes (snapshot_count went 1 -> 2).
        assert rep3.index.status == "built"

        # Advance past 5 minutes -> ONLY r_live rebuilds!
        clock[0] += REBUILD_MIN_INTERVAL_MS
        rep4 = viewer.rebuild_changed()
        assert rep4.runs[r_live.run_id].status == "built"
        assert rep4.runs[r_other.run_id].status == "skipped_unchanged"
        assert rep4.runs[r_arch.run_id].status == "skipped_archived"

        # Force build includes archived run.
        rep5 = viewer.rebuild_changed(force=True, include_archived=True)
        assert rep5.runs[r_arch.run_id].status == "built"

        # Rebuild error in safe_rebuild_after_sweep must NOT crash caller.
        def _boom(*_a, **_kw):
            raise RuntimeError("simulated disk error")

        orig = viewer.build_run_page
        viewer.build_run_page = _boom  # type: ignore[method-assign]
        try:
            rep_err = viewer.safe_rebuild_after_sweep()
            assert len(rep_err.errors) >= 1
            assert all(r.status == "error" for r in rep_err.runs.values())
        finally:
            viewer.build_run_page = orig  # type: ignore[method-assign]


def test_stale_warning_and_refresh_state_logic(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as catalog:
        stale_ts = int((time.time() - 45 * 60) * 1000)
        r_active = catalog.create_run(
            title="Live Stale",
            movie_id="4001",
            city="chennai",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=stale_ts,
        )
        r_paused = catalog.create_run(
            title="Paused Run",
            movie_id="4002",
            city="chennai",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=stale_ts,
        )
        catalog.pause_run(r_paused.run_id, reason="paused_by_user", now_ms=stale_ts)

        viewer = MultiViewer(catalog, report_dir=tmp_path / "report", clock_ms=lambda: stale_ts)
        res_active = viewer.build_run_page(r_active.run_id, force=True)
        html_active = res_active.main_path.read_text(encoding="utf-8")
        data_active = _extract_embedded_json(html_active, "timeline-data")

        assert data_active["last_updated_ms"] == stale_ts
        assert data_active["stale_warning_ms"] == STALE_WARNING_MS == 30 * 60_000
        assert "Last updated:" in html_active
        assert "May be interrupted" in html_active
        assert 'DATA.section === "live" && DATA.user_choice === "ACTIVE"' in html_active
        assert "sessionStorage" in html_active
        assert "history.replaceState" in html_active
        assert "window.location.reload()" in html_active

        # Paused run must carry user_choice=PAUSED so JS skips "May be interrupted".
        res_paused = viewer.build_run_page(r_paused.run_id, force=True)
        data_paused = _extract_embedded_json(res_paused.main_path.read_text(encoding="utf-8"), "timeline-data")
        assert data_paused["user_choice"] == USER_CHOICE_PAUSED

        # Index also restricts "May be interrupted" to live ACTIVE cards only.
        idx_res = viewer.build_index(force=True)
        idx_html = idx_res.path.read_text(encoding="utf-8")
        assert 'r.section === "live" && r.user_choice === "ACTIVE" && globalStale' in idx_html
        assert "May be interrupted" in idx_html


def test_split_by_theatre_and_month_preserves_all_snapshots(tmp_path: Path) -> None:
    assert MAX_RUN_PAGE_BYTES == 25 * 1024 * 1024
    with _make_catalog(tmp_path) as catalog:
        now = _ist_ms(2026, 12, 20, 12, 0)
        run = catalog.create_run(
            title="Epic Marathon",
            movie_id="6001",
            city="chennai",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=now,
        )
        # Theatre A spans two months (so it splits by month when threshold is small).
        _seed_show(
            run.db_path,
            show_key="epic|ta|2026-12-22|18:00|2D",
            movie_name="Epic Marathon",
            theatre_name="Theatre Alpha",
            format_label="2D",
            show_date="2026-12-22",
            show_time="18:00",
            snapshots=[
                (_ist_ms(2026, 12, 20, 10, 0), {"B1": STATE_OPEN}),
                (_ist_ms(2026, 12, 20, 11, 0), {"B1": STATE_BOOKED}),
            ],
        )
        _seed_show(
            run.db_path,
            show_key="epic|ta|2027-01-05|18:00|2D",
            movie_name="Epic Marathon",
            theatre_name="Theatre Alpha",
            format_label="2D",
            show_date="2027-01-05",
            show_time="18:00",
            snapshots=[
                (_ist_ms(2026, 12, 21, 10, 0), {"B1": STATE_OPEN}),
            ],
        )
        # Theatre B has one show in one month.
        _seed_show(
            run.db_path,
            show_key="epic|tb|2026-12-23|20:00|IMAX 2D",
            movie_name="Epic Marathon",
            theatre_name="Theatre Beta",
            format_label="IMAX 2D",
            show_date="2026-12-23",
            show_time="20:00",
            snapshots=[
                (_ist_ms(2026, 12, 20, 12, 0), {"B1": STATE_OPEN}),
                (_ist_ms(2026, 12, 20, 13, 0), {"B1": STATE_BOOKED}),
            ],
        )

        # Pick a threshold smaller than Theatre Alpha combined (~52 KB+) but large enough
        # to observe theatre & month splitting losslessly.
        viewer = MultiViewer(catalog, report_dir=tmp_path / "report", clock_ms=lambda: now)
        full_payload = read_run_detail_payload(run, now_ms=now)
        ta_only = [s for s in full_payload["shows"] if s["theatre_name"] == "Theatre Alpha"]
        from src.multi_viewer import _subset_payload
        ta_size = len(render_run_page_html(_subset_payload(full_payload, ta_only, part_label="Theatre Alpha", main_run_href="x.html")).encode("utf-8"))
        viewer.max_run_page_bytes = ta_size - 10  # forces Theatre Alpha to sub-split by month!

        res = viewer.build_run_page(run.run_id, force=True)
        assert res.status == "built"
        assert len(res.part_paths) == 3  # Alpha Dec, Alpha Jan, Beta Dec

        main_html = res.main_path.read_text(encoding="utf-8")
        main_data = _extract_embedded_json(main_html, "timeline-data")
        assert len(main_data["split_parts"]) == 3

        collected_snaps = 0
        collected_keys = set()
        for part_path in res.part_paths:
            assert part_path.name.startswith(f"{run.run_id}_part_")
            assert part_path.name in main_html
            part_html = part_path.read_text(encoding="utf-8")
            assert REPORT_CSP_CONTENT in part_html
            _assert_no_external_urls(part_html)
            assert f'href="{res.main_path.name}"' in part_html
            part_data = _extract_embedded_json(part_html, "timeline-data")
            for show in part_data["shows"]:
                collected_keys.add(show["show_key"])
                collected_snaps += len(show["frames"])

        assert collected_keys == {
            "epic|ta|2026-12-22|18:00|2D",
            "epic|ta|2027-01-05|18:00|2D",
            "epic|tb|2026-12-23|20:00|IMAX 2D",
        }
        assert collected_snaps == 5  # ZERO snapshots dropped!


def test_xss_escaping_and_safe_filenames(tmp_path: Path) -> None:
    xss_title = 'Evil </script><script>alert(1)</script> <img src=x onerror=alert(1)>'
    xss_theatre = 'Cinema <svg onload=alert(2)> & "Quotes"'
    xss_reason = 'bad </script> <b>reason</b>'

    with _make_catalog(tmp_path) as catalog:
        now = _ist_ms(2026, 12, 20, 12, 0)
        run = catalog.create_run(
            title=xss_title,
            movie_id="9999",
            city="chennai",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=now,
        )
        _seed_show(
            run.db_path,
            show_key="evil|t|2026-12-22|18:00|<b>3D</b>",
            movie_name=xss_title,
            theatre_name=xss_theatre,
            format_label="<b>3D</b>",
            show_date="2026-12-22",
            show_time="18:00",
            snapshots=[(now, {"B1": STATE_OPEN})],
        )
        catalog.mark_blocked(run.run_id, reason=xss_reason, now_ms=now)
        catalog.record_gap(run.run_id, started_at_ms=now - 600_000, ended_at_ms=now, reason=xss_reason, now_ms=now)

        viewer = MultiViewer(catalog, report_dir=tmp_path / "report", clock_ms=lambda: now)
        rep = viewer.rebuild_changed(force=True)
        index_html = rep.index.path.read_text(encoding="utf-8")
        run_html = rep.runs[run.run_id].main_path.read_text(encoding="utf-8")

        for doc in (index_html, run_html):
            assert "<script>alert(1)</script>" not in doc
            assert "<img src=x onerror=alert(1)>" not in doc
            assert "<svg onload=alert(2)>" not in doc
            assert "<b>3D</b>" not in doc
            assert "<b>reason</b>" not in doc
            _assert_no_inner_html_sinks(doc)

        # JSON data parses cleanly with original literal text preserved safely!
        run_data = _extract_embedded_json(run_html, "timeline-data")
        assert run_data["title"] == xss_title
        assert run_data["status_reason"] == xss_reason
        assert run_data["shows"][0]["theatre_name"] == xss_theatre
        assert run_data["gaps"][0]["reason"] == xss_reason

        idx_data = _extract_embedded_json(index_html, "index-data")
        assert idx_data["runs"][0]["title"] == xss_title

    # Safe filename sanitization & path traversal prevention.
    for malicious in ("../../etc/passwd", "..\\..\\win.ini", "a/b\\c", "foo bar!@#$%^&*()", "..."):
        safe = _safe_filename_part(malicious)
        assert re.fullmatch(r"[A-Za-z0-9._-]+", safe)
        assert ".." not in safe
        assert "/" not in safe
        assert "\\" not in safe

    with pytest.raises(ValueError):
        _resolve_within(tmp_path, "../escape.html")
    with pytest.raises(ValueError):
        _resolve_within(tmp_path, "sub/file.html")


def test_archive_continue_archive_lifecycle_and_report_builder(tmp_path: Path) -> None:
    clock = [_ist_ms(2026, 12, 20, 12, 0)]
    with _make_catalog(tmp_path) as catalog:
        run = catalog.create_run(
            title="Phoenix Cycle",
            movie_id="7001",
            city="chennai",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=clock[0],
        )
        _seed_show(
            run.db_path,
            show_key="phoenix|pvr|2026-12-22|19:00|IMAX 2D",
            movie_name="Phoenix Cycle",
            theatre_name="PVR Central",
            format_label="IMAX 2D",
            show_date="2026-12-22",
            show_time="19:00",
            snapshots=[(clock[0], {"B1": STATE_OPEN})],
        )
        viewer = MultiViewer(catalog, report_dir=tmp_path / "report", clock_ms=lambda: clock[0])

        # 1) Archive via RunCatalog.archive_run(..., report_builder=viewer.archive_report_builder)
        archived = catalog.archive_run(
            run.run_id,
            report_builder=viewer.archive_report_builder,
            now_ms=clock[0],
        )
        assert archived.user_choice == USER_CHOICE_ARCHIVED
        assert archived.report_path == viewer.run_page_path(run.run_id)
        arch_data = _extract_embedded_json(archived.report_path.read_text(encoding="utf-8"), "timeline-data")
        assert arch_data["status_label"] == "Archived"
        assert arch_data["user_choice"] == "ARCHIVED"

        idx1 = viewer.build_index()
        idx1_data = _extract_embedded_json(idx1.path.read_text(encoding="utf-8"), "index-data")
        assert idx1_data["runs"][0]["section"] == "archive"
        assert idx1_data["runs"][0]["status_label"] == "Archived"

        # 2) Continue -> Live again (same run_id & DB, new gap recorded!)
        clock[0] += 10 * 60_000
        continued = catalog.continue_run(run.run_id, now_ms=clock[0], gap_reason="rerelease_return")
        assert continued.user_choice == USER_CHOICE_ACTIVE
        rep_live = viewer.rebuild_changed()
        assert rep_live.runs[run.run_id].status == "built"
        live_data = _extract_embedded_json(rep_live.runs[run.run_id].main_path.read_text(encoding="utf-8"), "timeline-data")
        assert live_data["section"] == "live"
        assert live_data["user_choice"] == "ACTIVE"
        assert any("rerelease_return" in g["label"] for g in live_data["gaps"])

        idx2_data = _extract_embedded_json(rep_live.index.path.read_text(encoding="utf-8"), "index-data")
        assert idx2_data["runs"][0]["section"] == "live"

        # 3) Archive again
        clock[0] += 10 * 60_000
        rearchived = catalog.archive_run(
            run.run_id,
            report_builder=viewer.archive_report_builder,
            now_ms=clock[0],
        )
        assert rearchived.user_choice == USER_CHOICE_ARCHIVED
        rearch_data = _extract_embedded_json(rearchived.report_path.read_text(encoding="utf-8"), "timeline-data")
        assert rearch_data["status_label"] == "Archived"
        idx3 = viewer.build_index()
        idx3_data = _extract_embedded_json(idx3.path.read_text(encoding="utf-8"), "index-data")
        assert idx3_data["runs"][0]["section"] == "archive"


def test_standalone_build_archive_report_and_existing_single_report_intact(tmp_path: Path) -> None:
    assert DEFAULT_REPORT_DIR == Path("logs") / "multi" / "report"
    with _make_catalog(tmp_path) as catalog:
        now = _ist_ms(2026, 12, 20, 12, 0)
        run = catalog.create_run(
            title="Standalone Film",
            movie_id="8001",
            city="chennai",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=now,
        )
        _seed_show(
            run.db_path,
            show_key="solo|t1|2026-12-22|18:00|2D",
            movie_name="Standalone Film",
            theatre_name="T1",
            format_label="2D",
            show_date="2026-12-22",
            show_time="18:00",
            snapshots=[(now, {"B1": STATE_OPEN})],
        )
        out = build_archive_report(run, run.db_path, tmp_path / "standalone.html", catalog=catalog, now_ms=now)
        assert out.is_file()
        data = _extract_embedded_json(out.read_text(encoding="utf-8"), "timeline-data")
        assert data["title"] == "Standalone Film"
        assert data["status_label"] == "Archived"

        # Existing single-file report continues to work identically.
        single_out = tmp_path / "seat_timeline_report.html"
        generate_timeline_html(run.db_path, single_out)
        single_html = single_out.read_text(encoding="utf-8")
        assert "Palazzo Seat Open/Close Timeline" in single_html
        assert REPORT_CSP_CONTENT in single_html
