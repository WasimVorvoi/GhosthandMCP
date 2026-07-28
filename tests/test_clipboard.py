"""These touch the real system clipboard, so every test restores whatever was
there first. A test suite that silently ate the user's clipboard would be its
own small bug."""

import pytest

from ghosthand import clipboard


@pytest.fixture(autouse=True)
def preserve_the_users_clipboard():
    saved = clipboard.get_text()
    try:
        yield
    finally:
        if saved is not None:
            clipboard.set_text(saved)


def test_round_trips_exactly():
    assert clipboard.set_text("Milk") is True
    assert clipboard.get_text() == "Milk"


def test_capitals_survive():
    """The failure this replaces: 'Milk' arriving as 'milk' because the shift
    keydown had not been processed when the character arrived."""
    text = "Milk\r\nEggs\r\nChicken breast\r\nOnions"
    clipboard.set_text(text)
    assert clipboard.get_text() == text


def test_newlines_survive():
    """'Eggs\\nBread' arrived as 'eggsBread' when typed — the newline was lost."""
    clipboard.set_text("a\r\nb\r\nc")
    assert clipboard.get_text().count("\n") == 2


def test_characters_that_cannot_be_typed_at_all():
    """Synthetic keystrokes cannot produce these; the clipboard can."""
    text = "café — naïve → 日本語 🙂"
    clipboard.set_text(text)
    assert clipboard.get_text() == text


def test_empty_text_round_trips():
    assert clipboard.set_text("") is True
    assert clipboard.get_text() == ""


def test_long_text_survives():
    text = "\r\n".join(f"line {i}" for i in range(500))
    clipboard.set_text(text)
    assert clipboard.get_text() == text


def test_reading_never_raises(monkeypatch):
    """A clipboard locked by another process must degrade, not explode."""
    monkeypatch.setattr(clipboard._user32, "OpenClipboard", lambda _h: 0)
    assert clipboard.get_text() is None


def test_writing_never_raises(monkeypatch):
    monkeypatch.setattr(clipboard._user32, "OpenClipboard", lambda _h: 0)
    assert clipboard.set_text("anything") is False

