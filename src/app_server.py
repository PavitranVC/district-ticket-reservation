"""Desktop app: the picker server plus tracker controls, home screen and seat history.

The app process holds the tracker lock and supervises one worker subprocess. Stopping closes
the worker's stdin, which it treats like Ctrl+C, so runs stay live and the gap is recorded.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
import contextlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from src.multi_sweep import _effective_caps
from src.picker_server import (
    CSP,
    PAGE_DIR,
    PickerError,
    PickerHandler,
    PickerServer,
    PickerService,
)
from src.run_catalog import (
    USER_CHOICE_ACTIVE,
    USER_CHOICE_PAUSED,
    RunCatalog,
    RunCatalogError,
)
from src.scan_planner import SCAN_MODES
from src.watchlist import WatchlistError, parse_movie_link

if TYPE_CHECKING:
    from track_movies import MultiMovieLauncher

logger = logging.getLogger("ticket_bot.app")

APP_PAGE_DIR = Path(__file__).with_name("app_page")
_JS, _CSS, _HTML = "text/javascript; charset=utf-8", "text/css; charset=utf-8", "text/html; charset=utf-8"
APP_FILES = {
    "/": ("home.html", _HTML),
    "/history": ("history.html", _HTML),
    "/connections": ("connections.html", _HTML),
    "/home.js": ("home.js", _JS),
    "/history.js": ("history.js", _JS),
    "/connections.js": ("connections.js", _JS),
    "/qrcode.js": ("../../firefox-extension/lib/qrcode.js", _JS),
    "/app.ico": ("app.ico", "image/x-icon"),
    "/nav.js": ("nav.js", _JS),
    "/shell.css": ("shell.css", _CSS),
}
HISTORY_CSP = CSP + "; frame-src 'self'"
# Reports contain inline scripts and District text, so they run sandboxed: no access to the app.
REPORT_CSP = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
)
PLAN_CACHE_MS = 30_000
APP_OPTIONS = {"block_images": False}  # name -> default
STOP_TIMEOUT_S = 45.0
WINDOW_GONE_S = 8.0  # Firefox may restart itself, so wait for the page to really go quiet


def load_app_options(path: Path) -> dict[str, bool]:
    saved: Any = {}
    with contextlib.suppress(OSError, ValueError):
        saved = json.loads(path.read_text(encoding="utf-8"))
    saved = saved if isinstance(saved, Mapping) else {}
    return {name: bool(saved.get(name, default)) for name, default in APP_OPTIONS.items()}


class TrackerControl:
    """Start and stop the supervised sweep worker from another thread."""

    def __init__(
        self,
        make_launcher: Callable[..., MultiMovieLauncher],
        *,
        worker_command: Callable[[Any], list[str]],
        stop_timeout_s: float = STOP_TIMEOUT_S,
    ) -> None:
        self._launcher = make_launcher(
            print_fn=self.log,
            sleep_fn=self._sleep,
            sweep_worker_factory=lambda mode: lambda: self._run_worker(mode),
        )
        self._worker_command = worker_command
        self._stop_timeout_s = stop_timeout_s
        self._mutex = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._exit_code: int | None = None
        self.lines: deque[str] = deque(maxlen=200)

    def log(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.lines.extend(f"{stamp}  {line}" for line in str(message).splitlines() if line.strip())

    @property
    def state(self) -> str:
        thread = self._thread
        if thread is None or not thread.is_alive():
            return "stopped"
        return "stopping" if self._stop.is_set() else "running"

    @property
    def exit_code(self) -> int | None:
        return self._exit_code

    def start(self) -> bool:
        """Start scanning; False when it is already running or still stopping."""
        with self._mutex:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            self._exit_code = None
            self._thread = threading.Thread(target=self._run, name="tracker-control")
            self._thread.start()
            return True

    def stop(self) -> None:
        """Ask the worker to stop as Ctrl+C would; returns at once."""
        with self._mutex:
            self._stop.set()
            process = self._process
            if process is not None and process.stdin is not None:
                with contextlib.suppress(OSError):
                    process.stdin.close()

    def wait(self, timeout: float | None = None) -> bool:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        return self.state == "stopped"

    def _run(self) -> None:
        code = 1
        try:
            code = self._launcher.start_action(require_confirmation=False)
        except KeyboardInterrupt:
            code = 130
        except Exception as exc:  # noqa: BLE001
            self.log(f"The tracker could not start ({type(exc).__name__}).")
            logger.warning("[APP] Start failed (%s).", type(exc).__name__)
        finally:
            self._exit_code = code

    def _sleep(self, seconds: float) -> None:
        if self._stop.wait(seconds):
            raise KeyboardInterrupt

    def _run_worker(self, mode: Any) -> int:
        with self._mutex:
            if self._stop.is_set():
                raise KeyboardInterrupt
            process = subprocess.Popen(  # noqa: S603
                self._worker_command(mode),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
            self._process = process
        reader = threading.Thread(target=self._read_output, args=(process,), daemon=True)
        reader.start()
        try:
            while True:
                try:
                    code = process.wait(0.5)
                    break
                except subprocess.TimeoutExpired:
                    if self._stop.is_set():
                        code = self._finish_stop(process)
                        break
            reader.join(2)
        finally:
            with self._mutex:
                self._process = None
        if self._stop.is_set():
            raise KeyboardInterrupt
        return code

    def _finish_stop(self, process: subprocess.Popen[bytes]) -> int:
        try:
            return process.wait(self._stop_timeout_s)
        except subprocess.TimeoutExpired:
            self.log("The tracker did not stop in time, so it was closed.")
            process.terminate()
            return process.wait(10)

    def _read_output(self, process: subprocess.Popen[bytes]) -> None:
        with contextlib.suppress(OSError, ValueError):
            for raw in process.stdout or ():
                self.log(raw.decode("utf-8", "replace").rstrip())


class AppService(PickerService):
    """The picker service plus everything the other app screens need."""

    launcher: MultiMovieLauncher
    control: TrackerControl
    connections: Any = None  # src.connections.Connections
    district: Any = None  # src.district_window.DistrictWindow
    phone: Any = None  # src.phone_link.PhoneLink
    background = False  # True when a tray icon keeps the app alive without its window

    def attach(self, launcher: MultiMovieLauncher, control: TrackerControl) -> None:
        self.launcher, self.control = launcher, control
        self.options_path = launcher.paths.multi_dir / "app_settings.json"
        self.last_seen = time.monotonic()
        self._plan: tuple[int, dict[str, Any]] | None = None

    # -- reading -------------------------------------------------------

    def _plan_summary(self) -> dict[str, Any]:
        now = self._clock_ms()
        if self._plan is None or not 0 <= now - self._plan[0] < PLAN_CACHE_MS:
            plan, active = self.launcher.compute_start_plan()
            self._plan = (now, {
                "status": "FITS" if plan.status == "OK" else plan.status,
                "can_start": plan.can_start,
                "movies": len(active),
                "show_count": plan.active_show_count,
                "reasons": list(plan.reasons),
            })
        return self._plan[1]

    def _tracker(self) -> dict[str, Any]:
        state = self.control.state
        elsewhere = state == "stopped" and self.tracker_running()
        return {
            "state": "elsewhere" if elsewhere else state, "exit_code": self.control.exit_code,
            "background": self.background,
        }

    def tracker(self) -> dict[str, Any]:
        """Small status for the bar on every screen."""
        return self._tracker()

    def home(self) -> dict[str, Any]:
        _version, entries = self._read_watchlist()
        known = {entry.run_id for entry in entries}
        now = self._clock_ms()
        mode = self.launcher._current_mode()
        with self._open_catalog() as catalog:
            block = catalog.get_global_block_state()
            seat_cap, total_cap, _scale, half = _effective_caps(block, now)
            pause_until = catalog.get_failure_pause_until_ms()
            live = [
                {
                    "run_id": run.run_id, "title": run.title, "city": run.city, "choice": run.user_choice,
                    "health": run.health, "last_scan_ms": run.last_successful_scan_ms,
                    "has_choices": run.run_id in known,
                }
                for run in catalog.list_live_runs()
            ]
            archived = [
                {
                    "run_id": run.run_id, "title": run.title, "city": run.city,
                    "last_show_date": run.last_show_date, "archived_at_ms": run.archived_at_ms,
                }
                for run in catalog.list_archived_runs()
            ]
            loads = {
                "seat_reads": catalog.count_recent_seat_reads(now), "seat_cap": seat_cap,
                "total": catalog.count_recent_page_loads(now), "total_cap": total_cap, "half_speed": half,
            }
        return {
            "tracker": self._tracker(),
            "plan": self._plan_summary(),
            "mode": mode.slug,
            "modes": [
                {"slug": m.slug, "name": m.name, "movies": m.max_movie_pages, "shows": m.max_shows}
                for m in SCAN_MODES.values()
            ],
            "loads": loads,
            "blocked_until_ms": block.block_until_ms if block.is_blocked(now) else None,
            "paused_until_ms": pause_until if now < pause_until else None,
            "live": live,
            "archived": archived,
            "log": list(self.control.lines),
        }

    def connections_page(self) -> dict[str, Any]:
        return {
            **self.connections.status(), "district": self.district.status(),
            "options": load_app_options(self.options_path),
        }

    # -- actions -------------------------------------------------------

    def set_options(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if not body or any(k not in APP_OPTIONS or not isinstance(v, bool) for k, v in body.items()):
            raise PickerError(400, "Unknown option.")
        options = {**load_app_options(self.options_path), **body}
        temp = self.options_path.with_name(self.options_path.name + ".tmp")
        temp.write_text(json.dumps(options), encoding="utf-8")
        os.replace(temp, self.options_path)
        return options

    def open_district(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self.district.open(ublock=body.get("ublock") is True)

    def save(self, body: Mapping[str, Any]) -> dict[str, Any]:
        try:
            return super().save(body)
        finally:
            self._plan = None

    def tracker_action(self, body: Mapping[str, Any]) -> dict[str, Any]:
        action = body.get("action")
        if action == "stop":
            self.control.stop()
            return self._tracker()
        if action != "start":
            raise PickerError(400, "Field 'action' must be 'start' or 'stop'.")
        if self.control.state != "stopped":
            raise PickerError(409, "The tracker is already running or still stopping.")
        self._plan = None
        plan = self._plan_summary()
        if not plan["movies"]:
            raise PickerError(409, "No active movies. Add one or resume a paused one first.")
        if not plan["show_count"]:
            self.control.log("No shows are chosen yet, so only the movie pages will be checked.")
        if not plan["can_start"]:
            raise PickerError(409, "This plan is TOO MUCH. Choose fewer shows or change the mode.")
        if self._loading is not None:
            raise PickerError(409, "A movie page is still loading. Try again in a moment.")
        if self.tracker_running():
            raise PickerError(409, "Another tracker window is already running. Close that one first.")
        self.control.start()
        return self._tracker()

    def set_mode(self, body: Mapping[str, Any]) -> dict[str, Any]:
        mode = body.get("mode")
        if not isinstance(mode, str) or mode not in SCAN_MODES:
            raise PickerError(400, "Field 'mode' is not a known mode.")
        from track_movies import save_settings  # noqa: PLC0415 - the menu imports src modules

        save_settings(mode, self.launcher.paths.settings_path)
        self._plan = None
        return {"mode": mode, "after_restart": self.control.state != "stopped"}

    def run_action(self, body: Mapping[str, Any]) -> dict[str, Any]:
        action, run_id = body.get("action"), body.get("run_id")
        actions = {
            "pause": self._pause, "resume": self._resume,
            "archive": self._archive, "continue": self._continue,
        }
        if not isinstance(action, str) or action not in actions:
            raise PickerError(400, "Field 'action' is not known.")
        with self._open_catalog() as catalog:
            run = catalog.get_run(run_id) if isinstance(run_id, str) else None
            if run is None:
                raise PickerError(404, "Unknown movie (field 'run_id').")
            try:
                actions[action](catalog, run)
            except RunCatalogError as exc:
                raise PickerError(409, str(exc)) from None
            finally:
                self._plan = None
            self.launcher._safe_refresh_index(catalog)
        return {"state": "done"}

    def _pause(self, catalog: RunCatalog, run: Any) -> None:
        if run.user_choice != USER_CHOICE_ACTIVE:
            raise PickerError(409, "Only an active movie can be paused.")
        catalog.pause_run(run.run_id, now_ms=self._clock_ms())

    def _resume(self, catalog: RunCatalog, run: Any) -> None:
        if run.user_choice != USER_CHOICE_PAUSED:
            raise PickerError(409, "Only a paused movie can be resumed.")
        catalog.resume_run(run.run_id, now_ms=self._clock_ms())

    def _archive(self, catalog: RunCatalog, run: Any) -> None:
        if run.user_choice not in {USER_CHOICE_ACTIVE, USER_CHOICE_PAUSED}:
            raise PickerError(409, "This movie is already archived.")
        if self.tracker_running() or self._loading is not None:
            raise PickerError(409, "Stop the tracker before archiving a movie.")
        if self.launcher.archive_confirmed_run(catalog, run.run_id) is None:
            raise PickerError(409, "The movie was not archived. The reason is under Activity.")

    def _continue(self, catalog: RunCatalog, run: Any) -> None:
        try:
            parsed = parse_movie_link(run.link)
        except WatchlistError:
            raise PickerError(409, "The saved link of this movie is not usable.") from None
        try:
            self._add_entry(parsed, catalog.continue_run(run.run_id, now_ms=self._clock_ms()))
        except WatchlistError as exc:
            raise PickerError(503, f"The movie is live again, but its choices were not set up: {exc}") from None

    # -- history -------------------------------------------------------

    def report_file(self, name: str) -> Path:
        """A generated report page, or 404; never anything outside the report folder."""
        root = self.launcher.paths.report_dir.resolve()
        if not re.fullmatch(r"(runs/)?[A-Za-z0-9][A-Za-z0-9._-]*\.html", name):
            raise PickerError(404, "Not found.")
        target = (root / name).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise PickerError(404, "Not found.")
        return target

    def history_page(self, body: Mapping[str, Any]) -> str:
        """Report name for all movies (no run_id) or one; built first when it is missing."""
        run_id = body.get("run_id")
        with self._open_catalog() as catalog:
            viewer = self.launcher._build_viewer(catalog)
            if run_id is None:
                target = viewer.index_path()
                if not target.is_file():
                    viewer.safe_rebuild_after_sweep(force=True)
            else:
                run = catalog.get_run(run_id) if isinstance(run_id, str) else None
                if run is None:
                    raise PickerError(404, "Unknown movie (field 'run_id').")
                target = run.report_path or viewer.run_page_path(run.run_id)
                if not target.is_file():
                    built = viewer.build_run_page(run.run_id, force=True, include_archived=True)
                    target = built.main_path or target
        root = self.launcher.paths.report_dir.resolve()
        if not target.is_file() or not target.resolve().is_relative_to(root):
            raise PickerError(404, "There is no seat history for this movie yet.")
        return target.resolve().relative_to(root).as_posix()


class AppHandler(PickerHandler):
    def _check_token(self) -> None:
        super()._check_token()
        self.server.service.last_seen = time.monotonic()

    def _send_page(self, path: str) -> bool:
        prefix = f"/report/{self.server.report_key}/"
        if path.startswith(prefix):
            page = self.server.service.report_file(path[len(prefix):])
            self._send(200, page.read_bytes(), _HTML, REPORT_CSP)
            return True
        if path == "/shows":  # the picker page with the app's bar on top
            page = (PAGE_DIR / "index.html").read_bytes()
            script = b'<script src="/app.js"></script>'
            bar = b'<link rel="stylesheet" href="/shell.css"><script src="/nav.js"></script>'
            self._send(200, page.replace(script, bar + script), _HTML)
            return True
        static = APP_FILES.get(path)
        if static is None:
            return super()._send_page(path)
        payload = (APP_PAGE_DIR / static[0]).read_bytes()
        self._send(200, payload, static[1], HISTORY_CSP if path == "/history" else CSP)
        return True

    def _get(self) -> None:
        reads = {"/api/home": "home", "/api/tracker": "tracker", "/api/connections": "connections_page"}
        if self.path not in reads:
            super()._get()
            return
        self._check_source(need_origin=False)
        self._check_token()
        self._json(200, getattr(self.server.service, reads[self.path])())

    def _actions(self) -> dict[str, Callable[[Mapping[str, Any]], Mapping[str, Any]]]:
        service = self.server.service
        actions = {
            **super()._actions(),
            "/api/tracker": service.tracker_action,
            "/api/run": service.run_action,
            "/api/mode": service.set_mode,
            "/api/options": service.set_options,
            "/api/district": service.open_district,
            "/api/history": lambda body: {
                "url": f"/report/{self.server.report_key}/{quote(service.history_page(body))}"
            },
        }
        links = service.connections
        if links is not None:
            actions.update({
                "/api/alerts": links.save_channel, "/api/alerts/test": links.test,
                "/api/bridge": links.bridge_action, "/api/pairing": links.pairing,
            })
        return actions


class AppServer(PickerServer):
    handler_class = AppHandler

    def __init__(self, service: AppService) -> None:
        super().__init__(service)
        self.report_key = secrets.token_urlsafe(24)


def build_app_service(
    make_launcher: Callable[..., MultiMovieLauncher],
    worker_command: Callable[[Any], list[str]],
) -> AppService:
    control = TrackerControl(make_launcher, worker_command=worker_command)
    launcher = make_launcher(print_fn=control.log)
    service = launcher.build_picker_service(AppService)
    service.attach(launcher, control)
    return service


def run_app(
    service: AppService,
    open_window: Callable[[str], Any],
    *,
    make_tray: Callable[..., Any] | None = None,
    poll_s: float = 0.5,
    window_gone_s: float = WINDOW_GONE_S,
) -> None:
    """Serve the app. With a tray icon, closing the window frees its Firefox and keeps tracking;
    without one, closing the window ends the app and stops the tracker cleanly."""
    server = AppServer(service)
    threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/#{server.token}"
    window: Any = None
    window_lock = threading.Lock()

    def _open() -> None:
        nonlocal window
        with window_lock:
            if window is None or window.poll() is not None:
                window = open_window(url)
                service.last_seen = time.monotonic()

    def _toggle() -> None:
        action = "start" if service.control.state == "stopped" else "stop"
        try:
            service.tracker_action({"action": action})
        except PickerError as exc:
            tray.notify("Seat tracker", exc.message)

    tray = None
    if make_tray is not None:
        tray = make_tray(
            on_open=_open, on_toggle=_toggle, on_quit=server.stop_event.set,
            is_tracking=lambda: service.control.state == "running",
        )
        service.background = tray.start()
    told = False
    try:
        _open()
        if service.phone is not None:
            service.phone.start()
        while not server.stop_event.wait(poll_s):
            gone = window.poll() is not None and time.monotonic() - service.last_seen > window_gone_s
            if gone and not service.background:
                break
            if gone and not told:
                told = True
                tray.notify("Seat tracker is still running", "Click the icon to open it, or right-click to quit.")
    except KeyboardInterrupt:
        pass
    finally:
        service.close()
        if service.phone is not None:
            service.phone.stop()
        service.control.stop()
        service.control.wait()
        if service.connections is not None:
            service.connections.bridge.stop()
        service.wait_idle()
        server.shutdown()
        server.server_close()
        if tray is not None:
            tray.stop()


def worker_python() -> str:
    """The console Python next to pythonw.exe; its window is hidden by CREATE_NO_WINDOW."""
    exe = Path(sys.executable)
    console = exe.with_name("python.exe")
    return str(console if exe.name.lower() == "pythonw.exe" and console.is_file() else exe)
