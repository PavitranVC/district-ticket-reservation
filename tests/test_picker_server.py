"""[Multi 9] local picker: real server on 127.0.0.1, real catalog and runner, fake pages."""

from __future__ import annotations

import asyncio
import http.client
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import track_movies as tm
from src.multi_sweep import MultiSweepRunner
from src.picker_server import (
    IDLE_STOP_MS,
    MAX_BODY_BYTES,
    PickerError,
    PickerServer,
    run_picker,
    title_from_link,
)
from src.run_catalog import RunCatalog
from src.watchlist import load_watchlist, save_watchlist, watchlist_lock
from tests.test_multi_sweep import FakeClock, _make_cfg, _make_entry

MIN = 60_000
SAT, SUN = "2026-12-26", "2026-12-27"
PALAZZO, GALAXY = "PVR Palazzo", "Galaxy Cinema"
NEW_LINK = "https://www.district.in/movies/brand-new-film-movie-tickets-in-chennai-MV7777"


def _show(key: str, theatre: str, day: str, at: str = "18:00", fmt: str = "IMAX 2D") -> dict[str, Any]:
    return {
        "show_key": key, "theatre_name": theatre, "show_date": day, "show_time": at,
        "format_label": fmt, "is_available": True,
        "seat_url": "https://www.district.in/movies/seat-layout/secret-" + key,
    }


SHOWS = [
    _show("sat-p", PALAZZO, SAT),
    _show("sun-g", GALAXY, SUN),
    _show("old", PALAZZO, "2026-12-24", "06:00"),
]


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.paths = tm.TrackerPaths.under(tmp_path)
        self.paths.multi_dir.mkdir(parents=True)
        self.clock = FakeClock()
        self.loads: list[str] = []
        self.gate = threading.Event()
        self.gate.set()
        self.fail_load = False
        self.launcher = tm.MultiMovieLauncher(
            self.paths, clock_ms=self.clock, page_loader=self._load,
            sleep_fn=lambda s: self.clock.advance_ms(int(s * 1000) + 1),
            print_fn=lambda _m: None,
        )
        with self.catalog() as catalog:
            self.run, self.entry = _make_entry(
                catalog, movie_id="9001", slug="picker", title="Picker Movie", theatres=(PALAZZO,),
                dates=(SAT,), time_range={"start": "00:00", "end": "23:59"},
            )
            self.save_listing(catalog, SHOWS)
        save_watchlist([self.entry], self.paths.watchlist_path)
        self.service = self.launcher.build_picker_service()

    def catalog(self) -> RunCatalog:
        return self.launcher._open_catalog()

    def save_listing(self, catalog: RunCatalog, shows: list[dict[str, Any]]) -> None:
        catalog.save_listing(
            self.entry.key, shows, read_dates={s["show_date"] for s in shows}, now_ms=self.clock()
        )

    def _load(self, parsed: Any, _now: int) -> dict[str, Any]:
        self.loads.append(parsed.key)
        assert self.gate.wait(10)
        if self.fail_load:
            raise RuntimeError("boom")
        return {"title": "Loaded Title", "theatres": [], "formats": []}

    def body(self, **changes: Any) -> dict[str, Any]:
        listing = self.service.listing(self.run.run_id)
        return {
            "run_id": self.run.run_id, "version": listing["version"], **listing["choices"], **changes
        }

    def load_count(self) -> int:
        with self.catalog() as catalog:
            return catalog.count_recent_page_loads(self.clock())

    def block(self) -> int:
        with self.catalog() as catalog:
            return catalog.record_global_block("captcha", now_ms=self.clock()).block_until_ms


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


