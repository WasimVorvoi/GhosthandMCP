"""Bringing the user's Claude window back when a run ends.

While Ghosthand works, whatever it is driving sits in front of the window the
user typed their request into. When `finish` is called that window should come
back, so the user lands on Claude's answer instead of hunting for it.

Which window that is takes some care, because the MCP server is a child of the
client and owns no window of its own, and the obvious answer -- walk up the
process tree to the first ancestor with a window -- is wrong on a stock
Windows 11 machine. Measured arrangements:

- Claude Code in a console: the exact answer is the console itself. Attaching
  to the nearest ancestor's console and asking for its window gives the
  classic console window, or, under Windows Terminal, a pseudo-window that the
  Terminal window owns. This is the only route that works when Windows 11 has
  handed a console started from Explorer to Terminal: that Terminal process is
  no relation of ours (its parent is svchost), so no tree walk can reach it.
  See `console_home`.
- Claude Desktop, VS Code: an ancestor process owns the window (claude.exe,
  Code.exe), found by the tree walk in `pick_home`.
- A classic console the walk reaches: it belongs to the conhost.exe the shell
  started, a *child* of an ancestor, so console-host children are searched too.

The walk stops before explorer.exe. A console started from the Start menu or a
shortcut has Explorer as its parent, and Explorer's own windows are the taskbar
and File Explorer -- never the client.

When an ancestor owns several windows (two Windows Terminal windows), the one
that had focus when the run started wins: that is where the user typed.

The decisions are pure functions so they can be tested without a desktop; the
Win32 plumbing below them never raises, because a convenience must not be able
to fail the tool call it rides on. Off Windows everything answers None/False.
"""

from __future__ import annotations

import ctypes
import os
import sys
from dataclasses import dataclass
from typing import Callable

#: Processes that host a console window on behalf of the shell that started
#: them. conhost.exe for classic consoles; OpenConsole.exe is Windows
#: Terminal's, whose windows are hidden pseudo-windows and so never qualify.
CONSOLE_HOSTS = frozenset({"conhost.exe", "openconsole.exe"})

#: Where the walk stops. Never a candidate itself.
SHELL_ROOTS = frozenset({"explorer.exe"})

#: Guards against a pathological or cyclic parent table.
MAX_DEPTH = 16


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    name: str  # lower-case executable name


@dataclass(frozen=True)
class Win:
    hwnd: int
    pid: int
    #: Visible, unowned, not a tool window, not cloaked, has a size. Minimised
    #: windows still count: bringing those back is the point.
    usable: bool


def ancestors(pid: int, procs: dict[int, Proc],
              born: Callable[[int], float | None] | None = None) -> list[int]:
    """Parent, grandparent, ... of `pid`, nearest first, stopping at Explorer.

    `born` gives a process's creation time when known. A parent created after
    its child is a reused PID -- the real parent has exited -- so the walk
    stops there rather than wandering into an unrelated process tree.
    """
    chain: list[int] = []
    seen = {pid}
    current = procs.get(pid)
    while current is not None and len(chain) < MAX_DEPTH:
        parent = procs.get(current.ppid)
        if parent is None or parent.pid in seen or parent.pid == 0:
            break
        if parent.name in SHELL_ROOTS:
            break
        if born is not None:
            child_t, parent_t = born(current.pid), born(parent.pid)
            if child_t is not None and parent_t is not None and parent_t > child_t:
                break
        chain.append(parent.pid)
        seen.add(parent.pid)
        current = parent
    return chain


def pick_home(chain: list[int], procs: dict[int, Proc], windows: list[Win],
              hint: int | None = None) -> int | None:
    """The window to bring back, or None.

    `windows` is in Z-order, front first, as EnumWindows reports it, so the
    first usable window of the nearest qualifying ancestor is its most recently
    active one. `hint` is the window that had focus when the run began.
    """
    for ancestor in chain:
        owners = {ancestor} | {
            p.pid for p in procs.values()
            if p.ppid == ancestor and p.name in CONSOLE_HOSTS
        }
        mine = [w.hwnd for w in windows if w.usable and w.pid in owners]
        if mine:
            return hint if hint in mine else mine[0]
    return None


