"""Desktop app: tracker control with a fake worker, home and history screens, window setup.

Nothing here contacts District, starts the real tracker or touches a real Firefox profile.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import time
from functools import partial
from pathlib import Path
from typing import Any

import pytest

import track_movies as tm
from src import app_window
from src.app_server import AppServer, build_app_service, run_app
from src.picker_server import PickerError
from src.watchlist import load_watchlist
from tests.test_picker_page import EVIL, PageRig, browser, sync_api  # noqa: F401 - fixture

expect = sync_api.expect
ROOT = Path(__file__).resolve().parents[1]

# Behaves like the real worker: async work, cleaned up when stdin closes.
WORKER = """
import asyncio, sys
sys.path.insert(0, sys.argv[1])
import track_movies as tm
async def work():
    print("worker ready", flush=True)
    try:
        await asyncio.sleep(60)
    finally:
        print("worker cleaned up", flush=True)
try:
    tm.interrupt_when_stdin_closes()
    asyncio.run(work())
except KeyboardInterrupt:
    raise SystemExit(130)
"""


def _python(code: str) -> list[str]:
    return [sys.executable, "-u", "-c", code, str(ROOT)]


def _until(check, timeout: float = 15.0) -> None:
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


class AppRig(PageRig):
    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.command = _python(WORKER)
        self.modes: list[str] = []

        def _command(mode: Any) -> list[str]:
            self.modes.append(mode.slug)
            return self.command

        make = partial(
            tm.MultiMovieLauncher, self.paths, clock_ms=self.clock, page_loader=self._load,
            mono_clock_fn=time.monotonic,
        )
        self.service = build_app_service(make, _command)
        self.control = self.service.control

    def logged(self, text: str) -> bool:
        return any(text in line for line in list(self.control.lines))

    def start(self) -> None:
        self.service.tracker_action({"action": "start"})
        _until(lambda: self.logged("worker ready"))

    def lock_is_free(self) -> bool:
        lock = tm.ExclusiveFileLock(self.paths.lock_path)
        free = lock.acquire()
        lock.release()
        return free

    def act(self, action: str) -> dict[str, Any]:
        return self.service.run_action({"run_id": self.run.run_id, "action": action})


@pytest.fixture
def rig(tmp_path: Path):
    value = AppRig(tmp_path)
    yield value
    value.gate.set()
    value.control.stop()
    assert value.control.wait(20)


@pytest.fixture
def server(rig: AppRig):
    srv = AppServer(rig.service)
    threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _get(server: AppServer, path: str, token: str | None = None) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
    conn.request("GET", path, headers={"X-Picker-Token": token} if token else {})
    response = conn.getresponse()
    result = response.status, dict(response.getheaders()), response.read()
    conn.close()
    return result


# -- tracker control -----------------------------------------------------


def test_start_holds_the_lock_and_stop_lets_the_worker_clean_up(rig: AppRig) -> None:
    rig.start()
    assert rig.control.state == "running" and not rig.lock_is_free()
    assert rig.service.home()["tracker"]["state"] == "running"
    with pytest.raises(PickerError, match="already running"):
        rig.service.tracker_action({"action": "start"})
    with pytest.raises(PickerError, match="Stop the tracker"):
        rig.act("archive")
    rig.service.tracker_action({"action": "stop"})
    assert rig.control.wait(20)
    assert rig.logged("worker cleaned up") and not rig.logged("CRASH")
    assert rig.control.exit_code == 130 and rig.lock_is_free()
    rig.control.lines.clear()
    rig.start()  # it can be started again


def test_stop_also_works_while_waiting_to_restart_after_a_crash(rig: AppRig) -> None:
    rig.command = _python("raise SystemExit(1)")
    rig.service.tracker_action({"action": "start"})
    _until(lambda: rig.logged("Restarting in 15s"))
    started = time.monotonic()
    rig.control.stop()
    assert rig.control.wait(5) and time.monotonic() - started < 5
    assert rig.lock_is_free() and len(rig.modes) == 1


def test_a_worker_that_ignores_stop_is_closed(rig: AppRig) -> None:
    rig.command = _python("import time; print('worker ready', flush=True); time.sleep(60)")
    rig.control._stop_timeout_s = 0.3
    rig.start()
    rig.control.stop()
    assert rig.control.wait(10) and rig.logged("did not stop in time") and rig.lock_is_free()


def test_start_is_refused_when_it_cannot_work(rig: AppRig) -> None:
    lock = tm.ExclusiveFileLock(rig.paths.lock_path)
    assert lock.acquire()
    assert rig.service.home()["tracker"]["state"] == "elsewhere"
    with pytest.raises(PickerError, match="Another tracker"):
        rig.service.tracker_action({"action": "start"})
    lock.release()
    rig.act("pause")
    with pytest.raises(PickerError, match="No active movies"):
        rig.service.tracker_action({"action": "start"})
    assert rig.control.state == "stopped" and rig.modes == []


def test_the_real_worker_command_gets_the_stop_flag(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    command = tm.worker_command(paths=paths, mode=tm.resolve_scan_mode("balanced"))
    args = tm._build_cli_parser().parse_args([*command[3:], "--stop-with-stdin"])
    assert args.worker and args.stop_with_stdin and args.headless
    assert args.catalog == str(paths.catalog_path) and args.lock_file == str(paths.lock_path)


# -- movies and mode -----------------------------------------------------


def test_pause_resume_archive_continue_and_mode(rig: AppRig) -> None:
    choices = load_watchlist(rig.paths.watchlist_path)
    choice = lambda: rig.service.home()["live"][0]["choice"]
    rig.act("pause")
    assert choice() == "PAUSED"
    with pytest.raises(PickerError):
        rig.act("pause")
    rig.act("resume")
    assert choice() == "ACTIVE"
    rig.act("archive")
    home = rig.service.home()
    assert home["live"] == [] and home["archived"][0]["run_id"] == rig.run.run_id
    rig.act("continue")
    home = rig.service.home()
    assert home["archived"] == [] and home["live"][0]["run_id"] == rig.run.run_id
    assert load_watchlist(rig.paths.watchlist_path) == choices  # the old choices came back
    rig.service.set_mode({"mode": "more_movies"})
    assert rig.service.home()["mode"] == "more_movies"
    for bad in ({"mode": "fast"}, {}):
        with pytest.raises(PickerError):
            rig.service.set_mode(bad)
    with pytest.raises(PickerError):
        rig.service.run_action({"run_id": "nope", "action": "pause"})
    assert rig.loads == []


# -- http ----------------------------------------------------------------


def test_reports_are_sandboxed_and_nothing_else_is_served(rig: AppRig, server: AppServer) -> None:
    assert _get(server, "/api/home")[0] == 401 and _get(server, "/api/tracker")[0] == 401
    name = rig.service.history_page({})
    status, headers, body = _get(server, f"/report/{server.report_key}/{name}")
    assert status == 200 and b"Multi-Movie Seat Tracker" in body
    assert headers["Content-Security-Policy"].startswith("sandbox allow-scripts;")
    assert _get(server, f"/report/wrong/{name}")[0] == 404
    (rig.paths.multi_dir / "secret.html").write_text("no", encoding="utf-8")
    for bad in ("../secret.html", "..%2fsecret.html", "runs/../../secret.html", "viewer_state.json", ""):
        assert _get(server, f"/report/{server.report_key}/{bad}")[0] == 404
    assert "frame-ancestors 'none'" in _get(server, "/")[1]["Content-Security-Policy"]


def test_closing_the_window_stops_the_tracker(rig: AppRig) -> None:
    class Window:
        closed = False

        def poll(self) -> int | None:
            return 0 if self.closed else None

    window, urls = Window(), []
    app = threading.Thread(
        target=run_app, args=(rig.service, lambda url: urls.append(url) or window),
        kwargs={"poll_s": 0.02, "window_gone_s": 0.1},
    )
    app.start()
    rig.start()
    assert app.is_alive() and urls[0].startswith("http://127.0.0.1:")
    window.closed = True
    app.join(20)
    assert not app.is_alive() and rig.control.state == "stopped" and rig.logged("worker cleaned up")


# -- window --------------------------------------------------------------


def test_window_uses_its_own_profile_without_tabs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = tmp_path / "profile"
    app_window.prepare_profile(profile)
    app_window.prepare_profile(profile)
    assert "TabsToolbar" in (profile / "chrome" / "userChrome.css").read_text(encoding="utf-8")
    command = app_window.window_command(Path("firefox.exe"), profile, "http://127.0.0.1:1/#t")
    assert {"-no-remote", "-wait-for-browser", str(profile)} <= set(command)
    for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setattr(app_window.shutil, "which", lambda _n: None)
    with pytest.raises(app_window.FirefoxNotFoundError):
        app_window.find_firefox()
    text = (ROOT / "open_app.bat").read_text(encoding="utf-8")
    assert "seat_app.py" in text and "pythonw.exe" in text


# -- screens -------------------------------------------------------------


@pytest.fixture
def page(browser, server: AppServer):  # noqa: F811
    context = browser.new_context(viewport={"width": 1180, "height": 800})
    context.set_default_timeout(8000)
    tab = context.new_page()
    problems: list[str] = []
    outside: list[str] = []
    tab.on("console", lambda m: m.type == "error" and "status of 4" not in m.text and problems.append(m.text))
    tab.on("pageerror", lambda e: problems.append(str(e)))
    context.on("request", lambda r: r.url.startswith(("http://127.0.0.1:", "data:")) or outside.append(r.url))
    tab.goto(f"http://127.0.0.1:{server.server_address[1]}/#{server.token}")
    expect(tab.locator("#state")).to_have_text("Stopped")
    yield tab
    context.close()
    assert problems == [] and outside == []


def test_home_starts_and_stops_the_tracker(page, rig: AppRig) -> None:
    assert "#" not in page.url
    page.click("#toggle")
    expect(page.locator("#state")).to_have_text("Tracking")
    expect(page.locator("#tracker-pill")).to_have_text("Tracker is running")
    _until(lambda: rig.logged("worker ready"))
    page.click("text=Activity")
    expect(page.locator("#log")).to_contain_text("worker ready")
    page.select_option("#mode", "more_movies")
    expect(page.locator("#notice")).to_contain_text("after you stop and start")
    page.click("#toggle")
    expect(page.locator("#state")).to_have_text("Stopped", timeout=20000)
    if os.environ.get("SEAT_APP_SHOTS"):
        page.screenshot(path=os.path.join(os.environ["SEAT_APP_SHOTS"], "home.png"))


def test_all_screens_are_connected(page, rig: AppRig) -> None:
    shots = os.environ.get("SEAT_APP_SHOTS")
    page.locator("#live").get_by_role("button", name="Pause").click()
    page.locator("#live").get_by_role("button", name="Resume").click()
    expect(page.locator("#live")).to_contain_text("Ready")

    page.locator("#live").get_by_role("button", name="Choose shows").click()
    expect(page.locator("#theatres h2", has_text=EVIL)).to_have_count(1)
    expect(page.locator("#close")).to_be_hidden()
    expect(page.locator('#app-nav [aria-current="page"]')).to_have_text("Choose shows")
    if shots:
        page.screenshot(path=os.path.join(shots, "shows.png"))
    page.click('button.time[data-key="k0-7-0"]')
    page.click("#save")
    expect(page.locator("#save-state")).to_have_text("Saved")
    assert "k0-7-0" in rig.saved().picks

    page.click('#app-nav a[href="/history"]')
    report = page.frame_locator("#report")
    expect(report.locator("h1")).to_have_text("Multi-Movie Seat Tracker")
    if shots:
        page.screenshot(path=os.path.join(shots, "history.png"))
    page.click('#app-nav a[href="/"]')
    page.on("dialog", lambda d: d.accept())
    page.locator("#live").get_by_role("button", name="Archive").click()
    expect(page.locator("#archive-summary")).to_have_text("Archive (1)")
    expect(page.locator("#no-live")).to_be_visible()
    page.click("#archive-summary")
    page.locator("#archived").get_by_role("button", name="Seat history").click()
    expect(page.frame_locator("#report").locator("h1").first).to_be_visible()
    page.click('#app-nav a[href="/"]')
    page.click("#archive-summary")
    page.locator("#archived").get_by_role("button", name="Continue").click()
    expect(page.locator("#live .movie")).to_have_count(1)


def test_add_movie_link_and_narrow_window(page) -> None:
    page.set_viewport_size({"width": 380, "height": 760})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.click("text=Add movie")
    expect(page.locator("#add-dialog")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_api_home_is_plain_json(rig: AppRig, server: AppServer) -> None:
    status, _headers, body = _get(server, "/api/home", server.token)
    data = json.loads(body)
    assert status == 200 and data["loads"]["seat_cap"] == 36 and data["loads"]["total_cap"] == 60
    assert str(rig.paths.multi_dir) not in body.decode("utf-8")