@pytest.fixture
def server(rig: Rig):
    srv = PickerServer(rig.service)
    thread = threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _request(
    server: PickerServer, method: str, path: str, *, body: Any = None,
    token: str | None = "right", headers: dict[str, str] | None = None,
) -> tuple[int, Any, dict[str, str]]:
    port = server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    send = {"Host": f"127.0.0.1:{port}"}
    if token is not None:
        send["X-Picker-Token"] = server.token if token == "right" else token
    raw = None
    if method == "POST":
        raw = body if isinstance(body, bytes) else json.dumps(body or {}).encode()
        send.update({"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json",
                     "Content-Length": str(len(raw))})
    send.update(headers or {})
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for name, value in send.items():
        if value is not None:
            conn.putheader(name, value)
    conn.endheaders(raw)
    response = conn.getresponse()
    data = response.read()
    conn.close()
    if response.headers.get_content_type() == "application/json":
        data = json.loads(data)
    return response.status, data, dict(response.headers)


@pytest.mark.parametrize("token", [None, "", "wrong"])
def test_every_api_call_needs_the_token(rig: Rig, server: PickerServer, token: str | None) -> None:
    for path in ("/api/movies", "/api/status", f"/api/listing?run_id={rig.run.run_id}"):
        assert _request(server, "GET", path, token=token)[0] == 401
    for path in ("/api/save", "/api/preview", "/api/refresh", "/api/add", "/api/close"):
        assert _request(server, "POST", path, token=token)[0] == 401
    assert not server.stop_event.is_set() and rig.loads == []
    assert _request(server, "GET", "/api/movies")[0] == 200


def test_bad_host_and_origin_are_refused(server: PickerServer) -> None:
    port = server.server_address[1]
    for host in ("evil.example", f"127.0.0.1:{port + 1}", "127.0.0.1", None):
        assert _request(server, "GET", "/api/movies", headers={"Host": host})[0] == 403
        assert _request(server, "GET", "/", headers={"Host": host})[0] == 403
    for origin in ("http://evil.example", "null", f"http://localhost:{port}"):
        assert _request(server, "GET", "/api/movies", headers={"Origin": origin})[0] == 403
        assert _request(server, "POST", "/api/close", headers={"Origin": origin})[0] == 403
    assert _request(server, "POST", "/api/close", headers={"Origin": None})[0] == 403
    assert not server.stop_event.is_set()
    local = {"Host": f"localhost:{port}", "Origin": f"http://localhost:{port}"}
    assert _request(server, "GET", "/api/movies", headers=local)[0] == 200


def test_oversized_and_invalid_requests_are_refused(rig: Rig, server: PickerServer) -> None:
    big = {"Content-Length": str(MAX_BODY_BYTES + 1)}
    assert _request(server, "POST", "/api/save", body=b"", headers=big)[0] == 413
    assert _request(server, "POST", "/api/save", body=b"{}", headers={"Content-Type": "text/plain"})[0] == 415
    for raw in (b"not json", b"[1]", b"[" * 100_000):
        assert _request(server, "POST", "/api/save", body=raw)[0] == 400
    assert _request(server, "POST", "/api/save", body=b"", headers={"Content-Length": None})[0] == 411
    assert _request(server, "PUT", "/api/save")[0] == 501
    before = rig.paths.watchlist_path.read_bytes()
    bad: list[tuple[str, Any]] = [
        ("picks", ["invented"]), ("skips", ["invented"]), ("picks", ["old"]), ("picks", "sat-p"),
        ("picks", ["x" * 501]), ("follows", [{"theatres": ["Nowhere"]}]),
        ("follows", [{"formats": ["4DX"]}]), ("follows", [{}] * 31), ("must_have_show", "invented"),
        ("wanted_rows", []), ("seats_together", 99), ("alert_style", "siren"),
        ("seat_number_range", {"min": 1, "max": 10**9}),
    ]
    for field, value in bad:
        status, data, _ = _request(server, "POST", "/api/save", body=rig.body(**{field: value}))
        assert status == 400 and field.split("_")[0] in data["error"], (field, value, data)
    for extra in ("link", "title", "key"):
        assert _request(server, "POST", "/api/save", body=rig.body(**{extra: "x"}))[0] == 400
    assert _request(server, "POST", "/api/save", body=rig.body(run_id="nope"))[0] == 404
    assert rig.paths.watchlist_path.read_bytes() == before


