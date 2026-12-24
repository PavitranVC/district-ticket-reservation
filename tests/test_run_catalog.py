"""Unit tests for Task 2: multi-movie run catalog, safe archiving, gaps, and read-only import."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from src.run_catalog import (
    ARCHIVE_CHECKPOINTED,
    ARCHIVE_DONE,
    ARCHIVE_PENDING,
    ARCHIVE_REPORT_BUILT,
    ARCHIVE_VACUUMED,
    ARCHIVE_VERIFIED,
    CONTINUE_SUGGESTION_WINDOW_MS,
    DEFAULT_HEARTBEAT_TIMEOUT_MS,
    EMPTY_SCAN_MIN_SPAN_MS,
    HEALTH_BLOCKED,
    HEALTH_INTERRUPTED,
    HEALTH_SCANNING,
    INCOMPLETE_SHOW_LABEL,
    USER_CHOICE_ACTIVE,
    USER_CHOICE_ARCHIVED,
    USER_CHOICE_PAUSED,
    RunCatalog,
    RunCatalogError,
    generate_run_id,
    import_existing_db,
    normalize_title,
)
from src.seat_timeline import IST, PAST_GRACE_MS, SeatTimelineStore


HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
BASE_MS = int(datetime(2026, 12, 27, 10, 0, tzinfo=IST).timestamp() * 1000)


def _sample_seats(open_h1: bool = True, open_h2: bool = True) -> list[dict[str, object]]:
    return [
        {
            "seat_id": "H1",
            "row_label": "H",
            "col": 1,
            "x": 10.0,
            "y": 100.0,
            "is_available": open_h1,
            "tier_label": "PRIME",
        },
        {
            "seat_id": "H2",
            "row_label": "H",
            "col": 2,
            "x": 40.0,
            "y": 100.0,
            "is_available": open_h2,
            "tier_label": "PRIME",
        },
    ]


def _seed_show(
    db_path: Path,
    *,
    show_key: str,
    movie_name: str = "Dune: Part Three",
    show_date: str = "2026-12-27",
    show_time: str = "07:00 PM",
    first_ts: int = BASE_MS,
    second_ts: int | None = None,
) -> None:
    with SeatTimelineStore(db_path) as store:
        store.record_snapshot(
            show_key=show_key,
            theatre_name="PVR Palazzo Nexus Vijaya Mall",
            movie_name=movie_name,
            format_label="IMAX 2D",
            show_date=show_date,
            show_time=show_time,
            raw_seats=_sample_seats(open_h1=True, open_h2=True),
            captured_at_ms=first_ts,
        )
        if second_ts is not None:
            store.record_snapshot(
                show_key=show_key,
                theatre_name="PVR Palazzo Nexus Vijaya Mall",
                movie_name=movie_name,
                format_label="IMAX 2D",
                show_date=show_date,
                show_time=show_time,
                raw_seats=_sample_seats(open_h1=False, open_h2=True),
                captured_at_ms=second_ts,
            )
        store.record_sweep_run(
            started_at_ms=first_ts,
            finished_at_ms=(second_ts if second_ts is not None else first_ts) + 1000,
            shows_scanned=1,
            fetch_count=1,
            status="ok",
            note="seed",
        )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_run_id_format_and_isolation(tmp_path: Path) -> None:
    rid = generate_run_id("12345", "Chennai-South", "2026-12-27", suffix="a1b2c3")
    assert rid == "mv12345_chennai_south_20261227_a1b2c3"

    with RunCatalog(tmp_path / "catalog.db") as catalog:
        r1 = catalog.create_run(
            movie_id="12345",
            city="chennai",
            title="Dune: Part Three",
            start_date="2026-12-27",
            now_ms=BASE_MS,
        )
        r2 = catalog.create_run(
            movie_id="99999",
            city="bengaluru",
            title="Interstellar",
            start_date="2026-12-27",
            now_ms=BASE_MS,
        )
        assert r1.run_id != r2.run_id
        assert r1.db_path != r2.db_path
        assert r1.db_path.is_file()
        assert r2.db_path.is_file()
        assert r1.db_path.parent == (tmp_path / "runs").resolve()
        assert r2.db_path.parent == (tmp_path / "runs").resolve()
        assert r1.user_choice == USER_CHOICE_ACTIVE
        assert r1.section == "live"


def test_crash_power_cut_and_block_keep_run_live_never_archived(tmp_path: Path) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        run = catalog.create_run(
            movie_id="12345",
            city="chennai",
            title="Dune",
            now_ms=BASE_MS,
        )

        # Scanning heartbeat
        hb = catalog.record_heartbeat(run.run_id, now_ms=BASE_MS + 10_000)
        assert hb.health == HEALTH_SCANNING
        assert hb.user_choice == USER_CHOICE_ACTIVE
        assert hb.last_heartbeat_ms == BASE_MS + 10_000

        # Simulate power cut: heartbeat is older than timeout
        stale_now = BASE_MS + 10_000 + DEFAULT_HEARTBEAT_TIMEOUT_MS + 1000
        stale = catalog.detect_stale_runs(now_ms=stale_now)
        assert [r.run_id for r in stale] == [run.run_id]
        after_power_cut = catalog.get_run(run.run_id)
        assert after_power_cut is not None
        assert after_power_cut.user_choice == USER_CHOICE_ACTIVE
        assert after_power_cut.section == "live"
        assert after_power_cut.health == HEALTH_INTERRUPTED

        gaps = catalog.list_gaps(run.run_id)
        assert len(gaps) == 1
        assert gaps[0]["started_at_ms"] == BASE_MS + 10_000
        assert gaps[0]["ended_at_ms"] is None
        assert gaps[0]["reason"] == "unknown"

        # Crash / failed scan
        crashed = catalog.record_scan_outcome(
            run.run_id,
            status="failed",
            reason="network_lost",
            now_ms=stale_now + 60_000,
        )
        assert crashed.user_choice == USER_CHOICE_ACTIVE
        assert crashed.health == HEALTH_INTERRUPTED
        assert crashed.health_reason == "network_lost"

        # Block / Akamai / CAPTCHA
        blocked = catalog.record_scan_outcome(
            run.run_id,
            status="blocked",
            reason="cloudflare_turnstile",
            now_ms=stale_now + 120_000,
        )
        assert blocked.user_choice == USER_CHOICE_ACTIVE
        assert blocked.section == "live"
        assert blocked.health == HEALTH_BLOCKED
        assert blocked.health_reason == "cloudflare_turnstile"
        assert catalog.list_archived_runs() == []
        assert len(catalog.list_live_runs()) == 1


def test_pause_and_resume_keep_one_run_and_db(tmp_path: Path) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        run = catalog.create_run(movie_id="12345", city="chennai", title="Dune", now_ms=BASE_MS)
        _seed_show(run.db_path, show_key="show-1", first_ts=BASE_MS)

        catalog.record_heartbeat(run.run_id, now_ms=BASE_MS + 5_000)
        paused = catalog.pause_run(run.run_id, now_ms=BASE_MS + 10_000)
        assert paused.run_id == run.run_id
        assert paused.db_path == run.db_path
        assert paused.user_choice == USER_CHOICE_PAUSED
        assert paused.section == "live"

        # Pausing a BLOCKED run keeps BLOCKED health intact
        catalog.mark_blocked(run.run_id, reason="akamai", now_ms=BASE_MS + 15_000)
        paused_again = catalog.pause_run(run.run_id, now_ms=BASE_MS + 20_000)
        assert paused_again.health == HEALTH_BLOCKED
        assert paused_again.user_choice == USER_CHOICE_PAUSED

        resumed = catalog.resume_run(run.run_id, now_ms=BASE_MS + 60_000)
        assert resumed.run_id == run.run_id
        assert resumed.db_path == run.db_path
        assert resumed.user_choice == USER_CHOICE_ACTIVE
        assert len(catalog.list_runs()) == 1

        gaps = catalog.list_gaps(run.run_id)
        assert gaps[-1]["ended_at_ms"] == BASE_MS + 60_000

        with SeatTimelineStore(resumed.db_path) as store:
            assert len(store.list_shows()) == 1


def test_archive_then_continue_keeps_history_and_records_gap(tmp_path: Path) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        run = catalog.create_run(movie_id="12345", city="chennai", title="Dune", now_ms=BASE_MS)
        _seed_show(run.db_path, show_key="show-1", first_ts=BASE_MS, second_ts=BASE_MS + 60_000)

        archive_ts = BASE_MS + DAY_MS
        archived = catalog.archive_run(run.run_id, now_ms=archive_ts)
        assert archived.user_choice == USER_CHOICE_ARCHIVED
        assert archived.section == "archive"
        assert archived.archive_state == ARCHIVE_DONE
        assert archived.archived_at_ms == archive_ts

        continue_ts = archive_ts + 5 * DAY_MS
        continued = catalog.continue_run(run.run_id, now_ms=continue_ts)
        assert continued.run_id == run.run_id
        assert continued.db_path == run.db_path
        assert continued.user_choice == USER_CHOICE_ACTIVE
        assert continued.section == "live"
        assert continued.archived_at_ms is None

        gaps = catalog.list_gaps(run.run_id)
        assert any(g["started_at_ms"] == archive_ts and g["ended_at_ms"] == continue_ts for g in gaps)

        with SeatTimelineStore(continued.db_path) as store:
            assert len(store.list_shows()) == 1
            assert store._conn.execute("SELECT COUNT(*) FROM seat_keyframes").fetchone()[0] == 2


def test_archive_then_new_release_keeps_separate_runs_and_same_show_never_mixes(tmp_path: Path) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        old_run = catalog.create_run(
            movie_id="12345",
            city="chennai",
            title="Dune",
            start_date="2026-12-27",
            now_ms=BASE_MS,
        )
        # Same show_key/date/time in both releases
        _seed_show(
            old_run.db_path,
            show_key="palazzo|2026-12-27|19:00",
            movie_name="Dune Release 1",
            show_date="2026-12-27",
            show_time="07:00 PM",
            first_ts=BASE_MS,
            second_ts=BASE_MS + 60_000,
        )
        catalog.archive_run(old_run.run_id, now_ms=BASE_MS + DAY_MS)

        new_run = catalog.start_new_release(
            movie_id="12345",
            city="chennai",
            title="Dune",
            start_date="2027-02-01",
            previous_run_id=old_run.run_id,
            now_ms=BASE_MS + 35 * DAY_MS,
        )
        _seed_show(
            new_run.db_path,
            show_key="palazzo|2026-12-27|19:00",
            movie_name="Dune Release 2",
            show_date="2026-12-27",
            show_time="07:00 PM",
            first_ts=BASE_MS + 35 * DAY_MS,
        )

        assert new_run.run_id != old_run.run_id
        assert new_run.db_path != old_run.db_path
        assert catalog.get_run(old_run.run_id).user_choice == USER_CHOICE_ARCHIVED  # type: ignore[union-attr]
        assert catalog.get_run(new_run.run_id).user_choice == USER_CHOICE_ACTIVE  # type: ignore[union-attr]

        with SeatTimelineStore(old_run.db_path) as s_old, SeatTimelineStore(new_run.db_path) as s_new:
            old_shows = s_old.list_shows()
            new_shows = s_new.list_shows()
            assert len(old_shows) == 1 and old_shows[0]["movie_name"] == "Dune Release 1"
            assert len(new_shows) == 1 and new_shows[0]["movie_name"] == "Dune Release 2"
            assert s_old._conn.execute("SELECT COUNT(*) FROM seat_keyframes").fetchone()[0] == 2
            assert s_new._conn.execute("SELECT COUNT(*) FROM seat_keyframes").fetchone()[0] == 1

        related = catalog.get_related_runs(old_run.run_id)
        assert [r["run_id"] for r in related] == [new_run.run_id]


def test_duplicate_active_or_paused_key_never_duplicates(tmp_path: Path) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        active = catalog.create_run(movie_id="12345", city="chennai", title="Dune", now_ms=BASE_MS)
        decision = catalog.plan_add_movie(movie_id="12345", city="chennai", title="Dune", now_ms=BASE_MS)
        assert decision.action == "open_existing"
        assert decision.existing_run is not None
        assert decision.existing_run.run_id == active.run_id

        with pytest.raises(RunCatalogError):
            catalog.create_run(movie_id="12345", city="chennai", title="Dune", now_ms=BASE_MS)

        catalog.pause_run(active.run_id, now_ms=BASE_MS + 1000)
        paused_decision = catalog.plan_add_movie(
            link="https://www.district.in/movies/dune-movie-tickets-in-chennai-MV12345",
            title="Dune",
            now_ms=BASE_MS + 2000,
        )
        assert paused_decision.action == "open_existing"
        assert paused_decision.existing_run is not None
        assert paused_decision.existing_run.run_id == active.run_id

        with pytest.raises(RunCatalogError):
            catalog.create_run(movie_id="12345", city="chennai", title="Dune", now_ms=BASE_MS + 2000)
        assert len(catalog.list_runs()) == 1


def test_archived_key_suggests_continue_vs_new_release_without_auto_choosing(tmp_path: Path) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        r1 = catalog.create_run(movie_id="12345", city="chennai", title="Dune", now_ms=BASE_MS)
        catalog.record_scan_outcome(
            r1.run_id,
            status="ok",
            upcoming_shows_count=2,
            last_show_date="2026-12-30",
            now_ms=BASE_MS + HOUR_MS,
        )
        catalog.archive_run(r1.run_id, now_ms=BASE_MS + 2 * HOUR_MS)

        # Within 21 days -> suggest "continue" (still prompt_archived)
        d_recent = catalog.plan_add_movie(
            movie_id="12345",
            city="chennai",
            title="Dune",
            now_ms=BASE_MS + 10 * DAY_MS,
        )
        assert d_recent.action == "prompt_archived"
        assert d_recent.suggested_choice == "continue"
        assert len(d_recent.archived_runs) == 1
        assert d_recent.archived_runs[0].run_id == r1.run_id

        # Over 21 days past BOTH last_successful_scan_ms and last_show_date -> suggest "new_release"
        d_old = catalog.plan_add_movie(
            movie_id="12345",
            city="chennai",
            title="Dune",
            now_ms=BASE_MS + CONTINUE_SUGGESTION_WINDOW_MS + 10 * DAY_MS,
        )
        assert d_old.action == "prompt_archived"
        assert d_old.suggested_choice == "new_release"
        assert len(catalog.list_runs()) == 1


def test_same_title_different_mv_id_flagged_rerelease_and_linkable(tmp_path: Path) -> None:
    assert normalize_title("Dune: Part Three!") == "dune part three"
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        orig = catalog.create_run(
            movie_id="12345",
            city="chennai",
            title="Dune: Part Three",
            now_ms=BASE_MS,
        )
        decision = catalog.plan_add_movie(
            movie_id="67890",
            city="chennai",
            title="  dune part three!! ",
            now_ms=BASE_MS + DAY_MS,
        )
        assert decision.action == "create_new"
        assert decision.possible_rerelease is True
        assert [r.run_id for r in decision.related_candidates] == [orig.run_id]

        re_release = catalog.start_new_release(
            movie_id="67890",
            city="chennai",
            title="Dune Part Three",
            previous_run_id=orig.run_id,
            relation="rerelease",
            note="different MV id",
            now_ms=BASE_MS + DAY_MS,
        )
        assert re_release.db_path != orig.db_path
        assert [r["run_id"] for r in catalog.get_related_runs(re_release.run_id)] == [orig.run_id]
        assert [r["run_id"] for r in catalog.get_related_runs(orig.run_id)] == [re_release.run_id]


def test_empty_scan_archive_suggestion_thresholds_and_ignored_failures(tmp_path: Path) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        run = catalog.create_run(movie_id="12345", city="chennai", title="Dune", now_ms=BASE_MS)

        # 3 empty successful scans within 2 hours (< 24h) -> NO suggestion
        catalog.record_scan_outcome(run.run_id, status="ok", upcoming_shows_count=0, now_ms=BASE_MS)
        catalog.record_scan_outcome(run.run_id, status="ok", upcoming_shows_count=0, now_ms=BASE_MS + HOUR_MS)
        catalog.record_scan_outcome(run.run_id, status="ok", upcoming_shows_count=0, now_ms=BASE_MS + 2 * HOUR_MS)
        assert not catalog.should_suggest_archive(run.run_id)

        # Failed and blocked scans 30h later must NOT count or trigger suggestion
        catalog.record_scan_outcome(
            run.run_id, status="failed", reason="timeout", now_ms=BASE_MS + 30 * HOUR_MS
        )
        catalog.record_scan_outcome(
            run.run_id, status="blocked", reason="captcha", now_ms=BASE_MS + 31 * HOUR_MS
        )
        assert not catalog.should_suggest_archive(run.run_id)
        assert catalog.get_run(run.run_id).empty_scans_count == 3  # type: ignore[union-attr]
        assert catalog.get_run(run.run_id).user_choice == USER_CHOICE_ACTIVE  # type: ignore[union-attr]

        # 4th empty successful scan spanning >= 24h -> suggest True, still NOT auto-archived
        catalog.record_scan_outcome(
            run.run_id, status="ok", upcoming_shows_count=0, now_ms=BASE_MS + EMPTY_SCAN_MIN_SPAN_MS
        )
        suggestion = catalog.get_archive_suggestion(run.run_id)
        assert suggestion.suggest is True
        assert suggestion.empty_scans_count == 4
        assert catalog.get_run(run.run_id).user_choice == USER_CHOICE_ACTIVE  # type: ignore[union-attr]

        # Seeing an upcoming show resets the counter
        catalog.record_scan_outcome(
            run.run_id, status="ok", upcoming_shows_count=1, now_ms=BASE_MS + EMPTY_SCAN_MIN_SPAN_MS + HOUR_MS
        )
        assert not catalog.should_suggest_archive(run.run_id)
        assert catalog.get_run(run.run_id).empty_scans_count == 0  # type: ignore[union-attr]


def test_shows_ended_during_offline_gap_flagged_incomplete_without_guessing_seats(tmp_path: Path) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        run = catalog.create_run(movie_id="12345", city="chennai", title="Dune", now_ms=BASE_MS)
        show1_start = int(datetime(2026, 12, 27, 13, 0, tzinfo=IST).timestamp() * 1000)
        show2_start = int(datetime(2026, 12, 27, 22, 0, tzinfo=IST).timestamp() * 1000)
        _seed_show(
            run.db_path,
            show_key="show-ended-offline",
            show_date="2026-12-27",
            show_time="01:00 PM",
            first_ts=BASE_MS,
        )
        _seed_show(
            run.db_path,
            show_key="show-still-future",
            show_date="2026-12-27",
            show_time="10:00 PM",
            first_ts=BASE_MS,
        )

        # Offline from 11:00 to 16:00 covers show1 (13:00 + 30m grace), not show2 (22:00)
        gap_start = BASE_MS + HOUR_MS
        gap_end = show1_start + PAST_GRACE_MS + 2 * HOUR_MS
        assert gap_end < show2_start

        flagged = catalog.flag_shows_ended_during_gap(run.run_id, gap_start, gap_end, reason="power_cut")
        assert [f["show_key"] for f in flagged] == ["show-ended-offline"]
        assert flagged[0]["status_label"] == INCOMPLETE_SHOW_LABEL
        assert flagged[0]["incomplete_data"] == 1

        stored_flags = catalog.get_show_flags(run.run_id)
        assert len(stored_flags) == 1
        assert stored_flags[0]["show_key"] == "show-ended-offline"

        # SeatTimelineStore must NOT have extra guessed keyframes/transitions
        with SeatTimelineStore(run.db_path) as store:
            kf_count = store._conn.execute(
                "SELECT COUNT(*) FROM seat_keyframes WHERE show_key = 'show-ended-offline'"
            ).fetchone()[0]
            assert kf_count == 1


@pytest.mark.parametrize(
    "fail_phase",
    [
        ARCHIVE_PENDING,
        ARCHIVE_CHECKPOINTED,
        ARCHIVE_VACUUMED,
        ARCHIVE_VERIFIED,
        ARCHIVE_REPORT_BUILT,
    ],
)
def test_interrupted_archiving_at_every_phase_is_safely_recoverable(
    tmp_path: Path, fail_phase: str
) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        run = catalog.create_run(movie_id="12345", city="chennai", title="Dune", now_ms=BASE_MS)
        _seed_show(run.db_path, show_key="show-1", first_ts=BASE_MS, second_ts=BASE_MS + 60_000)

        report_calls: list[Path] = []

        def _builder(rec: object, db_path: Path, report_path: Path) -> Path:
            report_calls.append(report_path)
            report_path.write_text("<html>final</html>", encoding="utf-8")
            return report_path

        def _fail_at(phase: str) -> None:
            if phase == fail_phase:
                raise RuntimeError(f"simulated crash at {phase}")

        with pytest.raises(RuntimeError, match=f"simulated crash at {fail_phase}"):
            catalog.archive_run(
                run.run_id,
                report_builder=_builder,
                now_ms=BASE_MS + DAY_MS,
                _phase_hook=_fail_at,
            )

        mid = catalog.get_run(run.run_id)
        assert mid is not None
        assert mid.user_choice == USER_CHOICE_ACTIVE  # Never flipped prematurely
        assert mid.archive_state == fail_phase
        assert f"simulated crash at {fail_phase}" in mid.archive_error

        # Retry without interruption -> completes cleanly with zero data loss
        done = catalog.archive_run(
            run.run_id,
            report_builder=_builder,
            now_ms=BASE_MS + DAY_MS + 10_000,
        )
        assert done.user_choice == USER_CHOICE_ARCHIVED
        assert done.archive_state == ARCHIVE_DONE
        assert done.archive_error == ""
        assert done.report_path is not None and done.report_path.is_file()
        # Report built exactly once (even when interrupted right after REPORT_BUILT!)
        assert len(report_calls) == 1

        # Calling archive_run again is an idempotent no-op
        again = catalog.archive_run(run.run_id, report_builder=_builder, now_ms=BASE_MS + 2 * DAY_MS)
        assert again.user_choice == USER_CHOICE_ARCHIVED
        assert len(report_calls) == 1

        with SeatTimelineStore(done.db_path) as store:
            assert store._conn.execute("SELECT COUNT(*) FROM seat_keyframes").fetchone()[0] == 2
            assert store._conn.execute("SELECT COUNT(*) FROM seat_transitions").fetchone()[0] == 1


def test_archived_dbs_never_opened_by_active_run_loader(tmp_path: Path) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        active = catalog.create_run(movie_id="11111", city="chennai", title="Active Movie", now_ms=BASE_MS)
        paused = catalog.create_run(movie_id="22222", city="chennai", title="Paused Movie", now_ms=BASE_MS)
        catalog.pause_run(paused.run_id, now_ms=BASE_MS + 1000)
        archived = catalog.create_run(movie_id="33333", city="chennai", title="Old Movie", now_ms=BASE_MS)
        catalog.archive_run(archived.run_id, now_ms=BASE_MS + 2000)

        active_stores = catalog.open_active_run_stores()
        try:
            assert set(active_stores.keys()) == {active.run_id}
        finally:
            for s in active_stores.values():
                s.close()

        live_stores = catalog.open_active_run_stores(include_paused=True)
        try:
            assert set(live_stores.keys()) == {active.run_id, paused.run_id}
        finally:
            for s in live_stores.values():
                s.close()

        with pytest.raises(RunCatalogError, match="archived"):
            catalog.open_run_store(archived.run_id)


def test_readonly_import_copies_via_backup_leaves_source_untouched_and_matches_counts(
    tmp_path: Path,
) -> None:
    # Include spaces in directory name to verify Windows URI escaping
    src_dir = tmp_path / "source folder with spaces"
    src_dir.mkdir()
    src_db = src_dir / "seat_timeline.db"
    _seed_show(
        src_db,
        show_key="dune-show-1",
        movie_name="Dune: Part Two",
        show_date="2026-12-20",
        show_time="07:00 PM",
        first_ts=BASE_MS - 5 * DAY_MS,
        second_ts=BASE_MS - 4 * DAY_MS,
    )
    # Checkpoint source so .db holds all bytes cleanly before hashing
    conn = sqlite3.connect(str(src_db))
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    conn.execute("PRAGMA journal_mode=DELETE;")
    conn.close()

    before_hash = _sha256(src_db)
    before_bytes = src_db.read_bytes()

    result = import_existing_db(
        src_db,
        catalog_path=tmp_path / "multi" / "catalog.db",
        movie_id="54321",
        city="chennai",
        now_ms=BASE_MS,
    )
    after_hash = _sha256(src_db)

    assert before_hash == after_hash
    assert src_db.read_bytes() == before_bytes
    assert result.verified is True
    assert result.integrity_check == "ok"
    assert result.source_counts == result.dest_counts
    assert result.source_counts["show_meta"] == 1
    assert result.source_counts["seat_keyframes"] == 2
    assert result.source_counts["seat_transitions"] == 1
    assert result.first_show_date == "2026-12-20"
    assert result.last_show_date == "2026-12-20"
    assert result.run.title == "Dune: Part Two"
    assert result.dest_path != src_db
    assert result.dest_path.is_file()

    # Verify CLI invocation (`python -m src.run_catalog import`)
    cli_catalog = tmp_path / "cli_multi" / "catalog.db"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "src.run_catalog",
            "import",
            "--source",
            str(src_db),
            "--movie-id",
            "54321",
            "--city",
            "chennai",
            "--choice",
            "ARCHIVED",
            "--catalog",
            str(cli_catalog),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["verified"] is True
    assert payload["integrity_check"] == "ok"
    assert payload["user_choice"] == "ARCHIVED"
    assert payload["source_counts"] == payload["dest_counts"]
    assert _sha256(src_db) == before_hash


def test_task3_schema_hooks_present(tmp_path: Path) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        tables = {
            r[0]
            for r in catalog._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert {"schema_meta", "runs", "run_gaps", "related_runs", "run_show_flags", "run_page_loads"} <= tables
        cols = {r[1] for r in catalog._conn.execute("PRAGMA table_info(runs)").fetchall()}
        assert "cooldown_until_ms" in cols


def test_archive_retry_redoes_phases_when_run_db_changed(tmp_path: Path) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        run = catalog.create_run(
            title="Changed Mid Archive",
            link="https://www.district.in/movies/changed-movie-tickets-in-chennai-MV7777",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=BASE_MS,
        )
        seen: list[int] = []

        def _builder(_run, db_path: Path, target: Path) -> Path:
            conn = sqlite3.connect(str(db_path))
            try:
                seen.append(conn.execute("SELECT COUNT(*) FROM extra_snapshots").fetchone()[0])
            finally:
                conn.close()
            target.write_text(f"snapshots={seen[-1]}", encoding="utf-8")
            return target

        def _add_snapshot() -> None:
            conn = sqlite3.connect(str(run.db_path))
            try:
                with conn:
                    conn.execute("CREATE TABLE IF NOT EXISTS extra_snapshots (n INTEGER)")
                    conn.execute("INSERT INTO extra_snapshots VALUES (1)")
            finally:
                conn.close()

        def _boom(phase: str) -> None:
            if phase == "REPORT_BUILT":
                raise RuntimeError("power cut")

        _add_snapshot()
        with pytest.raises(RuntimeError):
            catalog.archive_run(run.run_id, report_builder=_builder, _phase_hook=_boom, now_ms=BASE_MS)
        _add_snapshot()
        done = catalog.archive_run(run.run_id, report_builder=_builder, now_ms=BASE_MS + 1000)
        assert done.user_choice == USER_CHOICE_ARCHIVED
        assert seen == [1, 2]
        assert Path(done.report_path).read_text(encoding="utf-8") == "snapshots=2"


def test_archive_crash_while_restarting_phases_still_redoes_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        run = catalog.create_run(
            title="Crash Window",
            link="https://www.district.in/movies/window-movie-tickets-in-chennai-MV7778",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=BASE_MS,
        )
        built: list[int] = []

        def _builder(_run, _db_path: Path, target: Path) -> Path:
            built.append(1)
            target.write_text("page", encoding="utf-8")
            return target

        def _boom(phase: str) -> None:
            if phase == "REPORT_BUILT":
                raise RuntimeError("power cut")

        with pytest.raises(RuntimeError):
            catalog.archive_run(run.run_id, report_builder=_builder, _phase_hook=_boom, now_ms=BASE_MS)
        conn = sqlite3.connect(str(run.db_path))
        with conn:
            conn.execute("CREATE TABLE later_data (n INTEGER)")
        conn.close()

        real_set = catalog._set_scan_state

        def _crash_after_fingerprint(run_id: str, **values) -> None:
            real_set(run_id, **values)
            raise RuntimeError("power cut after fingerprint")

        with monkeypatch.context() as patched:
            patched.setattr(catalog, "_set_scan_state", _crash_after_fingerprint)
            with pytest.raises(RuntimeError):
                catalog.archive_run(run.run_id, report_builder=_builder, now_ms=BASE_MS + 1000)
        catalog.archive_run(run.run_id, report_builder=_builder, now_ms=BASE_MS + 2000)
        assert len(built) == 2
