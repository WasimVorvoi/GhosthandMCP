"""Clipboard access, used to paste text rather than type it.

Synthesising a key event per character races the target application's message
pump: a capital needs shift held across the keystroke, and if the app has not
processed the shift keydown yet it records the unshifted character. Observed
in practice as "Milk" arriving as "milk" and "Onions" as "ions".

Raising the inter-key delay only makes that race less likely; it cannot remove
it. Pasting removes it, because there are no per-character events at all. It
also handles text that cannot be typed at all through synthetic keystrokes -
accented characters, emoji, CJK.

On Windows this talks to the Win32 clipboard directly. Every handle there needs
explicit argtypes: without them ctypes truncates a 64-bit HGLOBAL to a 32-bit
int and the call fails with an overflow.

On macOS and Linux (experimental, untested on real machines) it shells out to
the standard clipboard tools: pbcopy/pbpaste, or wl-copy/wl-paste, xclip or
xsel. When none is installed, `set_text` reports failure and the executor falls
back to typing, exactly as it does on Windows when the clipboard is locked.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

#: Ceiling on one clipboard command. They answer in milliseconds; this only
#: exists so a wedged helper cannot stall a tool call.
COMMAND_TIMEOUT = 2.0


def posix_commands(platform: str, environ: dict, which=shutil.which
                   ) -> tuple[list[str] | None, list[str] | None]:
    """(copy_command, paste_command) for a non-Windows desktop, or Nones.

    Pure apart from the injected `which`, so the choice is testable anywhere.
    Wayland's own tools come first in a Wayland session; xclip and xsel work in
    X11 sessions and, through XWayland, for X11 applications under Wayland.
    """
    if platform == "darwin":
        return ["pbcopy"], ["pbpaste"]
    if environ.get("WAYLAND_DISPLAY") and which("wl-copy") and which("wl-paste"):
        return ["wl-copy"], ["wl-paste", "--no-newline"]
    if which("xclip"):
        return (["xclip", "-selection", "clipboard"],
                ["xclip", "-selection", "clipboard", "-o"])
    if which("xsel"):
        return (["xsel", "--clipboard", "--input"],
                ["xsel", "--clipboard", "--output"])
    return None, None


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    _kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalUnlock.restype = wintypes.BOOL

    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.OpenClipboard.restype = wintypes.BOOL
    _user32.CloseClipboard.argtypes = []
    _user32.CloseClipboard.restype = wintypes.BOOL
    _user32.EmptyClipboard.argtypes = []
    _user32.EmptyClipboard.restype = wintypes.BOOL
    _user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    _user32.SetClipboardData.restype = wintypes.HANDLE
    _user32.GetClipboardData.argtypes = [wintypes.UINT]
    _user32.GetClipboardData.restype = wintypes.HANDLE

    def available() -> bool:
        return True

    def get_text() -> str | None:
        """Current clipboard text, or None if empty, non-text, or unreadable."""
        try:
            if not _user32.OpenClipboard(None):
                return None
            try:
                handle = _user32.GetClipboardData(CF_UNICODETEXT)
                if not handle:
                    return None
                pointer = _kernel32.GlobalLock(wintypes.HGLOBAL(handle))
                if not pointer:
                    return None
                try:
                    return ctypes.c_wchar_p(pointer).value
                finally:
                    _kernel32.GlobalUnlock(wintypes.HGLOBAL(handle))
            finally:
                _user32.CloseClipboard()
        except Exception:
            return None

    def set_text(text: str) -> bool:
        """Put text on the clipboard. Returns whether it worked."""
        try:
            buffer = ctypes.create_unicode_buffer(text)
            size = ctypes.sizeof(buffer)
            handle = _kernel32.GlobalAlloc(GMEM_MOVEABLE, size)
            if not handle:
                return False
            pointer = _kernel32.GlobalLock(handle)
            if not pointer:
                return False
            ctypes.memmove(pointer, buffer, size)
            _kernel32.GlobalUnlock(handle)

            if not _user32.OpenClipboard(None):
                return False
            try:
                _user32.EmptyClipboard()
                # Ownership of the handle transfers to the clipboard on success,
                # so it must not be freed here.
                return bool(_user32.SetClipboardData(CF_UNICODETEXT, handle))
            finally:
                _user32.CloseClipboard()
        except Exception:
            return False

else:
    def _env() -> dict:
        # pbcopy/pbpaste pick their text encoding from the locale; an MCP
        # client can launch the server with none set, which turns every
        # non-ASCII character into something else. Force UTF-8.
        env = dict(os.environ)
        if "UTF-8" not in env.get("LANG", "").upper():
            env["LANG"] = "en_US.UTF-8"
        return env

    def available() -> bool:
        copy, paste = posix_commands(sys.platform, os.environ)
        return copy is not None and paste is not None

    def get_text() -> str | None:
        """Current clipboard text, or None if unreadable or no tool is installed."""
        try:
            _copy, paste = posix_commands(sys.platform, os.environ)
            if paste is None:
                return None
            result = subprocess.run(paste, capture_output=True,
                                    timeout=COMMAND_TIMEOUT, env=_env())
            if result.returncode != 0:
                return None
            return result.stdout.decode("utf-8", errors="replace")
        except Exception:
            return None

    def set_text(text: str) -> bool:
        """Put text on the clipboard. Returns whether it worked."""
        try:
            copy, _paste = posix_commands(sys.platform, os.environ)
            if copy is None:
                return False
            # xclip, xsel and wl-copy fork a process that keeps serving the
            # selection. If its stdout were a pipe we read, we would wait on it
            # forever, so the helper's output goes nowhere.
            result = subprocess.run(copy, input=text.encode("utf-8"),
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                    timeout=COMMAND_TIMEOUT, env=_env())
            return result.returncode == 0
        except Exception:
            return False
