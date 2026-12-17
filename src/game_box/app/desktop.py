import argparse
import contextlib
import ctypes
import json
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlencode, urlparse

import uvicorn

from game_box.app.config import BASE_DIR, CLOSE_TO_TRAY, HOST, LOG_LEVEL, PORT, RELOAD, get_api_key, is_allowed_host
from game_box.app.tray import WindowsTrayIcon

logger = logging.getLogger(__name__)


class DesktopWindowProtocol(Protocol):
    """Minimal window interface implemented by pywebview Window objects."""

    def load_url(self, url: str) -> None: ...

    def restore(self) -> None: ...

    def show(self) -> None: ...


def resolve_connect_host(host: str) -> str:
    """Resolve a client-connectable localhost address from a server bind host."""
    cleaned = host.strip()
    if cleaned in ("", "0.0.0.0", "::", "[::]"):
        return "127.0.0.1"
    return cleaned


def build_base_url(host: str, port: int) -> str:
    """Build the local HTTP base URL for the GameBox web server."""
    connect_host = resolve_connect_host(host)
    if ":" in connect_host and not connect_host.startswith("["):
        connect_host = f"[{connect_host}]"
    return f"http://{connect_host}:{port}"


def build_target_url(base_url: str, *, source_id: str | None = None, game_id: str | None = None) -> str:
    """Build the dashboard URL for optional source_id and game/query filters."""
    params: dict[str, str] = {}
    if source_id and source_id.strip():
        params["source_id"] = source_id.strip()
    if game_id and game_id.strip():
        params["q"] = game_id.strip()

    root = base_url.rstrip("/")
    if not params:
        return f"{root}/"
    return f"{root}/?{urlencode(params)}"


def resolve_navigation_url(
    base_url: str,
    *,
    source_id: str | None = None,
    game_id: str | None = None,
    url: str | None = None,
) -> str | None:
    """Resolve and validate a local navigation URL, or return None when only focusing."""
    if url and url.strip():
        raw = url.strip()
        if raw.startswith("/"):
            return f"{base_url.rstrip('/')}{raw}"
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not is_allowed_host(parsed.netloc):
            raise ValueError("Only local URLs may be opened in the desktop window.")
        return raw

    if (source_id and source_id.strip()) or (game_id and game_id.strip()):
        return build_target_url(base_url, source_id=source_id, game_id=game_id)

    return None


class DesktopController:
    """Thread-safe registry managing the active pywebview desktop window."""

    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._window: DesktopWindowProtocol | None = None
        self._is_minimized: bool = False

    def register_window(self, window: DesktopWindowProtocol) -> None:
        """Register the active desktop window instance."""
        with self._lock:
            self._window = window
            self._is_minimized = False

    def clear_window(self, window: DesktopWindowProtocol | None = None) -> None:
        """Unregister the active window if it matches the provided instance (or unconditionally)."""
        with self._lock:
            if window is None or self._window is window:
                self._window = None
                self._is_minimized = False

    def set_minimized(self, minimized: bool) -> None:
        """Record whether the desktop window is currently minimized."""
        with self._lock:
            self._is_minimized = minimized

    def has_window(self) -> bool:
        """Return True when a desktop window is currently registered."""
        with self._lock:
            return self._window is not None

    def open_target(self, target_url: str | None = None) -> bool:
        """Navigate (when target_url is set), restore if minimized, and focus the desktop window."""
        with self._lock:
            window = self._window
            was_minimized = self._is_minimized
            if window is None:
                return False
            if was_minimized:
                self._is_minimized = False

        if target_url:
            window.load_url(target_url)
        if was_minimized:
            window.restore()
        window.show()
        return True


desktop_controller: DesktopController = DesktopController()


def _load_webview() -> Any:
    """Lazily import pywebview so headless server imports never initialize GUI bindings."""
    import webview

    return webview


