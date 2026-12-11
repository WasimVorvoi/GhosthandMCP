"""Whether this process is allowed to drive the window it is about to click.

Windows enforces User Interface Privilege Isolation: synthetic input from a
lower integrity level into a higher one is discarded. Not refused - discarded.
`SendInput` reports success, `pyautogui.click` returns normally, and the tool
call comes back saying it clicked. Nothing happened.

That silent success is the problem this module exists to remove. A tool that
reports a click it did not perform sends Claude off reasoning about a dialog
that never opened, and the user watches it get further and further from the
truth. An error naming the cause is recoverable; a false success is not.

So before acting on a point, `blocked_reason` asks what owns the window there
and compares its integrity level with ours. If the target sits higher, the tool
says so and names the fix instead of pretending.

Two things this deliberately does NOT do:

- It does not elevate. A running process cannot raise its own integrity level;
  that needs a fresh process via UAC, and a fresh process cannot inherit the
  stdio pipe that IS the MCP connection. The only real fix is for the user to
  start their MCP client elevated, which is what the message tells them.
- It does not touch the UAC consent dialog. That renders on a separate secure
  desktop precisely so that no process can screenshot it or click it, which is
  the control that stops software approving its own elevation. The user clicks
  that one by hand.

Every function here answers with a value and never raises. A diagnostic that
can fail a tool call is worse than no diagnostic.
"""

from __future__ import annotations

import ctypes
import sys

TOKEN_QUERY = 0x0008
TOKEN_INTEGRITY_LEVEL = 25  # TokenIntegrityLevel
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# Standard integrity RIDs. The values matter only in their ordering.
INTEGRITY_UNTRUSTED = 0x0000
INTEGRITY_LOW = 0x1000
INTEGRITY_MEDIUM = 0x2000
INTEGRITY_HIGH = 0x3000
INTEGRITY_SYSTEM = 0x4000

_NAMES = {
    INTEGRITY_UNTRUSTED: "untrusted",
    INTEGRITY_LOW: "low",
    INTEGRITY_MEDIUM: "medium",
    INTEGRITY_HIGH: "high (elevated)",
    INTEGRITY_SYSTEM: "system",
}

#: Off Windows there is no UIPI and no integrity level to compare, so every
#: lookup answers None -- which explain_block already reads as "let the action
#: try". Nothing below the guard is touched on macOS or Linux.
_WINDOWS = sys.platform == "win32"

if _WINDOWS:
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    # Handles are 64-bit. Without argtypes ctypes truncates them to 32 bits and the
    # call fails in a way that looks like the window simply does not exist.
    _user32.WindowFromPoint.argtypes = [wintypes.POINT]
    _user32.WindowFromPoint.restype = wintypes.HWND
    _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetAncestor.restype = wintypes.HWND
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                 ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetCurrentProcess.argtypes = []
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE

    _advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                           ctypes.POINTER(wintypes.HANDLE)]
    _advapi32.OpenProcessToken.restype = wintypes.BOOL
    _advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetTokenInformation.restype = wintypes.BOOL
    _advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    _advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    _advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    _advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)

GA_ROOT = 2


def _token_integrity(process_handle) -> int | None:
    """Integrity RID for an open process handle, or None if unreadable."""
    token = wintypes.HANDLE()
    if not _advapi32.OpenProcessToken(process_handle, TOKEN_QUERY,
                                      ctypes.byref(token)):
        return None
    try:
        size = wintypes.DWORD()
        # First call always fails; it is how the required size is obtained.
        _advapi32.GetTokenInformation(
            token, TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(size))
        if not size.value:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        if not _advapi32.GetTokenInformation(
                token, TOKEN_INTEGRITY_LEVEL, buffer, size, ctypes.byref(size)):
            return None
        # TOKEN_MANDATORY_LABEL is a SID_AND_ATTRIBUTES; the SID pointer is the
        # first member, and the integrity RID is that SID's last sub-authority.
        sid = ctypes.c_void_p.from_buffer(buffer).value
        count_ptr = _advapi32.GetSidSubAuthorityCount(sid)
        if not count_ptr:
            return None
        last = count_ptr[0] - 1
        rid_ptr = _advapi32.GetSidSubAuthority(sid, last)
        return int(rid_ptr[0]) if rid_ptr else None
    finally:
        _kernel32.CloseHandle(token)


def current_integrity() -> int | None:
    """This process's integrity RID."""
    if not _WINDOWS:
        return None
    try:
        return _token_integrity(_kernel32.GetCurrentProcess())
    except Exception:
        return None


def is_elevated() -> bool:
    level = current_integrity()
    return level is not None and level >= INTEGRITY_HIGH


def describe_integrity(level: int | None) -> str:
    if level is None:
        return "unknown"
    return _NAMES.get(level, f"0x{level:04x}")


def integrity_at(x: int, y: int) -> int | None:
    """Integrity RID of the process owning the top-level window at a point.

    Coordinates are real screen pixels, not model coordinates.
    """
    if not _WINDOWS:
        return None
    try:
        point = wintypes.POINT(int(x), int(y))
        hwnd = _user32.WindowFromPoint(point)
        if not hwnd:
            return None
        root = _user32.GetAncestor(hwnd, GA_ROOT) or hwnd
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
        if not pid.value:
            return None
        # QUERY_LIMITED_INFORMATION is granted across integrity levels; the
        # older QUERY_INFORMATION is not, which would make every elevated
        # window look unreadable rather than higher.
        handle = _kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not handle:
            return None
        try:
            return _token_integrity(handle)
        finally:
            _kernel32.CloseHandle(handle)
    except Exception:
        return None


#: Opening words of every refusal explain_block produces. run_sequence has to
#: tell "this step was refused" from "this step worked" to decide whether the
#: rest of the batch should run, and matching a prefix it owns beats matching a
#: sentence someone will later reword.
BLOCK_PREFIX = "Blocked by Windows UIPI"


def is_block_message(text: str) -> bool:
    """True when a result string is a refusal rather than a completed action."""
    return text.startswith(BLOCK_PREFIX)


def explain_block(ours: int | None, theirs: int | None) -> str | None:
    """The message for a blocked point, or None when input will get through.

    Split out from the Win32 lookups so the decision itself is testable without
    a window, a desktop, or a particular privilege level.
    """
    if ours is None or theirs is None:
        return None  # unknown is not evidence of a block; let the action try
    if theirs <= ours:
        return None
    return (
        f"{BLOCK_PREFIX}: that window runs at {describe_integrity(theirs)} "
        f"integrity and this server runs at {describe_integrity(ours)}. Windows "
        f"silently discards synthetic input aimed at a higher-privileged window, "
        f"so the click would report success and do nothing. Restart your MCP "
        f"client (Claude Desktop or Claude Code) as Administrator and the tools "
        f"will work on this window. A running process cannot elevate itself."
    )


def blocked_reason(x: int, y: int) -> str | None:
    """Why input at this screen point would be discarded, or None if it is fine."""
    return explain_block(current_integrity(), integrity_at(x, y))
