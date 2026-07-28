"""Windows clipboard access, used to paste text rather than type it.

Synthesising a key event per character races the target application's message
pump: a capital needs shift held across the keystroke, and if the app has not
processed the shift keydown yet it records the unshifted character. Observed
in practice as "Milk" arriving as "milk" and "Onions" as "ions".

Raising the inter-key delay only makes that race less likely; it cannot remove
it. Pasting removes it, because there are no per-character events at all. It
also handles text that cannot be typed at all through synthetic keystrokes -
accented characters, emoji, CJK.

Every handle here needs explicit argtypes. Without them ctypes truncates a
64-bit HGLOBAL to a 32-bit int and the call fails with an overflow.
"""

from __future__ import annotations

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
