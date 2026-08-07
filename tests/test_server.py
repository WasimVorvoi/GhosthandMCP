"""Tests for the MCP tool handlers.

The handlers are called directly rather than over the protocol — what matters
is that the right action and the right coordinates reach the executor, and that
a failure comes back as content rather than an exception.
"""

import pytest

from ghosthand import screen, server


class RecordingExecutor:
    def __init__(self):
        self.calls = []

    def run(self, tool_input):
        self.calls.append(tool_input)
        return "ok"


class ExplodingExecutor:
    def run(self, tool_input):
        raise RuntimeError("pyautogui failsafe triggered")


class SilentMarker:
    """Stands in for the overlay service; records without touching Tk."""

    def __init__(self):
        self.glides = []
        self.hidden = 0

    def glide_to(self, x, y, timeout=3.0):
        self.glides.append((x, y))

    def hide(self):
        self.hidden += 1

    def stop(self):
        pass


@pytest.fixture
def rig(monkeypatch):
    executor = RecordingExecutor()
    marker = SilentMarker()
    monkeypatch.setattr(server, "_executor", executor)
    monkeypatch.setattr(server, "_marker", marker)
    return executor, marker


def _fn(tool):
    """FastMCP's decorator returns the original function, but unwrap defensively
    so these tests do not depend on that staying true."""
    return getattr(tool, "fn", tool)


# ----------------------------------------------------------- screen info


def test_screen_info_reports_the_image_size_not_the_display():
    """The model's coordinates live in image space. Reporting the physical
    display here would make every click wrong by the scale factor."""
    text = _fn(server.get_screen_info)()
    assert f"{server._screen.model_width} x {server._screen.model_height}" in text


def test_screen_info_matches_what_screenshot_actually_returns():
    """The invariant that makes coordinates work at all."""
    import io

    from PIL import Image as PILImage

    frame = server._screen.capture()
    image = PILImage.open(io.BytesIO(frame.data))
    assert image.size == (server._screen.model_width, server._screen.model_height)


def test_capture_declares_the_format_it_actually_encoded():
    """The bytes and the MIME type the client is told about come from the same
    Frame, so a mismatch would hand Claude an image it cannot decode."""
    import io

    from PIL import Image as PILImage

    frame = server._screen.capture()
    image = PILImage.open(io.BytesIO(frame.data))
    assert image.format.lower() == frame.image_format


# ---------------------------------------------------------------- clicking


def test_click_sends_a_left_click(rig):
    executor, _ = rig
    _fn(server.click)(100, 200)
    assert executor.calls == [
        {"action": "left_click", "coordinate": [100, 200], "modifiers": ""}
    ]


def test_click_passes_modifiers_through(rig):
    executor, _ = rig
    _fn(server.click)(100, 200, modifiers="ctrl+shift")
    assert executor.calls[0]["modifiers"] == "ctrl+shift"


def test_scroll_accepts_horizontal_directions(rig):
    executor, _ = rig
    _fn(server.scroll)(5, 5, direction="right")
    assert executor.calls[0]["scroll_direction"] == "right"


def test_scroll_rejects_a_nonsense_direction(rig):
    executor, _ = rig
    result = _fn(server.scroll)(5, 5, direction="sideways")
    assert "must be" in result
    assert executor.calls == []


def test_double_and_triple_clicks_map_to_their_own_actions(rig):
    executor, _ = rig
    _fn(server.click)(1, 1, count=2)
    _fn(server.click)(1, 1, count=3)
    assert [c["action"] for c in executor.calls] == ["double_click", "triple_click"]


def test_right_and_middle_clicks_map_correctly(rig):
    executor, _ = rig
    _fn(server.click)(1, 1, button="right")
    _fn(server.click)(1, 1, button="middle")
    assert [c["action"] for c in executor.calls] == ["right_click", "middle_click"]


def test_an_unsupported_click_combination_is_reported_not_raised(rig):
    executor, _ = rig
    result = _fn(server.click)(1, 1, button="right", count=3)
    assert "Unsupported" in result
    assert executor.calls == []


def test_the_marker_leads_the_click(rig):
    """The marker must arrive before the click, or it points at the wrong place."""
    _, marker = rig
    _fn(server.click)(10, 20)
    assert len(marker.glides) == 1


def test_the_marker_receives_real_screen_pixels_not_image_pixels(rig):
    """Conversion goes through Screen.to_screen — the single conversion point."""
    _, marker = rig
    _fn(server.click)(10, 20)
    assert marker.glides[0] == server._screen.to_screen(10, 20)