def test_static_files_headers_and_no_private_data(rig: Rig, server: PickerServer) -> None:
    for path in ("/", "/app.js", "/style.css"):
        status, data, headers = _request(server, "GET", path, token=None)
        assert status == 200 and server.token.encode() not in data
        assert "default-src 'none'" in headers["Content-Security-Policy"]
        assert headers["Cache-Control"] == "no-store" and headers["X-Content-Type-Options"] == "nosniff"
        assert not any(k.lower().startswith("access-control") for k in headers)
    for path in ("/index.html", "/../picker_server.py", "/%2e%2e/picker_server.py", "/favicon.ico"):
        assert _request(server, "GET", path)[0] == 404
    status, data, _ = _request(server, "GET", f"/api/listing?run_id={rig.run.run_id}")
    text = json.dumps(data)
    assert status == 200 and "seat-layout" not in text and rig.paths.multi_dir.parent.parent.name not in text
    rig.paths.watchlist_path.write_text("{broken", encoding="utf-8")
    status, data, _ = _request(server, "GET", "/api/movies")
    assert status == 500 and data == {"error": "watchlist.json could not be read."}


def test_listing_shows_states_and_vanished_choices(rig: Rig, server: PickerServer) -> None:
    assert {s["show_key"]: s for s in rig.service.listing(rig.run.run_id)["shows"]}["old"]["started"]
    body = rig.body(picks=["sun-g", "sat-p"], follows=[], must_have_show="sun-g")
    assert _request(server, "POST", "/api/save", body=body)[0] == 200
    with rig.catalog() as catalog:
        rig.save_listing(catalog, [SHOWS[0], _show("sun-new", PALAZZO, SUN)])
    shows = {s["show_key"]: s for s in rig.service.listing(rig.run.run_id)["shows"]}
    assert shows["sun-g"]["listed_now"] is False and shows["sun-g"]["must_have"] is True
    assert shows["sun-g"]["why"] == "picked" and shows["sun-new"]["why"] == "none"
    assert "old" not in shows  # vanished and never chosen
    # An unchanged must-have that is no longer listed stays allowed.
    assert rig.service.save(rig.body(alert_style="ring"))["version"]
    with rig.catalog() as catalog:
        catalog._conn.execute("DELETE FROM listed_shows WHERE show_key = 'sun-g'")
        catalog._conn.commit()
    ghost = {s["show_key"]: s for s in rig.service.listing(rig.run.run_id)["shows"]}["sun-g"]
    assert ghost["listed_now"] is False and ghost["why"] == "picked"


def test_save_changes_one_movie_and_conflicts_when_the_file_moved(rig: Rig, server: PickerServer) -> None:
    with rig.catalog() as catalog:
        _run, other = _make_entry(catalog, movie_id="9002", slug="other", title="Other Movie")
    save_watchlist([rig.entry, other], rig.paths.watchlist_path)
    stale = rig.body(skips=["sat-p"])
    save_watchlist([rig.entry], rig.paths.watchlist_path)
    before = rig.paths.watchlist_path.read_bytes()
    status, data, _ = _request(server, "POST", "/api/save", body=stale)
    assert status == 409 and "Reload" in data["error"]
    assert rig.paths.watchlist_path.read_bytes() == before
    save_watchlist([rig.entry, other], rig.paths.watchlist_path)
    status, data, _ = _request(server, "POST", "/api/save", body=rig.body(skips=["sat-p"]))
    saved = load_watchlist(rig.paths.watchlist_path)
    assert status == 200 and saved[0].skips == ("sat-p",) and saved[1] == other
    assert (saved[0].run_id, saved[0].link, saved[0].title) == (rig.run.run_id, rig.entry.link, rig.entry.title)
    assert data["version"] == rig.service.listing(rig.run.run_id)["version"]


