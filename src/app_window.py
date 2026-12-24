"""Open the installed Firefox as an app-style window: own profile, no tabs or address bar."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

# Fewer processes and caches. None of these change what a website can do or see.
LIGHT_PREFS: dict[str, object] = {
    "dom.ipc.processPrelaunch.enabled": False,
    "dom.ipc.keepProcessesAlive.web": 0,
    "browser.sessionhistory.max_total_viewers": 0,
    "browser.cache.memory.capacity": 32768,
    "browser.tabs.unloadOnLowMemory": True,
    "browser.newtabpage.enabled": False,
    "browser.newtab.preload": False,
    "browser.shell.checkDefaultBrowser": False,
    "browser.aboutwelcome.enabled": False,
    "datareporting.healthreport.uploadEnabled": False,
    "app.normandy.enabled": False,
    "app.shield.optoutstudies.enabled": False,
    "network.prefetch-next": False,
    "network.dns.disablePrefetch": True,
}
_APP_PREFS: dict[str, object] = {
    **LIGHT_PREFS,
    # This window only ever shows the app's own local pages, so one page process is enough.
    "dom.ipc.processCount": 1,
    "fission.autostart": False,
    "browser.cache.disk.enable": False,
    "toolkit.legacyUserProfileCustomizations.stylesheets": True,
    "browser.tabs.inTitlebar": 0,
    "taskbar.grouping.useprofile": True,
    "browser.link.open_newwindow": 1,
    "browser.startup.page": 0,
    "browser.startup.homepage": "about:blank",
    "browser.startup.homepage_override.mstone": "ignore",
    "browser.sessionstore.resume_from_crash": False,
    "signon.rememberSignons": False,
}
_USER_CHROME = """\
/* Written by the seat tracker app at every start: the window shows only the app. */
#TabsToolbar, #nav-bar, #PersonalToolbar, #sidebar-main { visibility: collapse !important; }
"""


class FirefoxNotFoundError(RuntimeError):
    """Raised when no installed Firefox can be found."""


def find_firefox() -> Path:
    candidates = [
        Path(os.environ[name]) / "Mozilla Firefox" / "firefox.exe"
        for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
        if os.environ.get(name)
    ]
    on_path = shutil.which("firefox")
    if on_path:
        candidates.append(Path(on_path))
    for path in candidates:
        if path.is_file():
            return path
    raise FirefoxNotFoundError("Firefox is not installed. Install it from firefox.com, then try again.")


def write_prefs(profile: Path, prefs: dict[str, object]) -> None:
    """Write ``user.js`` in one of the app's own profiles; it is applied at every start."""
    profile.mkdir(parents=True, exist_ok=True)
    lines = [f"user_pref({json.dumps(name)}, {json.dumps(value)});" for name, value in prefs.items()]
    (profile / "user.js").write_text("\n".join(lines) + "\n", encoding="utf-8")


def prepare_profile(profile: Path) -> None:
    """Create or update the app window's profile; the user's normal profile is never touched."""
    write_prefs(profile, _APP_PREFS)
    (profile / "chrome").mkdir(exist_ok=True)
    (profile / "chrome" / "userChrome.css").write_text(_USER_CHROME, encoding="utf-8")


def window_command(firefox: Path, profile: Path, url: str) -> list[str]:
    # -wait-for-browser keeps this process alive until the window is closed.
    return [str(firefox), "-no-remote", "-wait-for-browser", "-profile", str(profile), "-url", url]


def open_window(profile: Path, url: str) -> subprocess.Popen[bytes]:
    firefox = find_firefox()
    prepare_profile(profile)
    return subprocess.Popen(window_command(firefox, profile.resolve(), url))  # noqa: S603