# --------------------------------------------------------------------------
# Win32. Everything below answers with a value and never raises.
# --------------------------------------------------------------------------

_WINDOWS = sys.platform == "win32"

if _WINDOWS:
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    GW_OWNER = 4
    GWL_EXSTYLE = -20
    WS_EX_TOOLWINDOW = 0x00000080
    SW_RESTORE = 9
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    # Handles are 64-bit; without argtypes ctypes truncates them to 32.
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.GetCurrentThreadId.argtypes = []
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetWindow.restype = wintypes.HWND
    _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = ctypes.c_long
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.BringWindowToTop.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    _user32.AttachThreadInput.restype = wintypes.BOOL


def snapshot_processes() -> dict[int, Proc]:
    """Every process's parent and name. Empty off Windows or on failure."""
    if not _WINDOWS:
        return {}
    procs: dict[int, Proc] = {}
    try:
        snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == _INVALID_HANDLE:
            return {}
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = _kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                procs[int(entry.th32ProcessID)] = Proc(
                    int(entry.th32ProcessID), int(entry.th32ParentProcessID),
                    entry.szExeFile.lower())
                ok = _kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            _kernel32.CloseHandle(snap)
    except Exception:
        return procs
    return procs


def process_birth(pid: int) -> float | None:
    """Creation time as a FILETIME count, or None if it cannot be read."""
    if not _WINDOWS:
        return None
    try:
        handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not _kernel32.GetProcessTimes(handle, ctypes.byref(created),
                                             ctypes.byref(exited),
                                             ctypes.byref(kernel),
                                             ctypes.byref(user)):
                return None
            return float((created.dwHighDateTime << 32) | created.dwLowDateTime)
        finally:
            _kernel32.CloseHandle(handle)
    except Exception:
        return None


def _is_cloaked(hwnd) -> bool:
    try:
        value = ctypes.c_int(0)
        result = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), 14, ctypes.byref(value), ctypes.sizeof(value))
        return result == 0 and value.value != 0
    except Exception:
        return False


def _usable(hwnd) -> bool:
    try:
        if not _user32.IsWindowVisible(hwnd):
            return False
        if _user32.GetWindow(hwnd, GW_OWNER):
            return False
        if _user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return False
        rect = wintypes.RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return False
        if rect.right <= rect.left or rect.bottom <= rect.top:
            return False
        return not _is_cloaked(hwnd)
    except Exception:
        return False


def snapshot_windows() -> list[Win]:
    """All top-level windows in Z-order, front first."""
    if not _WINDOWS:
        return []
    found: list[Win] = []

    def visit(hwnd, _lparam):
        try:
            pid = wintypes.DWORD()
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            found.append(Win(int(hwnd), int(pid.value), _usable(hwnd)))
        except Exception:
            pass
        return True

    try:
        _user32.EnumWindows(_WNDENUMPROC(visit), 0)
    except Exception:
        pass
    return found


def foreground() -> int | None:
    if not _WINDOWS:
        return None
    try:
        hwnd = _user32.GetForegroundWindow()
        return int(hwnd) if hwnd else None
    except Exception:
        return None


#: Runs in a throwaway process. It drops whatever console it inherited, attaches
#: to each candidate's console in turn, and prints the window that owns the
#: first one with a window. A console window is the one exact answer there is:
#: for a classic console it is the window itself, and for Windows Terminal it
#: is a hidden pseudo-window *owned by* the terminal window -- which matters,
#: because Windows 11 hands consoles started from Explorer to a Terminal
#: process that is no relation of ours (its parent is svchost).
#:
#: It is a separate process because attaching to a console is process-wide
#: state, and this server's lifeline is its stdio. Nothing here touches it.
_CONSOLE_PROBE = r"""
import ctypes, sys
from ctypes import wintypes
k = ctypes.WinDLL("kernel32"); u = ctypes.WinDLL("user32")
k.GetConsoleWindow.restype = wintypes.HWND
u.GetAncestor.restype = wintypes.HWND
u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
k.FreeConsole()
for pid in sys.argv[1:]:
    if not k.AttachConsole(int(pid)):
        continue
    h = k.GetConsoleWindow()
    root = u.GetAncestor(h, 3) if h else None
    k.FreeConsole()
    if root:
        print(int(root))
        break
"""

