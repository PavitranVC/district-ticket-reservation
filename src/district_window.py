"""A separate, normal-looking Firefox for District with the project's own extension loaded.

The extension is unsigned, and regular Firefox only accepts it as a temporary add-on. That is
done the way Mozilla's web-ext tool does it: over Firefox's local developer connection.
"""

from __future__ import annotations

import json
from pathlib import Path
import socket
import subprocess
import threading
import time
from typing import Any

from src.app_window import LIGHT_PREFS, find_firefox, write_prefs
from src.picker_server import PickerError

START_URL = "https://www.district.in/movies/"
UBLOCK_URL = "https://addons.mozilla.org/firefox/addon/ublock-origin/"  # Mozilla's official page
EXTENSION_ID = "district-ticket-watcher@ticket-reservation.local"
_PREFS = {
    **LIGHT_PREFS,
    "browser.startup.homepage_override.mstone": "ignore",
    "browser.sessionstore.resume_from_crash": False,
    "devtools.chrome.enabled": True,
    "devtools.debugger.remote-enabled": True,
    "devtools.debugger.prompt-connection": False,
    "devtools.debugger.force-local": True,
    # Keep the extension's settings between starts, although it is loaded fresh each time.
    "extensions.webextensions.keepStorageOnUninstall": True,
    "extensions.webextensions.keepUuidOnUninstall": True,
}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _DevConnection:
    """The few messages of Firefox's remote protocol needed to load one add-on."""

    def __init__(self, port: int, timeout_s: float = 30.0) -> None:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                self._socket = socket.create_connection(("127.0.0.1", port), 2)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.25)
        self._socket.settimeout(timeout_s)
        self._file = self._socket.makefile("rwb")
        self._read()  # greeting

    def _read(self) -> dict[str, Any]:
        length = b""
        while (char := self._file.read(1)) != b":":
            if not char.isdigit() or len(length) > 8:
                raise ConnectionError("unexpected answer")
            length += char
        return json.loads(self._file.read(int(length)))

    def request(self, to: str, kind: str, **values: Any) -> dict[str, Any]:
        data = json.dumps({"to": to, "type": kind, **values}).encode("utf-8")
        self._file.write(str(len(data)).encode("ascii") + b":" + data)
        self._file.flush()
        while True:
            answer = self._read()
            if answer.get("from") == to and ("type" not in answer or "error" in answer):
                if "error" in answer:
                    raise ConnectionError(str(answer["error"]))
                return answer

    def close(self) -> None:
        self._file.close()
        self._socket.close()


def load_extension(port: int, folder: Path) -> str:
    connection = _DevConnection(port)
    try:
        root = connection.request("root", "getRoot")
        try:
            answer = connection.request(
                root["addonsActor"], "installTemporaryAddon", addonPath=str(folder.resolve())
            )
            return str(answer["addon"]["id"])
        finally:
            # From now on Firefox asks the user before any other program may connect.
            connection.request(
                root["preferenceActor"], "setBoolPref", name="devtools.debugger.prompt-connection", value=True
            )
    finally:
        connection.close()


class DistrictWindow:
    def __init__(self, profile: Path, extension: Path) -> None:
        self._profile, self._extension = Path(profile), Path(extension)
        self._process: subprocess.Popen[bytes] | None = None
        self.extension_state = "off"

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def status(self) -> dict[str, Any]:
        return {"open": self.running, "extension": self.extension_state if self.running else "off"}

    def open(self, *, ublock: bool = False) -> dict[str, Any]:
        """Open District, or Mozilla's uBlock Origin page so the user can install it."""
        url = UBLOCK_URL if ublock else START_URL
        firefox = find_firefox()
        if self.running:  # the same profile hands the page to the window that is already open
            subprocess.Popen([str(firefox), "-profile", str(self._profile.resolve()), "-new-tab", url])  # noqa: S603
            return self.status()
        if not (self._extension / "manifest.json").is_file():
            raise PickerError(409, "The extension folder is missing.")
        port = _free_port()
        write_prefs(self._profile, _PREFS)
        self.extension_state = "loading"
        self._process = subprocess.Popen(  # noqa: S603
            [str(firefox), "-wait-for-browser", "-profile", str(self._profile.resolve()),
             "-start-debugger-server", str(port), "-url", url]
        )
        threading.Thread(target=self._load, args=(port,), name="district-extension", daemon=True).start()
        return self.status()

    def _load(self, port: int) -> None:
        try:
            self.extension_state = "on" if load_extension(port, self._extension) == EXTENSION_ID else "failed"
        except (OSError, ValueError, KeyError, TypeError):
            self.extension_state = "failed"
