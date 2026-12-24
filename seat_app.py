"""Desktop app for the seat tracker: one light window with every control. See open_app.bat."""

from __future__ import annotations

import ctypes
from functools import partial
from pathlib import Path
import sys

from src.app_server import APP_PAGE_DIR, build_app_service, run_app, worker_python
from src.app_window import FirefoxNotFoundError, open_window
from src.connections import BRIDGE_DIR, AlertSettings, BridgeControl, Connections
from src.district_window import DistrictWindow
from src.phone_link import PhoneApi, PhoneLink
from src.tray import Tray, ask_running_app_to_open
from track_movies import (
    ALERT_SETTINGS_PATH,
    ExclusiveFileLock,
    MultiMovieLauncher,
    TrackerPaths,
    _load_multi_bot_config,
    worker_command,
)

ROOT = Path(__file__).resolve().parent


def _tell(message: str) -> None:
    """Show a message even without a console (the app normally runs under pythonw)."""
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, message, "Seat tracker", 0x40)
    else:
        print(message)


def build(paths: TrackerPaths):
    """Wire every part of the app together; nothing is started here."""

    def _command(mode: object) -> list[str]:
        return [worker_python(), *worker_command(paths=paths, mode=mode)[1:], "--stop-with-stdin"]

    service = build_app_service(partial(MultiMovieLauncher, paths), _command)
    phone = PhoneLink(PhoneApi(service), lambda: _load_multi_bot_config().notifications)
    service.phone = phone
    service.connections = Connections(
        AlertSettings(ALERT_SETTINGS_PATH),
        BridgeControl(BRIDGE_DIR),
        _load_multi_bot_config,
        on_pairing_change=phone.reload,
        link_status=lambda: {"link": phone.state, "last_request_ms": phone.last_request_ms},
    )
    service.district = DistrictWindow(paths.multi_dir / "district_profile", ROOT / "firefox-extension")
    return service


def main() -> int:
    paths = TrackerPaths()
    app_lock = ExclusiveFileLock(paths.multi_dir / "app.lock")
    if not app_lock.acquire():
        if not ask_running_app_to_open():
            _tell("The seat tracker app is still starting or closing. Try again in a moment.")
        return 0
    try:
        service = build(paths)
        connections = service.connections
        if connections.notifications().whatsapp_bridge_enabled and connections.bridge.installed():
            connections.bridge.start()
        run_app(
            service,
            partial(open_window, paths.multi_dir / "app_profile"),
            make_tray=partial(Tray, APP_PAGE_DIR / "app.ico"),
        )
        return 0
    except FirefoxNotFoundError as exc:
        _tell(str(exc))
        return 1
    except Exception as exc:  # noqa: BLE001
        _tell(f"The seat tracker app stopped because of an error ({type(exc).__name__}).")
        return 1
    finally:
        app_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