#: The probe is a Python start-up plus a few calls; this only bounds a wedge.
PROBE_TIMEOUT = 3.0


def parse_probe(output: str) -> int | None:
    """The window handle the probe printed, or None."""
    for line in (output or "").splitlines():
        line = line.strip()
        if line.isdigit() and int(line) > 0:
            return int(line)
    return None


def console_home(chain: list[int]) -> int | None:
    """The window that owns the nearest ancestor's console, or None."""
    if not _WINDOWS or not chain:
        return None
    try:
        import subprocess
        exe = getattr(sys, "_base_executable", None) or sys.executable
        result = subprocess.run(
            [exe, "-I", "-c", _CONSOLE_PROBE, *map(str, chain)],
            capture_output=True, text=True, timeout=PROBE_TIMEOUT,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
        return parse_probe(result.stdout)
    except Exception:
        return None


def find_home(hint: int | None = None) -> int | None:
    """The window this server's client lives in, or None.

    The console answer comes first because it is exact. Clients that are not
    console programs -- Claude Desktop, or a terminal whose pseudo-console has
    no owner -- fall through to the windows their ancestors own.
    """
    if not _WINDOWS:
        return None
    try:
        procs = snapshot_processes()
        chain = ancestors(os.getpid(), procs, process_birth)
        console = console_home(chain)
        if console and _usable(console):
            return console
        return pick_home(chain, procs, snapshot_windows(), hint)
    except Exception:
        return None


def _thread_of(hwnd) -> int:
    return int(_user32.GetWindowThreadProcessId(hwnd, None))


def bring_to_front(hwnd: int) -> bool:
    """Restore `hwnd` if minimised and make it the foreground window.

    Windows only lets the foreground process hand out focus, and this server is
    never it, so a plain SetForegroundWindow is refused (measured: it was, every
    time). Attaching this thread's input state to the foreground window's thread
    lends it that thread's right to change focus, and that worked in both
    directions on every try. Each attempt is checked rather than assumed.

    There is deliberately no third attempt. The usual one is an Alt tap, but if
    focus then fails to move, both halves land in the app Ghosthand was driving
    and open its menu bar -- input the user never asked for.
    """
    if not _WINDOWS or not hwnd:
        return False
    try:
        if not _user32.IsWindow(hwnd):
            return False
        if _user32.IsIconic(hwnd):
            _user32.ShowWindow(hwnd, SW_RESTORE)
        if _user32.GetForegroundWindow() == hwnd:
            return True

        _user32.SetForegroundWindow(hwnd)
        if _user32.GetForegroundWindow() == hwnd:
            return True

        me = _kernel32.GetCurrentThreadId()
        front = _user32.GetForegroundWindow()
        others = {t for t in (_thread_of(front) if front else 0, _thread_of(hwnd))
                  if t and t != me}
        attached = [t for t in others if _user32.AttachThreadInput(me, t, True)]
        try:
            _user32.BringWindowToTop(hwnd)
            _user32.SetForegroundWindow(hwnd)
        finally:
            for t in attached:
                _user32.AttachThreadInput(me, t, False)
        return _user32.GetForegroundWindow() == hwnd
    except Exception:
        return False


def return_home(hint: int | None = None) -> bool:
    """Find the client's window and bring it to the front. Never raises."""
    hwnd = find_home(hint)
    return bring_to_front(hwnd) if hwnd else False
