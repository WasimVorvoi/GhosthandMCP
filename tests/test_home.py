"""Choosing the window that finish brings back.

The process tables and window lists here are shaped like the real ones that
were measured on Windows 11: Claude Code in a classic console, in Windows
Terminal, and in a console that Windows handed to Terminal.
"""

from ghosthand import home
from ghosthand.home import Proc, Win


def table(*rows):
    return {pid: Proc(pid, ppid, name) for pid, ppid, name in rows}


# Server python <- venv launcher <- ghosthand.exe <- claude.exe <- powershell <- explorer
CLASSIC = table(
    (100, 99, "python.exe"),
    (99, 98, "python.exe"),
    (98, 97, "ghosthand.exe"),
    (97, 96, "claude.exe"),
    (96, 10, "powershell.exe"),
    (95, 96, "conhost.exe"),       # the console window's real owner
    (10, 1, "explorer.exe"),
)

# ... <- claude.exe <- powershell <- WindowsTerminal
TERMINAL = table(
    (100, 97, "python.exe"),
    (97, 96, "claude.exe"),
    (96, 50, "powershell.exe"),
    (50, 4, "windowsterminal.exe"),
    (51, 50, "openconsole.exe"),
    (4, 0, "svchost.exe"),
)


# ---------------------------------------------------------------- ancestors


def test_walks_up_nearest_first_and_stops_before_explorer():
    assert home.ancestors(100, CLASSIC) == [99, 98, 97, 96]


def test_explorer_is_never_a_candidate():
    """Explorer's windows are the taskbar and File Explorer, never the client."""
    assert 10 not in home.ancestors(100, CLASSIC)


def test_a_reused_parent_pid_ends_the_walk():
    """A 'parent' born after its child is an unrelated process that inherited
    a dead parent's PID; following it would bring the wrong window forward."""
    born = {100: 5.0, 99: 4.0, 98: 9.0}.get
    assert home.ancestors(100, CLASSIC, born) == [99]


def test_unknown_birth_times_do_not_stop_the_walk():
    assert home.ancestors(100, CLASSIC, lambda _pid: None) == [99, 98, 97, 96]


def test_a_cycle_terminates():
    looped = table((1, 2, "a.exe"), (2, 1, "b.exe"))
    assert home.ancestors(1, looped) == [2]


def test_a_missing_process_ends_the_walk():
    assert home.ancestors(12345, CLASSIC) == []


# ---------------------------------------------------------------- pick_home


def test_a_classic_console_is_found_through_its_conhost_child():
    chain = home.ancestors(100, CLASSIC)
    windows = [Win(0x111, 95, True)]
    assert home.pick_home(chain, CLASSIC, windows) == 0x111


def test_windows_terminal_is_found_as_an_ancestor():
    chain = home.ancestors(100, TERMINAL)
    windows = [Win(0x51, 51, False), Win(0x222, 50, True)]
    assert home.pick_home(chain, TERMINAL, windows) == 0x222


def test_hidden_pseudo_console_windows_never_qualify():
    chain = home.ancestors(100, TERMINAL)
    assert home.pick_home(chain, TERMINAL, [Win(0x51, 51, False)]) is None


def test_the_window_focused_at_run_start_breaks_a_tie():
    chain = home.ancestors(100, TERMINAL)
    windows = [Win(0x301, 50, True), Win(0x302, 50, True)]
    assert home.pick_home(chain, TERMINAL, windows, hint=0x302) == 0x302


def test_without_a_useful_hint_the_frontmost_wins():
    """EnumWindows reports front to back, so first is most recently active."""
    chain = home.ancestors(100, TERMINAL)
    windows = [Win(0x301, 50, True), Win(0x302, 50, True)]
    assert home.pick_home(chain, TERMINAL, windows, hint=0x999) == 0x301


def test_the_nearest_ancestor_with_a_window_wins():
    procs = table((100, 97, "python.exe"), (97, 96, "claude.exe"),
                  (96, 50, "code.exe"))
    windows = [Win(0x50, 96, True), Win(0x97, 97, True)]
    assert home.pick_home([97, 96], procs, windows) == 0x97


def test_no_window_anywhere_means_none():
    chain = home.ancestors(100, CLASSIC)
    assert home.pick_home(chain, CLASSIC, []) is None


# ---------------------------------------------------------------- the probe


def test_probe_output_is_parsed():
    assert home.parse_probe("198132\n") == 198132


def test_empty_or_odd_probe_output_means_none():
    assert home.parse_probe("") is None
    assert home.parse_probe(None) is None
    assert home.parse_probe("0\n") is None
    assert home.parse_probe("Traceback (most recent call last):\n") is None


def test_the_probe_is_given_the_chain_nearest_first(monkeypatch):
    """Nearest first, so the console found is this client's, not one further
    up the tree that happens to have a console too."""
    seen = {}

    class Done:
        stdout = "4242\n"

    def fake_run(args, **kwargs):
        seen["args"] = args
        seen["flags"] = kwargs.get("creationflags")
        return Done()

    import subprocess
    monkeypatch.setattr(home, "_WINDOWS", True)
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert home.console_home([99, 98, 97]) == 4242
    assert seen["args"][-3:] == ["99", "98", "97"]
    assert seen["flags"] == 0x08000000   # no console window flashes up


def test_a_failing_probe_means_none(monkeypatch):
    import subprocess

    def broken(*_a, **_k):
        raise subprocess.TimeoutExpired("python", 3.0)

    monkeypatch.setattr(home, "_WINDOWS", True)
    monkeypatch.setattr(subprocess, "run", broken)
    assert home.console_home([99]) is None


# ------------------------------------------------------- never raises, anywhere


def test_off_windows_everything_stands_down(monkeypatch):
    monkeypatch.setattr(home, "_WINDOWS", False)
    assert home.snapshot_processes() == {}
    assert home.snapshot_windows() == []
    assert home.foreground() is None
    assert home.find_home() is None
    assert home.bring_to_front(1234) is False
    assert home.return_home() is False
    assert home.console_home([1, 2]) is None