def test_save_waits_for_the_shared_lock(rig: Rig) -> None:
    body = rig.body(skips=["sat-p"])
    done: list[Any] = []
    with watchlist_lock(rig.paths.watchlist_path):
        thread = threading.Thread(target=lambda: done.append(rig.service.save(body)))
        thread.start()
        time.sleep(0.3)
        assert not done
    thread.join(10)
    assert done


def test_terminal_edit_does_not_overwrite_a_change_made_during_its_prompts(rig: Rig) -> None:
    printed: list[str] = []
    changed = False

    def answer(prompt: str) -> str:
        nonlocal changed
        if "movie number" in prompt:
            return "1"
        if not changed:
            changed = True
            rig.service.save(rig.body(skips=["sat-p"]))
        return ""

    rig.launcher.input_fn, rig.launcher.print_fn = answer, printed.append
    assert rig.launcher.edit_movie_action() is None
    assert any("changed elsewhere" in line for line in printed)
    assert load_watchlist(rig.paths.watchlist_path)[0].skips == ("sat-p",)


def test_preview_uses_the_real_planner_and_saves_nothing(rig: Rig) -> None:
    before = rig.paths.watchlist_path.read_bytes()
    result = rig.service.preview(rig.body(follows=[], picks=["sun-g"]))
    states = {s["show_key"]: (s["tracked"], s["why"]) for s in result["shows"]}
    assert states["sun-g"] == (True, "picked") and states["sat-p"] == (False, "none")
    plan = result["plan"]
    assert plan["status"] == "FITS" and plan["show_count"] == 1 and plan["seat_reads_per_hour"] > 0
    assert plan["expected_gap_min"] is not None
    with rig.catalog() as catalog:
        catalog.pause_run(rig.run.run_id, now_ms=rig.clock())
    assert rig.service.preview(rig.body())["plan"]["movies"] == ["Picker Movie"]
    assert rig.paths.watchlist_path.read_bytes() == before and rig.load_count() == 0


def test_refresh_stopped_loads_once_and_is_limited_to_five_minutes(rig: Rig) -> None:
    rig.gate.clear()
    request = {"run_id": rig.run.run_id}
    assert rig.service.refresh(request)["state"] == "loading"
    assert rig.service.refresh(request)["state"] == "loading"  # second click: no second browser
    lock = tm.ExclusiveFileLock(rig.paths.lock_path)
    assert not lock.acquire()
    assert rig.service.status()["tracker_running"] is False
    rig.gate.set()
    rig.service.wait_idle(10)
    assert lock.acquire()
    lock.release()
    assert rig.loads == [rig.entry.key] and rig.load_count() == 1
    assert rig.service.status()["movies"][0]["refresh"]["state"] == "done"
    rig.clock.advance_ms(4 * MIN)
    restarted = rig.launcher.build_picker_service()
    assert restarted.refresh(request)["state"] == "too_soon"
    rig.clock.advance_ms(2 * MIN)
    rig.fail_load = True
    assert restarted.refresh(request)["state"] == "loading"
    restarted.wait_idle(10)
    assert restarted.status()["movies"][0]["refresh"]["state"] == "failed" and len(rig.loads) == 2
    assert lock.acquire()
    lock.release()


def test_refresh_and_add_load_nothing_during_a_block(rig: Rig) -> None:
    until = rig.block()
    result = rig.service.refresh({"run_id": rig.run.run_id})
    assert result["state"] == "blocked" and result["resume_at_ms"] == until
    before = rig.paths.watchlist_path.read_bytes()
    assert rig.service.add({"link": NEW_LINK})["resume_at_ms"] == until
    with rig.catalog() as catalog:
        assert len(catalog.list_runs()) == 1 and catalog.get_refresh(rig.entry.key) is None
    assert rig.loads == [] and rig.load_count() == 0 and rig.paths.watchlist_path.read_bytes() == before


