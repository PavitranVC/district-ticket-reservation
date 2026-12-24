"""A small Windows tray icon using only ctypes, so no extra package is needed."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
import logging
from pathlib import Path
import sys
import threading

logger = logging.getLogger("ticket_bot.tray")

WINDOW_CLASS = "SeatTrackerTrayWindow"
WM_DESTROY, WM_CLOSE, WM_COMMAND, WM_APP = 0x0002, 0x0010, 0x0111, 0x8000
WM_TRAY, WM_OPEN = WM_APP + 1, WM_APP + 2
WM_LBUTTONUP, WM_RBUTTONUP = 0x0202, 0x0205
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 1, 2, 4, 16
CMD_OPEN, CMD_TOGGLE, CMD_QUIT = 1, 2, 3
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.CFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class _WndClass(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HANDLE),
        ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
        ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
    ]


class _NotifyIconData(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HANDLE),
        ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256), ("uVersion", wintypes.UINT), ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD), ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wintypes.HANDLE),
    ]


def _user32() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("user32", use_last_error=True)
    for name, result, args in (
        ("DefWindowProcW", LRESULT, [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]),
        ("CreateWindowExW", wintypes.HWND, [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HANDLE, wintypes.HINSTANCE, wintypes.LPVOID]),
        ("LoadImageW", wintypes.HANDLE, [
            wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]),
        ("LoadIconW", wintypes.HANDLE, [wintypes.HINSTANCE, wintypes.LPVOID]),
        ("CreatePopupMenu", wintypes.HANDLE, []),
        ("AppendMenuW", wintypes.BOOL, [wintypes.HANDLE, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]),
        ("TrackPopupMenu", wintypes.BOOL, [
            wintypes.HANDLE, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.LPVOID]),
        ("DestroyMenu", wintypes.BOOL, [wintypes.HANDLE]),
        ("DestroyWindow", wintypes.BOOL, [wintypes.HWND]),
        ("SetForegroundWindow", wintypes.BOOL, [wintypes.HWND]),
        ("FindWindowW", wintypes.HWND, [wintypes.LPCWSTR, wintypes.LPCWSTR]),
        ("PostMessageW", wintypes.BOOL, [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]),
        ("GetMessageW", ctypes.c_int, [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]),
        ("DispatchMessageW", LRESULT, [ctypes.POINTER(wintypes.MSG)]),
        ("RegisterWindowMessageW", wintypes.UINT, [wintypes.LPCWSTR]),
        ("UnregisterClassW", wintypes.BOOL, [wintypes.LPCWSTR, wintypes.HINSTANCE]),
    ):
        function = getattr(lib, name)
        function.restype, function.argtypes = result, args
    return lib


def ask_running_app_to_open() -> bool:
    """Tell an app that already sits in the tray to show its window."""
    if sys.platform != "win32":
        return False
    user32 = _user32()
    window = user32.FindWindowW(WINDOW_CLASS, None)
    return bool(window) and bool(user32.PostMessageW(window, WM_OPEN, 0, 0))


class Tray:
    """Tray icon with Open, Start/Stop tracking and Quit; callbacks run on their own thread."""

    def __init__(
        self,
        icon_path: Path,
        *,
        on_open: Callable[[], None],
        on_toggle: Callable[[], None],
        on_quit: Callable[[], None],
        is_tracking: Callable[[], bool],
        window_class: str = WINDOW_CLASS,
    ) -> None:
        self._icon_path = Path(icon_path)
        self._callbacks = {CMD_OPEN: on_open, CMD_TOGGLE: on_toggle, CMD_QUIT: on_quit}
        self._is_tracking = is_tracking
        self._class = window_class
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self.hwnd: int | None = None

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        self._thread = threading.Thread(target=self._run, name="tray", daemon=True)
        self._thread.start()
        self._ready.wait(5)
        return self.hwnd is not None

    def stop(self) -> None:
        if self.hwnd is not None:
            self._user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
        if self._thread is not None:
            self._thread.join(5)

    def notify(self, title: str, text: str) -> None:
        if self.hwnd is not None:
            data = self._data(NIF_INFO)
            data.szInfoTitle, data.szInfo = title[:63], text[:255]
            self._shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(data))

    def _data(self, flags: int) -> _NotifyIconData:
        data = _NotifyIconData()
        data.cbSize = ctypes.sizeof(_NotifyIconData)
        data.hWnd, data.uID, data.uFlags = self.hwnd, 1, flags
        data.uCallbackMessage, data.hIcon, data.szTip = WM_TRAY, self._icon, "Seat tracker"
        return data

    def _add_icon(self) -> bool:
        return bool(self._shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._data(NIF_MESSAGE | NIF_ICON | NIF_TIP))))

    def _run(self) -> None:
        try:
            self._user32 = _user32()
            self._shell32 = ctypes.WinDLL("shell32")
            self._shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NotifyIconData)]
            kernel32 = ctypes.WinDLL("kernel32")
            kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            instance = kernel32.GetModuleHandleW(None)
            self._icon = self._user32.LoadImageW(None, str(self._icon_path), 1, 0, 0, 0x0010 | 0x0040) or (
                self._user32.LoadIconW(None, 32512)
            )
            self._taskbar_created = self._user32.RegisterWindowMessageW("TaskbarCreated")
            self._proc = WNDPROC(self._on_message)  # keep a reference for as long as the window lives
            wndclass = _WndClass(lpfnWndProc=self._proc, hInstance=instance, lpszClassName=self._class)
            self._user32.RegisterClassW(ctypes.byref(wndclass))
            hwnd = self._user32.CreateWindowExW(0, self._class, "Seat tracker", 0, 0, 0, 0, 0, None, None, instance, None)
            if not hwnd:
                return
            self.hwnd = hwnd
            if not self._add_icon():
                self.hwnd = None
                self._user32.DestroyWindow(hwnd)
        except Exception as exc:  # noqa: BLE001 - the app works without a tray icon
            logger.warning("[TRAY] Not available (%s).", type(exc).__name__)
            self.hwnd = None
        finally:
            self._ready.set()
        if self.hwnd is None:
            return
        message = wintypes.MSG()
        while self._user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            self._user32.DispatchMessageW(ctypes.byref(message))
        self._user32.UnregisterClassW(self._class, instance)

    def _on_message(self, hwnd: int, message: int, wparam: int, lparam: int) -> int:
        if message == WM_OPEN or (message == WM_TRAY and lparam == WM_LBUTTONUP):
            self._call(CMD_OPEN)
        elif message == WM_TRAY and lparam == WM_RBUTTONUP:
            self._show_menu(hwnd)
        elif message == WM_COMMAND:
            self._call(wparam & 0xFFFF)
        elif message == self._taskbar_created:  # Explorer restarted, so the icon is gone
            self._add_icon()
        elif message == WM_CLOSE:
            self._user32.DestroyWindow(hwnd)
        elif message == WM_DESTROY:
            self._shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._data(0)))
            self.hwnd = None
            self._user32.PostQuitMessage(0)
        else:
            return self._user32.DefWindowProcW(hwnd, message, wparam, lparam)
        return 0

    def _show_menu(self, hwnd: int) -> None:
        menu = self._user32.CreatePopupMenu()
        toggle = "Stop tracking" if self._is_tracking() else "Start tracking"
        for command, text in ((CMD_OPEN, "Open seat tracker"), (CMD_TOGGLE, toggle), (CMD_QUIT, "Quit")):
            self._user32.AppendMenuW(menu, 0, command, text)
        point = wintypes.POINT()
        self._user32.GetCursorPos(ctypes.byref(point))
        self._user32.SetForegroundWindow(hwnd)  # otherwise the menu stays open when clicking away
        self._user32.TrackPopupMenu(menu, 0x0002, point.x, point.y, 0, hwnd, None)
        self._user32.DestroyMenu(menu)

    def _call(self, command: int) -> None:
        callback = self._callbacks.get(command)
        if callback is not None:
            threading.Thread(target=self._safely, args=(callback,), daemon=True).start()

    @staticmethod
    def _safely(callback: Callable[[], None]) -> None:
        try:
            callback()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TRAY] Action failed (%s).", type(exc).__name__)
