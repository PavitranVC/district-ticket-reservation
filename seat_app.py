"""Desktop app for the seat tracker: one Firefox window with every control. See open_app.bat."""

from __future__ import annotations

import ctypes
from functools import partial
from pathlib import Path
import sys

from src.app_server import build_app_service, run_app, worker_python
from src.app_window import FirefoxNotFoundError, open_window
from track_movies import ExclusiveFileLock, MultiMovieLauncher, TrackerPaths, worker_command


def _tell(message: str) -> None:
    """Show a message even without a console (the app normally runs under pythonw)."""
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, message, "Seat tracker", 0x40)
    else:
        print(message)


def main() -> int:
    paths = TrackerPaths()
    app_lock = ExclusiveFileLock(Path(paths.multi_dir) / "app.lock")
    if not app_lock.acquire():
        _tell("The seat tracker app is already open, or is still closing.")
        return 1

    def _command(mode: object) -> list[str]:
        command = worker_command(paths=paths, mode=mode)
        return [worker_python(), *command[1:], "--stop-with-stdin"]

    try:
        service = build_app_service(partial(MultiMovieLauncher, paths), _command)
        run_app(service, partial(open_window, Path(paths.multi_dir) / "app_profile"))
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
