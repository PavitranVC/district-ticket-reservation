"""Open the installed Firefox as an app-style window: own profile, no tabs or address bar."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

_USER_JS = """\
// Written by the seat tracker app at every start.
user_pref("toolkit.legacyUserProfileCustomizations.stylesheets", true);
user_pref("browser.tabs.inTitlebar", 0);
user_pref("taskbar.grouping.useprofile", true);
user_pref("browser.link.open_newwindow", 1);
user_pref("browser.startup.page", 0);
user_pref("browser.startup.homepage", "about:blank");
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("browser.sessionstore.resume_from_crash", false);
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.aboutwelcome.enabled", false);
user_pref("datareporting.healthreport.uploadEnabled", false);
user_pref("signon.rememberSignons", false);
"""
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


def prepare_profile(profile: Path) -> None:
    """Create or update the app's own profile; the user's normal profile is never touched."""
    (profile / "chrome").mkdir(parents=True, exist_ok=True)
    (profile / "user.js").write_text(_USER_JS, encoding="utf-8")
    (profile / "chrome" / "userChrome.css").write_text(_USER_CHROME, encoding="utf-8")


def window_command(firefox: Path, profile: Path, url: str) -> list[str]:
    # -wait-for-browser keeps this process alive until the window is closed.
    return [str(firefox), "-no-remote", "-wait-for-browser", "-profile", str(profile), "-url", url]


def open_window(profile: Path, url: str) -> subprocess.Popen[bytes]:
    firefox = find_firefox()
    prepare_profile(profile)
    return subprocess.Popen(window_command(firefox, profile.resolve(), url))  # noqa: S603
