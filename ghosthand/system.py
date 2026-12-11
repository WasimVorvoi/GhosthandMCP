"""Which desktop this server is driving, and what that desktop will not allow.

Windows is the platform Ghosthand was built and tested on. macOS and Linux run
the same core -- screenshots through mss, mouse and keyboard through pyautogui,
the clipboard paste -- but none of the Windows-only layers: the name-based
`find`/`read`/`set_value` (Windows UI Automation), the marker and badge that are
hidden from screen capture (SetWindowDisplayAffinity), and the UIPI privilege
check. Those modules ask `IS_WINDOWS` and stand down instead of failing.

macOS and Linux support is EXPERIMENTAL and has not been tested on a real Mac or
a real Linux desktop. Treat every statement below about them as the documented
behaviour of the libraries involved, not as something measured here.

The permission checks follow the same rule as `privilege.py`: an action that is
silently discarded must be reported, not described as a success. macOS drops
synthetic input from a process that has not been granted Accessibility, and
returns wallpaper-only screenshots without Screen Recording; Linux under a
Wayland session generally refuses both to programs that are not X11 clients.
Every function here answers with a value and never raises.
"""

from __future__ import annotations

import ctypes
import os
import sys

IS_WINDOWS = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")


def name(platform: str | None = None) -> str:
    """Human name of a sys.platform value, for messages."""
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        return "Windows"
    if platform == "darwin":
        return "macOS"
    if platform.startswith("linux"):
        return "Linux"
    return platform


#: Said once wherever the server reports what it can do off Windows, so the
#: wording cannot drift between the instructions and get_screen_info.
EXPERIMENTAL_NOTE = (
    "Ghosthand's support for this platform is experimental and untested; "
    "it was built and tested on Windows."
)


def _mac_framework(path: str):
    try:
        return ctypes.cdll.LoadLibrary(path)
    except Exception:
        return None


def mac_accessibility_trusted() -> bool | None:
    """Whether macOS lets this process post mouse and keyboard events.

    None when it cannot be determined, which is not evidence of a problem.
    """
    if not IS_MAC:
        return None
    lib = _mac_framework(
        "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
    if lib is None:
        return None
    try:
        fn = lib.AXIsProcessTrusted
        fn.argtypes = []
        fn.restype = ctypes.c_bool
        return bool(fn())
    except Exception:
        return None


def mac_screen_capture_allowed() -> bool | None:
    """Whether macOS lets this process capture other applications' windows.

    CGPreflightScreenCaptureAccess exists from macOS 10.15. None when unknown.
    """
    if not IS_MAC:
        return None
    lib = _mac_framework(
        "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    if lib is None:
        return None
    try:
        fn = lib.CGPreflightScreenCaptureAccess
        fn.argtypes = []
        fn.restype = ctypes.c_bool
        return bool(fn())
    except Exception:
        return None


def linux_session(environ: dict | None = None) -> str:
    """'x11', 'wayland' or 'unknown', from the environment the server inherited."""
    env = os.environ if environ is None else environ
    kind = env.get("XDG_SESSION_TYPE", "").strip().lower()
    if kind in ("x11", "wayland"):
        return kind
    if env.get("WAYLAND_DISPLAY"):
        return "wayland"
    if env.get("DISPLAY"):
        return "x11"
    return "unknown"


def explain_limits(platform: str, *, accessibility: bool | None = None,
                   screen_capture: bool | None = None,
                   session: str = "unknown") -> str:
    """What this desktop will silently refuse, as one paragraph, or "".

    Pure, so the wording for every platform can be tested from any platform.
    """
    if platform == "win32":
        return ""
    parts = [f" {EXPERIMENTAL_NOTE}"]
    if platform == "darwin":
        if accessibility is False:
            parts.append(
                " macOS has NOT granted Accessibility to the app that launched "
                "this server, so clicks and keystrokes will be silently "
                "discarded. The user enables it in System Settings > Privacy & "
                "Security > Accessibility for Claude (or their terminal) and "
                "restarts it.")
        if screen_capture is False:
            parts.append(
                " macOS has NOT granted Screen Recording, so screenshots will "
                "show only the desktop wallpaper and menu bar. The user enables "
                "it in System Settings > Privacy & Security > Screen Recording "
                "and restarts the app.")
        parts.append(
            " Keyboard shortcuts on macOS use cmd, not ctrl: send 'cmd+s', not "
            "'ctrl+s'.")
    elif platform.startswith("linux"):
        if session == "wayland":
            parts.append(
                " This is a Wayland session. Wayland generally refuses "
                "synthetic input and screen capture to ordinary programs, so "
                "clicks may do nothing and screenshots may be blank; an X11 "
                "session is what this server needs.")
    return "".join(parts)


def current_limits() -> str:
    """explain_limits for the platform this process is actually running on."""
    try:
        if IS_MAC:
            return explain_limits(
                sys.platform,
                accessibility=mac_accessibility_trusted(),
                screen_capture=mac_screen_capture_allowed())
        if IS_LINUX:
            return explain_limits(sys.platform, session=linux_session())
        return explain_limits(sys.platform)
    except Exception:
        return ""
