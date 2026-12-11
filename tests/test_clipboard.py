"""These touch the real system clipboard, so every test restores whatever was
there first. A test suite that silently ate the user's clipboard would be its
own small bug."""

import subprocess
import sys

import pytest

from ghosthand import clipboard

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Win32 clipboard plumbing")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="clipboard command-line tools")


#: Off Windows the clipboard goes through pbcopy, wl-copy, xclip or xsel. A
#: machine with none of them installed cannot round-trip anything, so the tests
#: that touch the real clipboard skip there; the choice of tool is tested below
#: without one.
needs_clipboard = pytest.mark.skipif(
    not clipboard.available(), reason="no clipboard tool on this machine")


@pytest.fixture(autouse=True)
def preserve_the_users_clipboard():
    if not clipboard.available():
        yield
        return
    saved = clipboard.get_text()
    try:
        yield
    finally:
        if saved is not None:
            clipboard.set_text(saved)


@needs_clipboard
def test_round_trips_exactly():
    assert clipboard.set_text("Milk") is True
    assert clipboard.get_text() == "Milk"


@needs_clipboard
def test_capitals_survive():
    """The failure this replaces: 'Milk' arriving as 'milk' because the shift
    keydown had not been processed when the character arrived."""
    text = "Milk\r\nEggs\r\nChicken breast\r\nOnions"
    clipboard.set_text(text)
    assert clipboard.get_text() == text


@needs_clipboard
def test_newlines_survive():
    """'Eggs\\nBread' arrived as 'eggsBread' when typed — the newline was lost."""
    clipboard.set_text("a\r\nb\r\nc")
    assert clipboard.get_text().count("\n") == 2


@needs_clipboard
def test_characters_that_cannot_be_typed_at_all():
    """Synthetic keystrokes cannot produce these; the clipboard can."""
    text = "café — naïve → 日本語 🙂"
    clipboard.set_text(text)
    assert clipboard.get_text() == text


@needs_clipboard
def test_empty_text_round_trips():
    assert clipboard.set_text("") is True
    assert clipboard.get_text() == ""


@needs_clipboard
def test_long_text_survives():
    text = "\r\n".join(f"line {i}" for i in range(500))
    clipboard.set_text(text)
    assert clipboard.get_text() == text


@windows_only
def test_reading_never_raises(monkeypatch):
    """A clipboard locked by another process must degrade, not explode."""
    monkeypatch.setattr(clipboard._user32, "OpenClipboard", lambda _h: 0)
    assert clipboard.get_text() is None


@windows_only
def test_writing_never_raises(monkeypatch):
    monkeypatch.setattr(clipboard._user32, "OpenClipboard", lambda _h: 0)
    assert clipboard.set_text("anything") is False


@posix_only
def test_a_failing_clipboard_tool_degrades_instead_of_raising(monkeypatch):
    """A missing or wedged pbcopy/xclip must look like a locked clipboard."""
    monkeypatch.setattr(clipboard, "posix_commands",
                        lambda *_a, **_k: (["copy-tool"], ["paste-tool"]))

    def broken(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("paste-tool", 2.0)

    monkeypatch.setattr(clipboard.subprocess, "run", broken)
    assert clipboard.get_text() is None
    assert clipboard.set_text("anything") is False


@posix_only
def test_no_clipboard_tool_reports_failure(monkeypatch):
    monkeypatch.setattr(clipboard, "posix_commands", lambda *_a, **_k: (None, None))
    assert clipboard.available() is False
    assert clipboard.get_text() is None
    assert clipboard.set_text("anything") is False


# ---------------------------------------- choosing a tool (no clipboard needed)


def _which(*present):
    return lambda name: f"/usr/bin/{name}" if name in present else None


def test_macos_uses_pbcopy_and_pbpaste():
    copy, paste = clipboard.posix_commands("darwin", {}, _which())
    assert copy == ["pbcopy"] and paste == ["pbpaste"]


def test_wayland_prefers_wl_clipboard():
    env = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}
    copy, paste = clipboard.posix_commands(
        "linux", env, _which("wl-copy", "wl-paste", "xclip"))
    assert copy == ["wl-copy"] and paste[0] == "wl-paste"


def test_x11_uses_xclip_then_xsel():
    env = {"DISPLAY": ":0"}
    copy, _ = clipboard.posix_commands("linux", env, _which("xclip", "xsel"))
    assert copy[0] == "xclip"
    copy, paste = clipboard.posix_commands("linux", env, _which("xsel"))
    assert copy[0] == "xsel" and paste[0] == "xsel"


def test_wayland_without_wl_clipboard_falls_back_to_xclip():
    env = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}
    copy, _ = clipboard.posix_commands("linux", env, _which("xclip"))
    assert copy[0] == "xclip"


def test_no_tool_means_no_commands():
    assert clipboard.posix_commands("linux", {"DISPLAY": ":0"}, _which()) == (None, None)