def _runner(rig: Rig, catalog: RunCatalog, entries: list[Any], loads: list[str], shows: Any, **kw: Any):
    async def movie(entry: Any, _ts: int) -> Any:
        loads.append(entry.run_id)
        return entry.title, [dict(s) for s in shows]

    async def seat(*_a: Any) -> Any:
        return [], "top"

    async def sleep(seconds: float) -> None:
        rig.clock.advance_ms(int(seconds * 1000) + 1)

    return MultiSweepRunner(
        catalog, entries, _make_cfg(), movie_loader=movie, seat_reader=seat,
        clock_ms=rig.clock, sleep_fn=sleep, **kw,
    )


def test_queued_refresh_is_served_by_the_worker_outside_interval_and_window(rig: Rig) -> None:
    lock = tm.ExclusiveFileLock(rig.paths.lock_path)
    with rig.catalog() as catalog:
        _run, other = _make_entry(catalog, movie_id="9002", slug="other", title="Other Movie")
        save_watchlist([rig.entry, other], rig.paths.watchlist_path)
        loads: list[str] = []
        runner = _runner(rig, catalog, [rig.entry, other], loads, SHOWS[:2], mode="more_snapshots")
        for _ in range(2):
            asyncio.run(runner.step())
            rig.clock.advance_ms(MIN)
        assert len(loads) == 2 and lock.acquire()
        counted = rig.load_count()
        outside = sorted([rig.run.run_id, other.run_id])[runner._movie_rotation_cursor % 2 - 1]
        assert rig.service.refresh({"run_id": outside})["state"] == "queued"
        assert rig.service.refresh({"run_id": outside})["state"] == "queued"
        assert rig.load_count() == counted and rig.loads == []
        key = rig.entry.key if outside == rig.run.run_id else other.key
        until = rig.block()
        assert asyncio.run(runner.step()).status == "BLOCKED_PAUSE"
        assert len(loads) == 2 and catalog.get_refresh(key)["status"] == "queued"
        rig.clock.advance_ms(until - rig.clock() + MIN)
        # Everything is due after the long block; the requested movie still goes first.
        asyncio.run(runner.step())
        assert loads[2] == outside and catalog.get_refresh(key)["status"] == "done"
        rig.clock.advance_ms(MIN)
        asyncio.run(runner.step())
        assert outside not in loads[3:]  # marked done, so it cannot loop
        lock.release()


def test_queued_refresh_ignores_the_twenty_minute_interval_but_not_backoff(rig: Rig) -> None:
    lock = tm.ExclusiveFileLock(rig.paths.lock_path)
    with rig.catalog() as catalog:
        loads: list[str] = []
        runner = _runner(rig, catalog, [rig.entry], loads, SHOWS[:2])
        asyncio.run(runner.step())
        rig.clock.advance_ms(6 * MIN)
        assert lock.acquire()
        assert rig.service.refresh({"run_id": rig.run.run_id})["state"] == "queued"
        catalog.record_movie_load_result(rig.run.run_id, ok=False, now_ms=rig.clock())
        asyncio.run(runner.step())
        assert len(loads) == 1
        rig.clock.advance_ms(3 * MIN)
        asyncio.run(runner.step())
        assert len(loads) == 2 and catalog.get_queued_refreshes() == {}
    lock.release()


def test_queued_request_still_allows_a_direct_refresh_once_stopped(rig: Rig) -> None:
    lock = tm.ExclusiveFileLock(rig.paths.lock_path)
    assert lock.acquire()
    request = {"run_id": rig.run.run_id}
    assert rig.service.refresh(request)["state"] == "queued"
    lock.release()
    assert rig.service.refresh(request)["state"] == "loading"
    rig.service.wait_idle(10)
    with rig.catalog() as catalog:
        assert catalog.get_refresh(rig.entry.key)["status"] == "done"
    assert len(rig.loads) == 1


