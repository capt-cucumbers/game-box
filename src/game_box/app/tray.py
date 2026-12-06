"""Windows system tray icon for the GameBox desktop window."""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

logger = logging.getLogger(__name__)

_WM_DESTROY = 0x0002
_WM_CLOSE = 0x0010
_WM_LBUTTONUP = 0x0202
_WM_LBUTTONDBLCLK = 0x0203
_WM_RBUTTONUP = 0x0205
_WM_APP = 0x8000
_WM_TRAYICON = _WM_APP + 1

_NIM_ADD = 0x00000000
_NIM_DELETE = 0x00000002
_NIF_MESSAGE = 0x00000001
_NIF_ICON = 0x00000002
_NIF_TIP = 0x00000004

_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x00000010
_LR_DEFAULTSIZE = 0x00000040
_IDI_APPLICATION = 32512

_MF_STRING = 0x00000000
_TPM_LEFTALIGN = 0x0000
_TPM_BOTTOMALIGN = 0x0020
_TPM_RIGHTBUTTON = 0x0002
_TPM_RETURNCMD = 0x0100
_TPM_NONOTIFY = 0x0080

_MENU_OPEN_ID = 1001
_MENU_QUIT_ID = 1002
_TRAY_ICON_ID = 1


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
    ]


def _configure_win32_bindings() -> None:
    """Configure 64-bit-safe ctypes argtypes/restypes for Win32 tray APIs."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    shell32 = ctypes.windll.shell32
    lresult_t = getattr(wintypes, "LRESULT", ctypes.c_ssize_t)

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = lresult_t
    user32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = lresult_t
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wintypes.UINT
    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE,
        wintypes.LPCWSTR,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadIconW.restype = wintypes.HICON
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
    user32.SetMenuDefaultItem.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        ctypes.c_void_p,
    ]
    user32.TrackPopupMenu.restype = wintypes.BOOL
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL


def _load_tray_icon_handle(icon_path: Path) -> tuple[int, bool]:
    """Load a 16x16 HICON from disk or fall back to the default Windows application icon."""
    user32 = ctypes.windll.user32
    if icon_path.is_file():
        hicon = int(
            user32.LoadImageW(
                None,
                str(icon_path),
                _IMAGE_ICON,
                16,
                16,
                _LR_LOADFROMFILE | _LR_DEFAULTSIZE,
            )
            or 0
        )
        if hicon:
            return hicon, True
    fallback = int(user32.LoadIconW(None, ctypes.cast(_IDI_APPLICATION, wintypes.LPCWSTR)) or 0)
    return fallback, False


class WindowsTrayIcon:
    """Background Win32 system tray icon with left-click restore and right-click menu."""

    def __init__(
        self,
        *,
        icon_path: Path,
        tooltip: str = "GameBox",
        on_open: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        self._icon_path = icon_path
        self._tooltip = tooltip[:127]
        self._on_open = on_open
        self._on_quit = on_quit
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._hwnd: int = 0
        self._hicon: int = 0
        self._owns_hicon: bool = False
        self._wndproc_ref: object | None = None

    def start(self) -> bool:
        """Start the tray icon message loop thread on Windows."""
        if sys.platform != "win32" or self._thread is not None:
            return False
        self._stopped.clear()
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_loop, name="gamebox-tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)
        return self._hwnd != 0

    def stop(self) -> None:
        """Remove the tray icon and stop the Win32 message loop."""
        if sys.platform != "win32":
            return
        self._stopped.set()
        hwnd = self._hwnd
        if hwnd:
            try:
                ctypes.windll.user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
            except Exception:
                logger.debug("Failed to post WM_CLOSE to tray window.", exc_info=True)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        self._thread = None

    def _add_notify_icon(self, hwnd: int) -> bool:
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = _TRAY_ICON_ID
        nid.uFlags = _NIF_MESSAGE | _NIF_ICON | _NIF_TIP
        nid.uCallbackMessage = _WM_TRAYICON
        nid.hIcon = self._hicon
        nid.szTip = self._tooltip
        return bool(ctypes.windll.shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid)))

    def _remove_notify_icon(self, hwnd: int) -> None:
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = _TRAY_ICON_ID
        ctypes.windll.shell32.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(nid))

    def _show_context_menu(self, hwnd: int) -> None:
        user32 = ctypes.windll.user32
        hmenu = user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            user32.AppendMenuW(hmenu, _MF_STRING, _MENU_OPEN_ID, "Open GameBox")
            user32.AppendMenuW(hmenu, _MF_STRING, _MENU_QUIT_ID, "Quit")
            user32.SetMenuDefaultItem(hmenu, _MENU_OPEN_ID, False)

            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            cmd = int(
                user32.TrackPopupMenu(
                    hmenu,
                    _TPM_LEFTALIGN | _TPM_BOTTOMALIGN | _TPM_RIGHTBUTTON | _TPM_RETURNCMD | _TPM_NONOTIFY,
                    pt.x,
                    pt.y,
                    0,
                    hwnd,
                    None,
                )
                or 0
            )
        finally:
            user32.DestroyMenu(hmenu)

        if cmd == _MENU_OPEN_ID:
            self._dispatch_callback(self._on_open)
        elif cmd == _MENU_QUIT_ID:
            self._dispatch_callback(self._on_quit)

    @staticmethod
    def _dispatch_callback(fn: Callable[[], None]) -> None:
        threading.Thread(target=fn, daemon=True).start()

    def _run_loop(self) -> None:
        _configure_win32_bindings()
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        lresult_t = getattr(wintypes, "LRESULT", ctypes.c_ssize_t)
        wndproc_t = ctypes.WINFUNCTYPE(lresult_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

        taskbar_created_msg = int(user32.RegisterWindowMessageW("TaskbarCreated") or 0)
        class_name = f"GameBoxTrayWindow_{id(self)}"
        hinstance = kernel32.GetModuleHandleW(None)

        def _wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == _WM_TRAYICON:
                event = lparam & 0xFFFF
                if event in (_WM_LBUTTONUP, _WM_LBUTTONDBLCLK):
                    self._dispatch_callback(self._on_open)
                    return 0
                if event == _WM_RBUTTONUP:
                    self._show_context_menu(hwnd)
                    return 0
            elif taskbar_created_msg and msg == taskbar_created_msg:
                self._add_notify_icon(hwnd)
                return 0
            elif msg == _WM_CLOSE:
                self._remove_notify_icon(hwnd)
                user32.DestroyWindow(hwnd)
                return 0
            elif msg == _WM_DESTROY:
                self._remove_notify_icon(hwnd)
                user32.PostQuitMessage(0)
                return 0
            return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        wndproc_cb = wndproc_t(_wnd_proc)
        self._wndproc_ref = wndproc_cb

        wc = _WNDCLASSW()
        wc.lpfnWndProc = ctypes.cast(wndproc_cb, ctypes.c_void_p)
        wc.hInstance = hinstance
        wc.lpszClassName = class_name
        atom = user32.RegisterClassW(ctypes.byref(wc))
        if not atom:
            self._ready.set()
            return

        hwnd = int(
            user32.CreateWindowExW(0, class_name, "GameBoxTray", 0, 0, 0, 0, 0, None, None, hinstance, None) or 0
        )
        if not hwnd:
            user32.UnregisterClassW(class_name, hinstance)
            self._ready.set()
            return

        self._hwnd = hwnd
        self._hicon, self._owns_hicon = _load_tray_icon_handle(self._icon_path)
        self._add_notify_icon(hwnd)
        self._ready.set()

        msg = wintypes.MSG()
        try:
            while not self._stopped.is_set() and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._remove_notify_icon(hwnd)
            if self._owns_hicon and self._hicon:
                user32.DestroyIcon(self._hicon)
            self._hicon = 0
            self._hwnd = 0
            user32.UnregisterClassW(class_name, hinstance)