WINDOW_TITLE = "GameBox"
APP_USER_MODEL_ID = "DropDrive.GameBox"
DEFAULT_WINDOW_WIDTH = 1360
DEFAULT_WINDOW_HEIGHT = 860
MIN_WINDOW_WIDTH = 900
MIN_WINDOW_HEIGHT = 600
WINDOW_BACKGROUND_COLOR = "#1d232a"
SERVER_STARTUP_TIMEOUT_SECONDS = 15.0
HANDOFF_TIMEOUT_SECONDS = 1.5
_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x0010
_WM_SETICON = 0x0080
_ICON_SMALL = 0
_ICON_BIG = 1
_GCLP_HICON = -14
_GCLP_HICONSM = -34
_SM_CXICON = 11
_SM_CYICON = 12
_SM_CXSMICON = 49
_SM_CYSMICON = 50
_MB_ICONERROR = 0x0010


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for the GameBox desktop launcher."""
    parser = argparse.ArgumentParser(description="Launch GameBox in a native pywebview window.")
    parser.add_argument("-s", "--source-id", default=None, help="Optional source ID filter")
    parser.add_argument(
        "-g",
        "--game",
        "--game-id",
        "-q",
        "--q",
        dest="game_id",
        default=None,
        help="Optional game filter",
    )
    parser.add_argument(
        "--handoff-only",
        action="store_true",
        help="Forward navigation/focus to an already-running desktop window and exit.",
    )
    parser.add_argument("-elevated", "--elevated", action="store_true", help=argparse.SUPPRESS)
    return parser


def allow_set_foreground_window() -> None:
    """Permit an already-running instance to take foreground focus on Windows."""
    if sys.platform != "win32":
        return
    windll = getattr(ctypes, "windll", None)
    user32 = getattr(windll, "user32", None) if windll else None
    if user32 is not None and hasattr(user32, "AllowSetForegroundWindow"):
        with contextlib.suppress(Exception):
            user32.AllowSetForegroundWindow(-1)


@contextlib.contextmanager
def windowed_streams(log_dir: Path | None = None) -> Iterator[None]:
    """Ensure sys.stdout/sys.stderr are valid writable streams when running under pythonw.exe."""
    if sys.stdout is not None and sys.stderr is not None:
        yield
        return
    prev_stdout = sys.stdout
    prev_stderr = sys.stderr
    target_dir = log_dir or (BASE_DIR / "logs")
    target_path = Path(os.devnull)
    with contextlib.suppress(OSError):
        target_dir.mkdir(parents=True, exist_ok=True)
        candidate = target_dir / "desktop.log"
        with candidate.open("a", encoding="utf-8"):
            pass
        target_path = candidate
    with target_path.open("a", encoding="utf-8", buffering=1) as stream:
        try:
            if sys.stdout is None:
                sys.stdout = stream
            if sys.stderr is None:
                sys.stderr = stream
            yield
        finally:
            sys.stdout = prev_stdout
            sys.stderr = prev_stderr


def set_windows_app_id(app_id: str = APP_USER_MODEL_ID) -> None:
    """Assign an explicit AppUserModelID so Windows taskbar groups and icons belong to GameBox."""
    if sys.platform != "win32":
        return
    windll = getattr(ctypes, "windll", None)
    shell32 = getattr(windll, "shell32", None) if windll else None
    if shell32 is not None and hasattr(shell32, "SetCurrentProcessExplicitAppUserModelID"):
        with contextlib.suppress(Exception):
            shell32.SetCurrentProcessExplicitAppUserModelID(app_id)


def _extract_hwnd(window: Any) -> int | None:
    """Extract a native Win32 HWND integer from a pywebview window instance."""
    native = getattr(window, "native", None)
    raw_handle = getattr(native, "Handle", None) if native is not None else None
    if raw_handle is None:
        return None
    with contextlib.suppress(Exception):
        hwnd = int(raw_handle.ToInt64()) if hasattr(raw_handle, "ToInt64") else int(raw_handle)
        return hwnd if hwnd > 0 else None
    return None


def apply_windows_window_icon(window: Any, icon_path: Path) -> list[int]:
    """Load sized big/small HICONs onto both window and WinForms class before showing."""
    if sys.platform != "win32" or not icon_path.is_file():
        return []
    hwnd = _extract_hwnd(window)
    if not hwnd:
        return []
    windll = getattr(ctypes, "windll", None)
    user32 = getattr(windll, "user32", None) if windll else None
    if user32 is None:
        return []

    handles: list[int] = []
    with contextlib.suppress(Exception):
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.LoadImageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.SendMessageW.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        set_class_long = getattr(user32, "SetClassLongPtrW", None) or getattr(user32, "SetClassLongW", None)
        if set_class_long is not None:
            set_class_long.restype = ctypes.c_void_p
            set_class_long.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]

        big_w = int(user32.GetSystemMetrics(_SM_CXICON) or 32)
        big_h = int(user32.GetSystemMetrics(_SM_CYICON) or 32)
        small_w = int(user32.GetSystemMetrics(_SM_CXSMICON) or 16)
        small_h = int(user32.GetSystemMetrics(_SM_CYSMICON) or 16)

        h_big = int(user32.LoadImageW(None, str(icon_path), _IMAGE_ICON, big_w, big_h, _LR_LOADFROMFILE) or 0)
        h_small = int(user32.LoadImageW(None, str(icon_path), _IMAGE_ICON, small_w, small_h, _LR_LOADFROMFILE) or 0)
        hwnd_ptr = ctypes.c_void_p(hwnd)

        if h_big:
            handles.append(h_big)
            user32.SendMessageW(hwnd_ptr, _WM_SETICON, _ICON_BIG, ctypes.c_void_p(h_big))
            if set_class_long is not None:
                set_class_long(hwnd_ptr, _GCLP_HICON, ctypes.c_void_p(h_big))
        if h_small:
            handles.append(h_small)
            user32.SendMessageW(hwnd_ptr, _WM_SETICON, _ICON_SMALL, ctypes.c_void_p(h_small))
            if set_class_long is not None:
                set_class_long(hwnd_ptr, _GCLP_HICONSM, ctypes.c_void_p(h_small))
    return handles


def destroy_windows_icons(handles: list[int]) -> None:
    """Release temporary HICON handles loaded by apply_windows_window_icon."""
    if sys.platform != "win32" or not handles:
        return
    windll = getattr(ctypes, "windll", None)
    user32 = getattr(windll, "user32", None) if windll else None
    if user32 is None or not hasattr(user32, "DestroyIcon"):
        return
    user32.DestroyIcon.argtypes = [ctypes.c_void_p]
    for handle in handles:
        with contextlib.suppress(Exception):
            user32.DestroyIcon(ctypes.c_void_p(handle))


def show_error_dialog(title: str, message: str) -> None:
    """Show a native Windows error dialog only when launched without an attached console."""
    if sys.platform != "win32":
        return
    windll = getattr(ctypes, "windll", None)
    kernel32 = getattr(windll, "kernel32", None) if windll else None
    user32 = getattr(windll, "user32", None) if windll else None
    if kernel32 is None or user32 is None:
        return
    with contextlib.suppress(Exception):
        if kernel32.GetConsoleWindow() == 0:
            user32.MessageBoxW(None, message, title, _MB_ICONERROR)


def try_handoff_to_running(
    base_url: str,
    *,
    source_id: str | None = None,
    game_id: str | None = None,
    timeout: float = HANDOFF_TIMEOUT_SECONDS,
) -> tuple[str, dict[str, Any] | None]:
    """Attempt to hand off navigation/focus to an already-running GameBox instance."""
    allow_set_foreground_window()
    endpoint = f"{base_url.rstrip('/')}/api/v1/desktop/open"
    body = json.dumps({"source_id": source_id, "game_id": game_id}).encode("utf-8")
    headers = {"Content-Type": "application/json", "Origin": base_url.rstrip("/")}
    if api_key := get_api_key():
        headers["X-API-Key"] = api_key
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            payload = json.loads(raw) if raw else {}
            if isinstance(payload, dict) and payload.get("handled"):
                return ("handled", payload)
            return ("server_only", payload if isinstance(payload, dict) else None)
    except urllib.error.HTTPError as exc:
        logger.error(f"Existing GameBox instance rejected handoff with HTTP {exc.code}.")
        return ("server_error", {"status_code": exc.code})
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return ("not_running", None)


def wait_for_server_ready(
    base_url: str,
    server_thread: threading.Thread,
    *,
    timeout: float = SERVER_STARTUP_TIMEOUT_SECONDS,
    poll_interval: float = 0.05,
) -> bool:
    """Poll the local /health endpoint until Uvicorn is ready or the thread exits."""
    health_url = f"{base_url.rstrip('/')}/health"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not server_thread.is_alive():
            return False
        try:
            with urllib.request.urlopen(health_url, timeout=0.5) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, TimeoutError, OSError):
            pass
        time.sleep(poll_interval)
    return False


def _create_uvicorn_server() -> uvicorn.Server:
    """Construct an in-process Uvicorn server safe to run on a background thread."""
    config = uvicorn.Config(
        "game_box.app.main:app",
        host=HOST,
        port=PORT,
        log_level=LOG_LEVEL.lower(),
    )
    return uvicorn.Server(config)


def _run_desktop_impl(*, source_id: str | None = None, game_id: str | None = None, handoff_only: bool = False) -> int:
    """Core desktop window startup, single-instance handoff, and Uvicorn lifecycle."""
    base_url = build_base_url(HOST, PORT)
    handoff_status, _payload = try_handoff_to_running(base_url, source_id=source_id, game_id=game_id)

    if handoff_only:
        return 0 if handoff_status == "handled" else 1

    if handoff_status == "handled":
        logger.info("Focused existing GameBox desktop window.")
        return 0

    if handoff_status == "server_error":
        show_error_dialog(
            WINDOW_TITLE,
            f"An existing GameBox server on {base_url} rejected handoff.\n"
            "Check GAMEBOX_API_KEY configuration or server logs.",
        )
        return 1

    set_windows_app_id()

    own_server = handoff_status != "server_only"
    server: uvicorn.Server | None = None
    server_thread: threading.Thread | None = None

    if own_server:
        server = _create_uvicorn_server()
        server_thread = threading.Thread(target=server.run, daemon=True, name="gamebox_uvicorn")
        server_thread.start()
        if not wait_for_server_ready(base_url, server_thread):
            logger.error(f"GameBox server failed to become ready on {base_url}")
            server.should_exit = True
            server_thread.join(timeout=3.0)
            show_error_dialog(
                WINDOW_TITLE,
                f"GameBox server failed to start on {base_url}.\n\nSee logs/app.log or logs/desktop.log for details.",
            )
            return 1

    target_url = build_target_url(base_url, source_id=source_id, game_id=game_id)
    storage_dir = BASE_DIR / "data" / "app" / "webview"
    icon_path: Path = BASE_DIR / "assets" / "icon.ico"

    webview = _load_webview()
    window = webview.create_window(
        title=WINDOW_TITLE,
        url=target_url,
        width=DEFAULT_WINDOW_WIDTH,
        height=DEFAULT_WINDOW_HEIGHT,
        min_size=(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT),
        background_color=WINDOW_BACKGROUND_COLOR,
        text_select=True,
        zoomable=True,
    )
    if window is None:
        logger.error("Failed to create pywebview window.")
        if server is not None:
            server.should_exit = True
        if server_thread is not None:
            server_thread.join(timeout=3.0)
        show_error_dialog(
            WINDOW_TITLE,
            "Failed to create the GameBox desktop window.\n\nSee logs/app.log or logs/desktop.log for details.",
        )
        return 1

    icon_handles: list[int] = []
    quit_requested = threading.Event()
    tray_icon: WindowsTrayIcon | None = None

    def _on_before_show() -> None:
        icon_handles.extend(apply_windows_window_icon(window, icon_path))

    def _on_minimized() -> None:
        desktop_controller.set_minimized(True)

    def _on_restored() -> None:
        desktop_controller.set_minimized(False)

    def _on_closing() -> bool | None:
        if CLOSE_TO_TRAY and tray_icon is not None and not quit_requested.is_set():
            desktop_controller.set_minimized(False)
            hide_fn = getattr(window, "hide", None)
            if callable(hide_fn):
                hide_fn()
                return False
        return None

    def _on_closed() -> None:
        desktop_controller.clear_window(window)
        if server is not None:
            server.should_exit = True

    def _quit_from_tray() -> None:
        quit_requested.set()
        if tray_icon is not None:
            tray_icon.stop()
        destroy_fn = getattr(window, "destroy", None)
        if callable(destroy_fn):
            try:
                destroy_fn()
                return
            except Exception:
                logger.debug("Failed to destroy desktop window from tray.", exc_info=True)
        if server is not None:
            server.should_exit = True

    if CLOSE_TO_TRAY and sys.platform == "win32":
        tray_icon = WindowsTrayIcon(
            icon_path=icon_path,
            tooltip=WINDOW_TITLE,
            on_open=lambda: desktop_controller.open_target(None),
            on_quit=_quit_from_tray,
        )
        if not tray_icon.start():
            tray_icon = None

    if hasattr(window.events, "before_show"):
        window.events.before_show += _on_before_show
    if hasattr(window.events, "closing"):
        window.events.closing += _on_closing
    window.events.minimized += _on_minimized
    window.events.maximized += _on_restored
    window.events.restored += _on_restored
    window.events.closed += _on_closed

    desktop_controller.register_window(window)
    try:
        webview.start(
            icon=str(icon_path) if icon_path.is_file() else None,
            private_mode=False,
            storage_path=str(storage_dir),
            debug=RELOAD,
        )
    finally:
        if tray_icon is not None:
            tray_icon.stop()
        desktop_controller.clear_window(window)
        destroy_windows_icons(icon_handles)
        if server is not None:
            server.should_exit = True
        if server_thread is not None:
            server_thread.join(timeout=3.0)
            if server_thread.is_alive() and server is not None:
                server.force_exit = True
                server_thread.join(timeout=2.0)

    return 0


def run_desktop(*, source_id: str | None = None, game_id: str | None = None, handoff_only: bool = False) -> int:
    """Launch the GameBox pywebview window or hand off to an existing running instance."""
    with windowed_streams():
        return _run_desktop_impl(source_id=source_id, game_id=game_id, handoff_only=handoff_only)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for the GameBox pywebview desktop application."""
    args = build_parser().parse_args(argv)
    with windowed_streams():
        try:
            return run_desktop(source_id=args.source_id, game_id=args.game_id, handoff_only=args.handoff_only)
        except Exception as exc:
            logger.exception(f"Unhandled error in GameBox desktop app: {exc}")
            if not args.handoff_only:
                show_error_dialog(
                    WINDOW_TITLE,
                    f"GameBox encountered an unexpected error:\n{exc}\n\nSee logs/desktop.log for details.",
                )
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