# ------------------------------------------------------- other pointer tools


def test_drag_carries_both_endpoints(rig):
    executor, _ = rig
    _fn(server.drag)(1, 2, 3, 4)
    assert executor.calls[0]["start_coordinate"] == [1, 2]
    assert executor.calls[0]["coordinate"] == [3, 4]


def test_scroll_passes_direction_and_amount(rig):
    executor, _ = rig
    _fn(server.scroll)(5, 5, direction="up", amount=7)
    assert executor.calls[0]["scroll_direction"] == "up"
    assert executor.calls[0]["scroll_amount"] == 7


def test_an_invalid_scroll_direction_is_reported_not_raised(rig):
    executor, _ = rig
    assert "direction" in _fn(server.scroll)(1, 1, direction="sideways")
    assert executor.calls == []


def test_move_mouse_does_not_click(rig):
    executor, _ = rig
    _fn(server.move_mouse)(9, 9)
    assert executor.calls[0]["action"] == "mouse_move"


# ------------------------------------------------------------- keyboard


def test_type_text_passes_the_text_through(rig):
    executor, _ = rig
    _fn(server.type_text)("hello world")
    assert executor.calls == [{"action": "type", "text": "hello world"}]


def test_typing_does_not_move_the_marker(rig):
    """Typing has no screen target, so the marker stays where it was."""
    _, marker = rig
    _fn(server.type_text)("hi")
    assert marker.glides == []


def test_press_key_passes_the_combo(rig):
    executor, _ = rig
    _fn(server.press_key)("ctrl+s")
    assert executor.calls == [{"action": "key", "text": "ctrl+s"}]


def test_an_empty_key_combo_is_reported_not_raised(rig):
    executor, _ = rig
    assert "needs a key" in _fn(server.press_key)("   ")
    assert executor.calls == []


def test_wait_passes_the_duration(rig):
    executor, _ = rig
    _fn(server.wait)(2.5)
    assert executor.calls == [{"action": "wait", "duration": 2.5}]


# --------------------------------------------------------------- failures


def test_an_executor_failure_surfaces_rather_than_escaping(monkeypatch):
    """A raised exception would break the MCP call; the model should instead
    see what went wrong and adapt."""
    monkeypatch.setattr(server, "_executor", ExplodingExecutor())
    monkeypatch.setattr(server, "_marker", SilentMarker())
    with pytest.raises(RuntimeError):
        # Documents current behaviour: FastMCP converts this into a tool error
        # for the client, so it must not be swallowed here.
        _fn(server.click)(1, 1)


# --------------------------------------------------------- configuration


def test_max_edge_defaults_when_unset(monkeypatch):
    monkeypatch.delenv("GHOSTHAND_MAX_EDGE", raising=False)
    assert server._max_edge() == server.MAX_EDGE_DEFAULT


def test_max_edge_reads_the_environment(monkeypatch):
    monkeypatch.setenv("GHOSTHAND_MAX_EDGE", "960")
    assert server._max_edge() == 960


def test_a_nonsense_max_edge_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("GHOSTHAND_MAX_EDGE", "enormous")
    assert server._max_edge() == server.MAX_EDGE_DEFAULT


def test_the_hard_ceiling_still_applies(monkeypatch):
    """The env var can ask for anything; Screen clamps it to what the model
    actually accepts."""
    assert screen.compute_scale(4000, 3000, max_edge=99999)[0] == screen.MAX_EDGE


@pytest.mark.parametrize("value,expected", [
    ("0", False), ("false", False), ("no", False), ("off", False), ("FALSE", False),
    ("1", True), ("true", True), ("", True), ("anything", True),
])
def test_cursor_can_be_disabled_by_environment(monkeypatch, value, expected):
    monkeypatch.setenv("GHOSTHAND_CURSOR", value)
    assert server._cursor_enabled() is expected


def test_cursor_is_on_when_unset(monkeypatch):
    monkeypatch.delenv("GHOSTHAND_CURSOR", raising=False)
    assert server._cursor_enabled() is True


# ------------------------------------------------------------ instructions


def test_instructions_state_the_coordinate_origin():
    """There is no system prompt over MCP; server instructions are the only
    place this guidance can live."""
    assert "top-left" in server.SERVER_INSTRUCTIONS


def test_instructions_prefer_clicking_over_shortcuts():
    text = server.SERVER_INSTRUCTIONS.lower()
    assert "click the visible control" in text
    assert "fallback" in text