def test_paused_movie_is_refused_while_the_tracker_runs(rig: Rig) -> None:
    with rig.catalog() as catalog:
        catalog.pause_run(rig.run.run_id, now_ms=rig.clock())
    lock = tm.ExclusiveFileLock(rig.paths.lock_path)
    assert lock.acquire()
    result = rig.service.refresh({"run_id": rig.run.run_id})
    lock.release()
    assert result["state"] == "refused" and "paused" in result["message"]
    with rig.catalog() as catalog:
        assert catalog.get_refresh(rig.entry.key) is None


def test_add_new_movie_stopped_and_running(rig: Rig) -> None:
    with pytest.raises(PickerError):
        rig.service.add({"link": "https://evil.example/movies/x-MV1"})
    rig.fail_load = True
    assert rig.service.add({"link": NEW_LINK})["state"] == "loading"
    rig.service.wait_idle(10)
    assert rig.service.status()["job"]["state"] == "failed"
    assert len(load_watchlist(rig.paths.watchlist_path)) == 1
    with rig.catalog() as catalog:
        assert len(catalog.list_runs()) == 1
    rig.fail_load = False
    assert rig.service.add({"link": NEW_LINK})["state"] == "loading"
    rig.service.wait_idle(10)
    entry = load_watchlist(rig.paths.watchlist_path)[1]
    assert entry.title == "Loaded Title" and entry.picks == () and entry.follows == ()
    assert rig.service.status()["job"]["run_id"] == entry.run_id
    assert rig.service.add({"link": NEW_LINK}) == {"state": "selected", "run_id": entry.run_id}
    assert rig.service.refresh({"run_id": entry.run_id})["state"] == "too_soon"  # adding loaded the page

    lock = tm.ExclusiveFileLock(rig.paths.lock_path)
    assert lock.acquire()
    loads = len(rig.loads)
    result = rig.service.add({"link": NEW_LINK.replace("7777", "8888")})
    lock.release()
    assert result["state"] == "queued" and len(rig.loads) == loads
    with rig.catalog() as catalog:
        assert catalog.get_run(result["run_id"]).title == "Brand New Film" == title_from_link(NEW_LINK)
        assert catalog.get_queued_refreshes()[result["run_id"]] == "mv8888|chennai"


@pytest.mark.parametrize("choice", ["continue", "new"])
def test_add_always_asks_about_an_archived_run(rig: Rig, choice: str) -> None:
    with rig.catalog() as catalog:
        catalog.archive_run(rig.run.run_id, report_builder=None, now_ms=rig.clock())
    lock = tm.ExclusiveFileLock(rig.paths.lock_path)
    assert lock.acquire()
    asked = rig.service.add({"link": rig.entry.link})
    assert asked["state"] == "needs_choice" and asked["runs"][0]["run_id"] == rig.run.run_id
    with pytest.raises(PickerError):
        rig.service.add({"link": rig.entry.link, "choice": "continue other-run"})
    with rig.catalog() as catalog:
        assert len(catalog.list_runs()) == 1
    picked = f"continue {rig.run.run_id}" if choice == "continue" else "new"
    result = rig.service.add({"link": rig.entry.link, "choice": picked})
    lock.release()
    assert (result["run_id"] == rig.run.run_id) is (choice == "continue")
    entries = load_watchlist(rig.paths.watchlist_path)
    assert [e.run_id for e in entries] == [result["run_id"]]


@pytest.mark.parametrize("shows, empty", [(SHOWS[:2], 0), (SHOWS[2:], 3)])
def test_nothing_chosen_is_not_an_empty_scan_while_shows_are_listed(
    rig: Rig, shows: list[dict[str, Any]], empty: int
) -> None:
    rig.service.save(rig.body(follows=[], picks=[]))
    with rig.catalog() as catalog:
        runner = _runner(rig, catalog, load_watchlist(rig.paths.watchlist_path), [], shows)
        for _ in range(3):
            assert asyncio.run(runner.step()).movie_pages_loaded == 1
            rig.clock.advance_ms(13 * 60 * MIN)
        assert catalog.get_run(rig.run.run_id).empty_scans_count == empty
        assert catalog.should_suggest_archive(rig.run.run_id) is bool(empty)


