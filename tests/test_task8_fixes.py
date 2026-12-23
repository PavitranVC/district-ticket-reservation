"""Regression tests for Task 8 fixes: wake rate, crash loops, crash detection, held-seat crash, and pair_phone."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

import pair_phone
from src import district_bot as db
from src import pattern_tracker as pt
from src import seat_timeline as st
from src.config import load_config
from src.local_vault import load_vault_credentials, save_vault_credentials


IST = timezone(timedelta(hours=5, minutes=30))


def _make_cfg(tmp_path: Path, *, mode: str = "prod") -> object:
    cfg_path = tmp_path / f"config.{mode}.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mode": mode,
                "target": {
                    "movie_names": ["Dune: Part Three"],
                    "theatre_keywords": ["Palazzo"],
                    "preferred_time": "7:00 PM",
                    "format_strict": "IMAX",
                },
                "polling": {
                    "min_interval_seconds": 1.0,
                    "max_interval_seconds": 2.0,
                    "max_attempts": 10,
                    "auto_rebook_on_expire": True,
                },
                "safety": {"stop_at_checkout": True},
                "notifications": {
                    "ntfy_server": "https://ntfy.sh",
                    "ntfy_topic": "test-task8-topic",
                    "auth_key": "dtk_" + ("aa" * 32),
                    "strict_v2_only": True,
                },
                "browser": {
                    "profile_dir": str(tmp_path / "ff_profile"),
                    "headless": True,
                },
            }
        ),
        encoding="utf-8",
    )
    return load_config(cfg_path)


class _FakeClockStop(BaseException):
    """Sentinel raised by the fake clock once the simulated hour completes."""


class _FakeContext:
    async def close(self) -> None:
        return None


class _FakePage:
    def __init__(self, url: str = "https://www.district.in/movies/dune") -> None:
        self.url = url

    def is_closed(self) -> bool:
        return False

    async def goto(self, url: str, **_kw):
        self.url = url
        return SimpleNamespace(status=200)

    async def reload(self, **_kw):
        return SimpleNamespace(status=200)

    async def inner_text(self, *_a, **_kw):
        return "Dune"

    async def evaluate(self, *_a, **_kw):
        return ""

    async def wait_for_load_state(self, *_a, **_kw):
        return None

    def locator(self, *_a, **_kw):
        class _Loc:
            @property
            def first(self):
                return self

            async def scroll_into_view_if_needed(self):
                return None

            async def click(self):
                return None

            async def inner_text(self, *_a, **_kw):
                return "Dune"

            async def count(self):
                return 1

        return _Loc()


class _FakePW:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


# ---------------------------------------------------------------------------
# 1. Seat sweep wake rate on fake clock with UNCHANGED seat maps
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("show_count", [1, 5, 10, 16])
def test_run_palazzo_seat_sweep_wake_rate_unchanged_maps(
    tmp_path: Path, monkeypatch, show_count: int
) -> None:
    cfg = _make_cfg(tmp_path)
    db_path = tmp_path / f"seat_{show_count}.db"

    start_dt = datetime(2026, 12, 27, 10, 0, tzinfo=IST)
    target_dt = start_dt + timedelta(hours=8)  # target within 24h
    start_ms = int(start_dt.timestamp() * 1000)
    end_ms = start_ms + 3600_000  # exactly 1 simulated hour
    clock_ms = start_ms

    # Target show is show 0; remaining shows are non-target open shows within 24h.
    shows = []
    for idx in range(show_count):
        show_dt = target_dt + timedelta(minutes=idx * 30)
        date_str = show_dt.date().isoformat()
        time_str = show_dt.strftime("%I:%M %p").lstrip("0")
        shows.append(
            {
                "show_key": f"palazzo-{idx}",
                "theatre_name": "Palazzo Forum Vijaya Mall",
                "movie_name": "Dune: Part Three",
                "format_label": "IMAX",
                "show_date": date_str,
                "show_time": time_str,
                "seat_url": f"https://www.district.in/seat-layout/show-{idx}",
                "status": "OPEN",
                # Intentionally omit last_seen_ms to mirror real _collect_palazzo_show_links output!
            }
        )

    target_date_str = shows[0]["show_date"]
    target_time_str = shows[0]["show_time"]
    target_key = shows[0]["show_key"]

    unchanged_seats = [
        {"seat_id": "E10", "row_label": "E", "seat_number": 10, "status": "open"},
        {"seat_id": "E11", "row_label": "E", "seat_number": 11, "status": "booked"},
    ]

    sweep_wake_times_ms: list[int] = []
    read_times_ms: list[tuple[str, int]] = []

    async def fake_collect(_page, _cfg, _movie_url):
        sweep_wake_times_ms.append(clock_ms)
        return "Dune: Part Three", [dict(s) for s in shows]

    async def fake_read_readonly(_page, seat_url: str):
        nonlocal clock_ms
        # Identify show by URL suffix.
        idx = int(seat_url.rsplit("-", 1)[-1])
        sk = f"palazzo-{idx}"
        read_times_ms.append((sk, clock_ms))
        return list(unchanged_seats), "top"

    async def fake_sleep(seconds: float) -> None:
        nonlocal clock_ms
        clock_ms += int(round(max(0.0, seconds) * 1000))
        if clock_ms >= end_ms:
            raise _FakeClockStop()

    monkeypatch.setattr(st, "_now_ms", lambda: clock_ms)
    monkeypatch.setattr(st, "async_playwright", lambda: _FakePW())
    monkeypatch.setattr(st, "_launch_firefox_context", lambda _p, _cfg: _async_val(_FakeContext()))
    monkeypatch.setattr(st, "_get_primary_page", lambda _c, _cfg: _async_val(_FakePage()))
    monkeypatch.setattr(st, "_discover_movie_url", lambda _p, _cfg: _async_val("https://www.district.in/movies/dune"))
    monkeypatch.setattr(st, "_collect_palazzo_show_links", fake_collect)
    monkeypatch.setattr(st, "_read_seat_map_readonly", fake_read_readonly)
    monkeypatch.setattr(st, "get_vault_mtime_ns", lambda: 0)
    monkeypatch.setattr(st, "load_vault_if_changed", lambda m: (None, m))
    monkeypatch.setattr(st.asyncio, "sleep", fake_sleep)

    with pytest.raises(_FakeClockStop):
        asyncio.run(
            st.run_palazzo_seat_sweep(
                cfg,
                db_path=db_path,
                once=False,
                alert_show_date=target_date_str,
                alert_show_time=target_time_str,
            )
        )

    sweeps_per_hour = len(sweep_wake_times_ms)
    reads_per_hour = len(read_times_ms)
    target_reads = [ts for sk, ts in read_times_ms if sk == target_key]
    assert len(target_reads) >= 2
    max_target_gap_s = max(b - a for a, b in zip(target_reads, target_reads[1:])) / 1000.0

    print(
        f"[WAKE_STATS] shows={show_count} sweeps/hr={sweeps_per_hour} "
        f"reads/hr={reads_per_hour} max_target_gap_s={max_target_gap_s:.1f}"
    )
    assert sweeps_per_hour <= 30, f"shows={show_count}: {sweeps_per_hour} sweeps/hr > 30"
    assert reads_per_hour <= 36, f"shows={show_count}: {reads_per_hour} reads/hr > 36"
    assert max_target_gap_s <= 360.0, f"shows={show_count}: max target gap {max_target_gap_s:.1f}s > 360s"


async def _async_val(val):
    return val


# ---------------------------------------------------------------------------
# 2. Crash loop & alert storm in all 3 loops + 30m DB cooldown on seat sweep
# ---------------------------------------------------------------------------
def test_seat_sweep_crash_loop_exits_after_3_crashes_one_alert_and_30m_db_cooldown(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _make_cfg(tmp_path)
    db_path = tmp_path / "crash_seat.db"
    clock_ms = 1_800_000_000_000
    alerts: list[dict] = []
    launch_count = 0

    async def fake_launch(_p, _cfg):
        nonlocal launch_count
        launch_count += 1
        return _FakeContext()

    async def fake_collect(_page, _cfg, _movie_url):
        raise RuntimeError("Target page, context or browser has been closed")

    async def fake_send(_notif_cfg, payload, **_kw):
        alerts.append(payload)

    async def fake_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(st, "_now_ms", lambda: clock_ms)
    monkeypatch.setattr(st, "async_playwright", lambda: _FakePW())
    monkeypatch.setattr(st, "_launch_firefox_context", fake_launch)
    monkeypatch.setattr(st, "_get_primary_page", lambda _c, _cfg: _async_val(_FakePage()))
    monkeypatch.setattr(st, "_discover_movie_url", lambda _p, _cfg: _async_val("https://www.district.in/movies/dune"))
    monkeypatch.setattr(st, "_collect_palazzo_show_links", fake_collect)
    monkeypatch.setattr(st, "send_all_notifications", fake_send)
    monkeypatch.setattr(st, "get_vault_mtime_ns", lambda: 0)
    monkeypatch.setattr(st, "load_vault_if_changed", lambda m: (None, m))
    monkeypatch.setattr(st.asyncio, "sleep", fake_sleep)

    # First run: every relaunch opens, then crashes.
    with pytest.raises(SystemExit) as exc1:
        asyncio.run(st.run_palazzo_seat_sweep(cfg, db_path=db_path, once=False))
    assert exc1.value.code != 0
    assert len(alerts) == 1
    assert launch_count == 3  # initial open + 2 relaunches; exits on 3rd crash in a row

    # Immediate restart (launcher restarts process 1 minute later): no second alert!
    clock_ms += 60_000
    with pytest.raises(SystemExit) as exc2:
        asyncio.run(st.run_palazzo_seat_sweep(cfg, db_path=db_path, once=False))
    assert exc2.value.code != 0
    assert len(alerts) == 1

    # After 31 minutes, a new crash episode may send an alert again.
    clock_ms += 31 * 60_000
    with pytest.raises(SystemExit) as exc3:
        asyncio.run(st.run_palazzo_seat_sweep(cfg, db_path=db_path, once=False))
    assert exc3.value.code != 0
    assert len(alerts) == 2


def test_pattern_tracker_crash_loop_exits_after_3_crashes_one_alert(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _make_cfg(tmp_path)
    alerts: list[dict] = []
    launch_count = 0

    async def fake_launch(_p, _cfg):
        nonlocal launch_count
        launch_count += 1
        return _FakeContext()

    async def fake_collect(*_a, **_kw):
        raise RuntimeError("Page crashed")

    async def fake_send(_notif_cfg, payload, **_kw):
        alerts.append(payload)

    async def fake_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(pt, "async_playwright", lambda: _FakePW())
    monkeypatch.setattr(pt, "_launch_firefox_context", fake_launch)
    monkeypatch.setattr(pt, "_get_primary_page", lambda _c, _cfg: _async_val(_FakePage()))
    monkeypatch.setattr(pt, "_discover_movie_url", lambda _p, _cfg: _async_val("https://www.district.in/movies/dune"))
    monkeypatch.setattr(pt, "collect_movie_dates_and_sessions", fake_collect)
    monkeypatch.setattr(pt, "send_all_notifications", fake_send)
    monkeypatch.setattr(pt.asyncio, "sleep", fake_sleep)

    with pytest.raises(SystemExit) as exc:
        asyncio.run(pt.run_pattern_tracker(cfg, once=False, logs_dir=tmp_path / "logs"))
    assert exc.value.code != 0
    assert len(alerts) == 1
    assert launch_count == 3


def test_booking_loop_crash_loop_exits_after_3_crashes_one_alert(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _make_cfg(tmp_path)
    alerts: list[dict] = []
    launch_count = 0

    async def fake_launch(_p, _cfg):
        nonlocal launch_count
        launch_count += 1
        return _FakeContext()

    async def fake_ensure_date(*_a, **_kw):
        raise RuntimeError("Target crashed")

    async def fake_dispatch(_cfg, payload):
        alerts.append(payload)

    async def fake_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(db, "async_playwright", lambda: _FakePW())
    monkeypatch.setattr(db, "_launch_firefox_context", fake_launch)
    monkeypatch.setattr(db, "_get_primary_page", lambda _c, _cfg: _async_val(_FakePage()))
    monkeypatch.setattr(db, "_discover_movie_url", lambda _p, _cfg: _async_val("https://www.district.in/movies/dune"))
    monkeypatch.setattr(db, "_ensure_target_date_selected", fake_ensure_date)
    monkeypatch.setattr(db, "_handle_captcha_if_present", lambda *_a, **_kw: _async_val(False))
    monkeypatch.setattr(db, "_dispatch_notifications", fake_dispatch)
    monkeypatch.setattr(db.asyncio, "sleep", fake_sleep)

    with pytest.raises(SystemExit) as exc:
        asyncio.run(db.run_booking_loop(cfg, once=False, wait_on_lock=True))
    assert exc.value.code != 0
    assert len(alerts) == 1
    assert launch_count == 3


# ---------------------------------------------------------------------------
# 3. is_browser_closed_error recognizes crashed variants even when is_closed()==False
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("msg", ["Page crashed", "Target crashed", "Browser crashed"])
def test_is_browser_closed_error_recognizes_crash_messages_when_page_not_closed(msg: str) -> None:
    open_page = _FakePage()
    assert open_page.is_closed() is False
    assert db.is_browser_closed_error(RuntimeError(msg), page=open_page) is True


@pytest.mark.parametrize("msg", ["page crashed", "target crashed", "browser crashed"])
def test_booking_loop_crash_during_seat_hold_alerts_and_stops(
    tmp_path: Path, monkeypatch, msg: str
) -> None:
    cfg = _make_cfg(tmp_path)
    alerts: list[dict] = []
    launch_count = 0

    async def fake_launch(_p, _cfg):
        nonlocal launch_count
        launch_count += 1
        return _FakeContext()

    async def fake_find_shows(*_a, **_kw):
        cand = SimpleNamespace(theatre_name="Palazzo", time_text="7:00 PM", format_text="IMAX", dom_index=0, href="")
        return [SimpleNamespace(candidate=cand, delta_minutes=0)]

    async def fake_seats(*_a, **_kw):
        seat = SimpleNamespace(label="E10", row_label="E", seat_number=10, tier_label="Prime", dom_id="E10")
        winner = SimpleNamespace(seat=seat, zone_name="center", priority_tier=1, row_ratio=0.5, col_ratio=0.5, score=100.0)
        return SimpleNamespace(winner=winner, available_seats_seen=1, excluded_tier_count=0, excluded_wall_count=0)

    async def fake_hold_monitor(*_a, **_kw):
        raise RuntimeError(msg)

    async def fake_dispatch(_cfg, payload):
        alerts.append(payload)

    monkeypatch.setattr(db, "async_playwright", lambda: _FakePW())
    monkeypatch.setattr(db, "_launch_firefox_context", fake_launch)
    monkeypatch.setattr(db, "_get_primary_page", lambda _c, _cfg: _async_val(_FakePage()))
    monkeypatch.setattr(db, "_discover_movie_url", lambda _p, _cfg: _async_val("https://www.district.in/movies/dune"))
    monkeypatch.setattr(db, "_ensure_target_date_selected", lambda *_a, **_kw: _async_val((True, "2026-12-27")))
    monkeypatch.setattr(db, "_find_matching_showtimes", fake_find_shows)
    monkeypatch.setattr(db, "_extract_and_score_seats", fake_seats)
    monkeypatch.setattr(db, "_proceed_to_checkout_stop", lambda *_a, **_kw: _async_val((True, "Locked")))
    monkeypatch.setattr(db, "_monitor_checkout_hold", fake_hold_monitor)
    monkeypatch.setattr(db, "_save_screenshot", lambda *_a, **_kw: _async_val(None))
    monkeypatch.setattr(db, "extract_checkout_hold_seconds", lambda *_a, **_kw: _async_val(300))
    monkeypatch.setattr(db, "_wait_for_dom_event", lambda *_a, **_kw: _async_val(None))
    monkeypatch.setattr(db, "_handle_optional_seat_count_prompt", lambda *_a, **_kw: _async_val(None))
    monkeypatch.setattr(db, "_handle_captcha_if_present", lambda *_a, **_kw: _async_val(False))
    monkeypatch.setattr(db, "_dispatch_notifications", fake_dispatch)
    monkeypatch.setattr(db.asyncio, "sleep", lambda *_a, **_kw: _async_val(None))

    res = asyncio.run(db.run_booking_loop(cfg, wait_on_lock=True))
    assert res.success is False
    assert launch_count == 1
    assert any("urgent" in str(a.priority).lower() for a in alerts)


# ---------------------------------------------------------------------------
# 4. _proceed_to_checkout_stop: crash after click alerts urgent & stops; before click relaunches
# ---------------------------------------------------------------------------
def _make_proceed_harness(monkeypatch, tmp_path: Path, *, crash_when: str):
    cfg = _make_cfg(tmp_path)
    cfg.polling.max_attempts = 2
    alerts: list[dict] = []
    launch_count = 0
    proceed_clicks = 0

    class _ProceedLocator:
        @property
        def first(self):
            return self

        async def scroll_into_view_if_needed(self):
            return None

        async def click(self):
            nonlocal proceed_clicks
            if self._is_proceed:
                proceed_clicks += 1
            return None

        async def inner_text(self, *_a, **_kw):
            return "Dune"

        async def count(self):
            return 1

        def __init__(self, is_proceed: bool = False):
            self._is_proceed = is_proceed

    class _ProceedPage(_FakePage):
        def locator(self, selector: str, *_a, **_kw):
            return _ProceedLocator(is_proceed=("data-bot-proceed" in selector))

        async def evaluate(self, script: str, *_a, **_kw):
            if "rate_limit" in script:
                return {"rate_limit": False, "empty_hydration": False}
            if "data-bot-proceed" in script:
                if crash_when == "before_click" and launch_count == 1:
                    raise RuntimeError("Page crashed")
                return "Proceed"
            if "hasLoginModal" in script:
                if crash_when == "after_click":
                    raise RuntimeError("Page crashed")
                return {
                    "url": "https://www.district.in/checkout",
                    "hasLoginModal": False,
                    "inlineError": None,
                    "isCheckout": True,
                    "hasSafeNext": False,
                    "safeNextText": "",
                }
            return ""

    async def fake_launch(_p, _cfg):
        nonlocal launch_count
        launch_count += 1
        return _FakeContext()

    async def fake_find_shows(*_a, **_kw):
        cand = SimpleNamespace(theatre_name="Palazzo", time_text="7:00 PM", format_text="IMAX", dom_index=0, href="")
        return [SimpleNamespace(candidate=cand, delta_minutes=0)]

    async def fake_seats(*_a, **_kw):
        seat = SimpleNamespace(label="E10", row_label="E", seat_number=10, tier_label="Prime", dom_id="E10")
        winner = SimpleNamespace(seat=seat, zone_name="center", priority_tier=1, row_ratio=0.5, col_ratio=0.5, score=100.0)
        return SimpleNamespace(winner=winner, available_seats_seen=1, excluded_tier_count=0, excluded_wall_count=0)

    async def fake_dispatch(_cfg, payload):
        alerts.append(payload)

    monkeypatch.setattr(db, "async_playwright", lambda: _FakePW())
    monkeypatch.setattr(db, "_launch_firefox_context", fake_launch)
    monkeypatch.setattr(db, "_get_primary_page", lambda _c, _cfg: _async_val(_ProceedPage()))
    monkeypatch.setattr(db, "_discover_movie_url", lambda _p, _cfg: _async_val("https://www.district.in/movies/dune"))
    monkeypatch.setattr(db, "_ensure_target_date_selected", lambda *_a, **_kw: _async_val((True, "2026-12-27")))
    monkeypatch.setattr(db, "_find_matching_showtimes", fake_find_shows)
    monkeypatch.setattr(db, "_extract_and_score_seats", fake_seats)
    monkeypatch.setattr(db, "_save_screenshot", lambda *_a, **_kw: _async_val(None))
    monkeypatch.setattr(db, "extract_checkout_hold_seconds", lambda *_a, **_kw: _async_val(300))
    monkeypatch.setattr(db, "_wait_for_dom_event", lambda *_a, **_kw: _async_val(None))
    monkeypatch.setattr(db, "_handle_optional_seat_count_prompt", lambda *_a, **_kw: _async_val(None))
    monkeypatch.setattr(db, "_handle_captcha_if_present", lambda *_a, **_kw: _async_val(False))
    monkeypatch.setattr(db, "_dispatch_notifications", fake_dispatch)
    monkeypatch.setattr(db.asyncio, "sleep", lambda *_a, **_kw: _async_val(None))

    return cfg, alerts, lambda: launch_count, lambda: proceed_clicks


def test_crash_after_proceed_click_sends_one_urgent_alert_and_stops(
    tmp_path: Path, monkeypatch
) -> None:
    cfg, alerts, get_launches, get_clicks = _make_proceed_harness(
        monkeypatch, tmp_path, crash_when="after_click"
    )
    res = asyncio.run(db.run_booking_loop(cfg, wait_on_lock=False))
    assert res.success is False
    assert get_clicks() == 1
    assert get_launches() == 1  # NO relaunch
    assert len(alerts) == 1
    combined = f"{alerts[0].plain_title} {alerts[0].plain_body}".lower()
    assert "seat may be held" in combined
    assert "check district now" in combined
    assert alerts[0].priority == "urgent"


def test_crash_before_proceed_click_relaunches_normally(
    tmp_path: Path, monkeypatch
) -> None:
    cfg, alerts, get_launches, get_clicks = _make_proceed_harness(
        monkeypatch, tmp_path, crash_when="before_click"
    )
    res = asyncio.run(db.run_booking_loop(cfg, wait_on_lock=False))
    assert res.success is True  # relaunched on crash #1, succeeded on attempt #2
    assert get_launches() == 2
    assert get_clicks() == 1
    assert any("Browser crashed" in str(a.plain_title) for a in alerts)
    assert not any("seat may be held" in str(a.plain_title).lower() for a in alerts)


# ---------------------------------------------------------------------------
# 5. pair_phone.py vault preservation, server change token drop, corrupt vault, help text
# ---------------------------------------------------------------------------
def test_pair_phone_preserves_vault_topic_server_and_token_and_drops_on_server_change(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    vault_file = tmp_path / "vault.dpapi"
    monkeypatch.setenv("DISTRICT_VAULT_PATH", str(vault_file))

    cfg_path = tmp_path / "config.prod.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mode": "prod",
                "target": {"movie_names": ["Dune"]},
                "notifications": {"ntfy_server": "https://ntfy.sh", "ntfy_topic": "cfg-fallback-topic"},
            }
        ),
        encoding="utf-8",
    )

    old_key = "dtk_" + ("11" * 32)
    new_key = "dtk_" + ("22" * 32)
    save_vault_credentials(
        topic="vault-kept-topic",
        key=old_key,
        server="https://ntfy.one.example",
        ntfy_token="tk_old_token",
        path=vault_file,
    )

    adb_calls: list[dict] = []
    monkeypatch.setattr(pair_phone, "find_adb_executable", lambda: "adb.exe")
    monkeypatch.setattr(
        pair_phone,
        "list_adb_devices",
        lambda _adb: [pair_phone.AdbDevice(serial="MOTO", state="device")],
    )

    def fake_provision(_adb: str, _serial: str, **kwargs):
        adb_calls.append(dict(kwargs))
        return True, "ok"

    monkeypatch.setattr(pair_phone, "provision_android_via_adb", fake_provision)

    # A) No --topic, no --random-topic, no --server -> keeps vault topic, server, and token everywhere.
    rc = pair_phone.main(["--key", new_key, "--configs", str(cfg_path)])
    assert rc == 0
    saved = load_vault_credentials(vault_file)
    assert saved["topic"] == "vault-kept-topic"
    assert saved["server"] == "https://ntfy.one.example"
    assert saved["ntfy_token"] == "tk_old_token"
    assert adb_calls[-1] == {
        "topic": "vault-kept-topic",
        "auth_key": new_key,
        "server": "https://ntfy.one.example",
        "ntfy_token": "tk_old_token",
    }
    out_a = capsys.readouterr().out
    json_line_a = next(line.strip() for line in out_a.splitlines() if line.strip().startswith("{"))
    assert json.loads(json_line_a) == {
        "v": 2,
        "topic": "vault-kept-topic",
        "key": new_key,
        "server": "https://ntfy.one.example",
        "ntfy_token": "tk_old_token",
    }

    # B) --server changes server without --ntfy-token -> drops old token everywhere.
    rc = pair_phone.main(["--key", new_key, "--server", "https://ntfy.two.example", "--configs", str(cfg_path)])
    assert rc == 0
    saved_b = load_vault_credentials(vault_file)
    assert saved_b["topic"] == "vault-kept-topic"
    assert saved_b["server"] == "https://ntfy.two.example"
    assert saved_b["ntfy_token"] is None
    assert adb_calls[-1] == {
        "topic": "vault-kept-topic",
        "auth_key": new_key,
        "server": "https://ntfy.two.example",
    }
    out_b = capsys.readouterr().out
    json_line_b = next(line.strip() for line in out_b.splitlines() if line.strip().startswith("{"))
    assert json.loads(json_line_b) == {
        "v": 2,
        "topic": "vault-kept-topic",
        "key": new_key,
        "server": "https://ntfy.two.example",
    }

    # C) --server changes server WITH --ntfy-token -> uses new token everywhere.
    rc = pair_phone.main([
        "--key", new_key,
        "--server", "https://ntfy.three.example",
        "--ntfy-token", "tk_new_token",
        "--configs", str(cfg_path),
    ])
    assert rc == 0
    saved_c = load_vault_credentials(vault_file)
    assert saved_c["server"] == "https://ntfy.three.example"
    assert saved_c["ntfy_token"] == "tk_new_token"
    assert adb_calls[-1]["ntfy_token"] == "tk_new_token"
    out_c = capsys.readouterr().out
    json_line_c = next(line.strip() for line in out_c.splitlines() if line.strip().startswith("{"))
    assert json.loads(json_line_c)["ntfy_token"] == "tk_new_token"


def test_pair_phone_unreadable_vault_errors_unless_topic_flag_given(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    corrupt_vault = tmp_path / "corrupt.dpapi"
    corrupt_vault.write_bytes(b"corrupt-bytes")
    monkeypatch.setenv("DISTRICT_VAULT_PATH", str(corrupt_vault))

    rc = pair_phone.main(["--no-adb"])
    assert rc != 0
    err = capsys.readouterr().err
    assert "could not be read" in err.lower()
    assert "--topic" in err or "--random-topic" in err

    # Providing --topic allows replacing the unreadable vault.
    rc2 = pair_phone.main(["--topic", "recovered-topic", "--no-adb", "--hide-import"])
    assert rc2 == 0
    assert load_vault_credentials(corrupt_vault)["topic"] == "recovered-topic"


def test_pair_phone_help_text_updated() -> None:
    help_text = pair_phone.build_parser().format_help().lower()
    assert "update python bot configs" not in help_text
    assert "config json files to update" not in help_text
    assert "vault" in help_text
    assert "no-op" in help_text
    assert "not modified" in help_text