def test_idle_stop_ignores_polling_and_waits_for_a_running_load(rig: Rig) -> None:
    opened: list[str] = []
    thread = threading.Thread(
        target=run_picker, args=(rig.service,),
        kwargs={"open_fn": opened.append, "print_fn": lambda _m: None, "poll_s": 0.02},
    )
    thread.start()
    deadline = time.monotonic() + 10
    while not opened and time.monotonic() < deadline:
        time.sleep(0.01)
    base, token = opened[0].split("/#")
    port = int(base.rsplit(":", 1)[1])
    rig.gate.clear()
    assert rig.service.refresh({"run_id": rig.run.run_id})["state"] == "loading"
    rig.clock.advance_ms(IDLE_STOP_MS - MIN)
    time.sleep(0.1)
    assert thread.is_alive()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", "/api/status", headers={"X-Picker-Token": token})
    assert conn.getresponse().status == 200
    conn.close()
    rig.clock.advance_ms(2 * MIN)
    time.sleep(0.2)
    assert thread.is_alive()  # idle now, but the load must finish first
    rig.gate.set()
    thread.join(10)
    assert not thread.is_alive()
    lock = tm.ExclusiveFileLock(rig.paths.lock_path)
    assert lock.acquire()
    lock.release()


def test_close_button_stops_the_picker(rig: Rig) -> None:
    def press_close(url: str) -> None:
        base, token = url.split("/#")
        conn = http.client.HTTPConnection("127.0.0.1", int(base.rsplit(":", 1)[1]), timeout=10)
        conn.request("POST", "/api/close", body="{}", headers={
            "X-Picker-Token": token, "Origin": base, "Content-Type": "application/json"})
        assert conn.getresponse().status == 200
        conn.close()

    run_picker(rig.service, open_fn=press_close, print_fn=lambda _m: None, poll_s=0.02)


def test_start_and_archive_retry_a_briefly_held_tracker_lock(rig: Rig) -> None:
    holder = tm.ExclusiveFileLock(rig.paths.lock_path)
    waits: list[float] = []
    printed: list[str] = []
    rig.launcher.print_fn = printed.append
    rig.launcher.sweep_worker_factory = lambda _mode: lambda: tm.EXIT_OK

    def release_after_two(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            holder.release()

    rig.launcher.sleep_fn = release_after_two
    assert holder.acquire()
    assert rig.launcher.start_action(require_confirmation=False) == tm.EXIT_OK
    assert len(waits) == 2

    answers = iter(["1", "yes"])
    rig.launcher.input_fn = lambda _p: next(answers)
    waits.clear()
    assert holder.acquire()
    assert rig.launcher.stop_and_archive_action() is not None
    assert len(waits) == 2

    waits.clear()
    rig.launcher.sleep_fn = waits.append
    with rig.catalog() as catalog:
        catalog.continue_run(rig.run.run_id, now_ms=rig.clock())
    assert holder.acquire()
    assert rig.launcher.start_action(require_confirmation=False) == tm.EXIT_LOCKED
    holder.release()
    assert 1.0 <= sum(waits) <= 2.0 and any("picker is loading" in line for line in printed)


def test_vanished_past_shows_are_hidden_but_stay_chosen(rig: Rig) -> None:
    rig.service.save(rig.body(picks=["sat-p", "sun-g"], follows=[{"theatres": [PALAZZO]}]))
    with rig.catalog() as catalog:
        rig.save_listing(catalog, [_show("sun-new", PALAZZO, SUN)])
        catalog._conn.execute("UPDATE listed_shows SET listed_now = 0 WHERE show_key != 'sun-new'")
        catalog._conn.commit()
    keys = lambda: {s["show_key"] for s in rig.service.listing(rig.run.run_id)["shows"]}
    assert keys() == {"sat-p", "sun-g", "sun-new"}  # future vanished stay, past "old" goes
    rig.clock.advance_ms(30 * 24 * 60 * MIN)
    assert keys() == {"sun-new"}  # still listed, so still shown
    assert load_watchlist(rig.paths.watchlist_path)[0].picks == ("sat-p", "sun-g")
    assert rig.service.listing(rig.run.run_id)["choices"]["picks"] == ["sat-p", "sun-g"]


def test_a_long_listed_show_key_can_be_saved(rig: Rig) -> None:
    key = "k" * 450
    with rig.catalog() as catalog:
        rig.save_listing(catalog, [_show(key, PALAZZO, SUN)])
    rig.service.save(rig.body(picks=[key], skips=[], follows=[], must_have_show=key))
    assert load_watchlist(rig.paths.watchlist_path)[0].must_have_show == key


def test_counted_load_uses_half_speed_after_a_block(rig: Rig) -> None:
    rig.clock.advance_ms(rig.block() - rig.clock() + MIN)
    with rig.catalog() as catalog:
        for _ in range(30):
            assert catalog.reserve_page_load(None, kind="movie_page", now_ms=rig.clock() - MIN) is not None
    assert rig.service.refresh({"run_id": rig.run.run_id})["state"] == "budget"
    with rig.catalog() as catalog:
        assert rig.launcher._load_counted_movie_page(catalog, tm.parse_movie_link(NEW_LINK)) is None
    assert rig.loads == []


def test_counted_loads_share_the_three_failures_pause(rig: Rig) -> None:
    parsed = tm.parse_movie_link(NEW_LINK)
    with rig.catalog() as catalog:
        load = lambda: rig.launcher._load_counted_movie_page(catalog, parsed)
        rig.fail_load = True
        load(), load()
        rig.fail_load = False
        assert load() is not None  # a success resets the streak
        rig.fail_load = True
        load(), load()
        assert catalog.get_failure_pause_until_ms() == 0
        load()
        assert catalog.get_failure_pause_until_ms() > rig.clock()
        count = len(rig.loads)
        assert load() is None and len(rig.loads) == count


@pytest.mark.parametrize("action", ["edit", "add"])
def test_menu_save_survives_a_busy_watchlist_lock(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    def busy(*_a: Any, **_k: Any) -> Any:
        raise tm.WatchlistLockError("The watchlist is busy; try again.")

    printed: list[str] = []
    rig.launcher.print_fn = printed.append
    rig.launcher.input_fn = lambda prompt: "1" if "movie number" in prompt else ""
    before = rig.paths.watchlist_path.read_bytes()
    monkeypatch.setattr(tm, "watchlist_lock", busy)
    if action == "edit":
        assert rig.launcher.edit_movie_action() is None
    else:
        assert rig.launcher._upsert_watchlist_entry(rig.entry) is False
    assert any("Nothing was saved" in line for line in printed)
    assert rig.paths.watchlist_path.read_bytes() == before


def test_a_started_show_cannot_be_newly_starred(rig: Rig) -> None:
    follows = [{"theatres": [PALAZZO]}]
    with pytest.raises(PickerError, match="already started"):
        rig.service.save(rig.body(picks=[], skips=[], follows=follows, must_have_show="old"))
    rig.service.save(rig.body(picks=[], skips=[], follows=follows, must_have_show="sat-p"))
    rig.clock.advance_ms(5 * 24 * 60 * MIN)
    rig.service.save(rig.body(wanted_rows=["K"]))  # an existing star may stay after its show starts
    assert load_watchlist(rig.paths.watchlist_path)[0].must_have_show == "sat-p"
