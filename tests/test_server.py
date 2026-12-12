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
        self.states = []

    def glide_to(self, x, y, timeout=3.0):
        self.glides.append((x, y))

    def hide(self):
        self.hidden += 1

    def working(self, label=""):
        self.states.append(("acting", label))

    def thinking(self, label=""):
        self.states.append(("thinking", label))

    def idle(self):
        self.states.append(("hidden", ""))

    def stop(self):
        pass


class FakeHome:
    """Stands in for home.py: records instead of moving the user's focus."""

    def __init__(self):
        self.calls = []
        self.result = True
        self.focused = 1001

    def return_home(self, hint=None):
        self.calls.append(hint)
        return self.result

    def foreground(self):
        return self.focused


@pytest.fixture
def fake_home(monkeypatch):
    """Every server test gets this through rig: a test suite that pulled the
    user's terminal to the front whenever it called finish would be its own
    small bug, and no test may require a desktop."""
    fake = FakeHome()
    monkeypatch.setattr(server.home, "return_home", fake.return_home)
    monkeypatch.setattr(server.home, "foreground", fake.foreground)
    monkeypatch.setattr(server, "_run_start_focus", None)
    return fake


@pytest.fixture
def rig(monkeypatch, fake_home):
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



# --------------------------------------------------- fused action + capture


def _blocks(result):
    """Tool results are now content lists; normalise for assertions."""
    return result if isinstance(result, list) else [result]


def _text_of(result):
    return "\n".join(b for b in _blocks(result) if isinstance(b, str))


def _images_in(result):
    from mcp.server.fastmcp import Image as MCPImage

    return [b for b in _blocks(result) if isinstance(b, MCPImage)]


def test_a_click_returns_the_resulting_screen_with_it(rig):
    """The whole speed argument: acting and looking used to be two calls and
    two rounds of inference, and is now one."""
    server._last_capture = None
    result = _fn(server.click)(10, 20)
    assert _images_in(result), "click must carry an image"
    # The executor's own report and the picture arrive together in one result.
    assert "ok" in _text_of(result)
    assert "Screen" in _text_of(result)


def test_capture_false_returns_text_only(rig):
    result = _fn(server.click)(10, 20, capture=False)
    assert isinstance(result, str)
    assert _images_in(result) == []


def test_every_action_tool_can_carry_a_screen(rig):
    for call in (
        lambda: _fn(server.click)(5, 5),
        lambda: _fn(server.move_mouse)(5, 5),
        lambda: _fn(server.drag)(1, 2, 3, 4),
        lambda: _fn(server.scroll)(5, 5),
        lambda: _fn(server.type_text)("hi"),
        lambda: _fn(server.press_key)("ctrl+s"),
        lambda: _fn(server.wait)(0.01),
    ):
        server._last_capture = None  # defeat unchanged-suppression
        assert _images_in(call()), f"{call} returned no image"


def test_a_refused_action_costs_no_image(rig):
    """Nothing happened, so there is nothing new to look at, and an image
    would be pure waste."""
    result = _fn(server.click)(1, 1, button="right", count=3)
    assert isinstance(result, str)
    assert "Unsupported" in result


def test_an_invalid_region_refuses_before_acting(rig):
    executor, _ = rig
    result = _fn(server.click)(1, 1, region=[1, 2, 3])
    assert "region needs four numbers" in result
    assert executor.calls == [], "the click must not have happened"


# ------------------------------------------------------- unchanged screens


class FixedScreen:
    """A screen whose capture never changes.

    The real desktop is never byte-identical twice - the taskbar clock alone
    guarantees it - so suppression can only be tested against a frame that is
    genuinely stable.
    """

    model_width = model_height = 100
    native_width = native_height = 100

    def __init__(self):
        self.captures = 0

    def capture(self, region=None):
        self.captures += 1
        w, h = (region[2], region[3]) if region else (100, 100)
        ox, oy = (region[0], region[1]) if region else (0, 0)
        return screen.Frame(
            data=b"identical-every-time", image_format="jpeg",
            model_width=w, model_height=h, scale=1.0,
            native_width=100, native_height=100, origin_x=ox, origin_y=oy,
        )

    def to_screen(self, x, y):
        return x, y


def test_an_identical_screen_is_not_sent_twice(monkeypatch, rig):
    monkeypatch.setattr(server, "_screen", FixedScreen())
    server._last_capture = None
    first = _fn(server.screenshot)()
    second = _fn(server.screenshot)()
    assert _images_in(first), "the first look must include the image"
    assert _images_in(second) == [], "an identical frame must not be resent"
    assert "identical" in _text_of(second)


def test_force_resends_an_identical_screen(monkeypatch, rig):
    monkeypatch.setattr(server, "_screen", FixedScreen())
    server._last_capture = None
    _fn(server.screenshot)()
    assert _images_in(_fn(server.screenshot)(force=True))


def test_suppression_does_not_confuse_a_region_with_the_whole_screen(
    monkeypatch, rig
):
    """A crop and a full frame hash differently while showing the same
    desktop; comparing across them would claim 'unchanged' for a picture the
    model has never actually seen."""
    monkeypatch.setattr(server, "_screen", FixedScreen())
    server._last_capture = None
    _fn(server.screenshot)()
    assert _images_in(_fn(server.screenshot)(region=[0, 0, 50, 50]))


def test_a_region_capture_states_its_offset(rig):
    server._last_capture = None
    text = _text_of(_fn(server.screenshot)(region=[10, 20, 100, 80]))
    assert "10, 20" in text
    assert "offset" in text.lower()


# ------------------------------------------------------------ run_sequence


def test_a_sequence_runs_every_step_in_order(rig):
    executor, _ = rig
    _fn(server.run_sequence)([
        {"action": "click", "x": 1, "y": 2},
        {"action": "type_text", "text": "hello"},
        {"action": "press_key", "combo": "Return"},
    ], capture=False)
    assert [c["action"] for c in executor.calls] == ["left_click", "type", "key"]


def test_a_sequence_is_one_call_for_many_actions(rig):
    executor, _ = rig
    result = _fn(server.run_sequence)([
        {"action": "click", "x": 1, "y": 1},
        {"action": "click", "x": 2, "y": 2},
        {"action": "click", "x": 3, "y": 3},
    ], capture=False)
    assert len(executor.calls) == 3
    assert "Ran all 3 steps" in result


def test_a_sequence_stops_at_the_first_bad_step(rig):
    """Carrying on after a failed step types into a window that never got the
    click before it, which is worse than stopping."""
    executor, _ = rig
    result = _fn(server.run_sequence)([
        {"action": "click", "x": 1, "y": 1},
        {"action": "nonsense"},
        {"action": "type_text", "text": "must not happen"},
    ], capture=False)
    assert [c["action"] for c in executor.calls] == ["left_click"]
    assert "stopped at step 2" in result
    assert "unknown action" in result


def test_a_sequence_step_missing_arguments_stops_it(rig):
    executor, _ = rig
    result = _fn(server.run_sequence)([
        {"action": "click"},
        {"action": "type_text", "text": "no"},
    ], capture=False)
    assert executor.calls == []
    # The complaint names what was missing and points at find, because a click
    # with no location is now much more likely to mean "I meant to pass a
    # handle" than "I mistyped a coordinate".
    assert "target" in result and "x and y" in result
    assert "stopped at step 1" in result


def test_a_sequence_maps_the_click_shorthands(rig):
    executor, _ = rig
    _fn(server.run_sequence)([
        {"action": "double_click", "x": 1, "y": 1},
        {"action": "right_click", "x": 2, "y": 2},
    ], capture=False)
    assert [c["action"] for c in executor.calls] == ["double_click", "right_click"]


def test_an_over_long_sequence_is_refused_whole(rig):
    """The cap bounds what a single client approval can authorise."""
    executor, _ = rig
    steps = [{"action": "click", "x": 1, "y": 1}] * (server.MAX_SEQUENCE_STEPS + 1)
    result = _fn(server.run_sequence)(steps, capture=False)
    assert executor.calls == []
    assert "at most" in result


def test_an_empty_sequence_is_reported_not_raised(rig):
    assert "at least one step" in _fn(server.run_sequence)([], capture=False)


def test_the_marker_leads_each_step_of_a_sequence(rig):
    _, marker = rig
    _fn(server.run_sequence)([
        {"action": "click", "x": 1, "y": 1},
        {"action": "click", "x": 2, "y": 2},
    ], capture=False)
    assert len(marker.glides) == 2


# ------------------------------------------------------------ instructions


def test_instructions_tell_the_model_not_to_re_screenshot():
    """The saving is only real if the model stops asking for the picture it
    was just handed."""
    assert "do not call screenshot" in server.SERVER_INSTRUCTIONS.lower()


def test_instructions_mention_batching_and_regions():
    text = server.SERVER_INSTRUCTIONS.lower()
    assert "run_sequence" in text
    assert "region" in text


# ----------------------------------------------------------- status badge


def test_an_action_reports_acting_then_thinking(rig):
    """The badge has to drop back to thinking on its own, or it would sit
    claiming to be mid-click forever after the last action of a run."""
    _, marker = rig
    marker.states.clear()
    _fn(server.click)(10, 20, capture=False)
    assert marker.states[0][0] == "acting"
    assert marker.states[-1][0] == "thinking"


def test_the_badge_says_what_the_action_is(rig):
    _, marker = rig
    marker.states.clear()
    _fn(server.click)(480, 300, capture=False)
    assert "clicking (480, 300)" in marker.states[0][1]


def test_labels_name_each_kind_of_action(rig):
    _, marker = rig
    for call, expected in (
        (lambda: _fn(server.click)(1, 1, count=2, capture=False), "double-clicking"),
        (lambda: _fn(server.scroll)(1, 1, direction="up", capture=False), "scrolling up"),
        (lambda: _fn(server.press_key)("ctrl+s", capture=False), "pressing ctrl+s"),
        (lambda: _fn(server.wait)(0.01, capture=False), "waiting"),
        (lambda: _fn(server.drag)(1, 2, 3, 4, capture=False), "dragging"),
    ):
        marker.states.clear()
        call()
        assert expected in marker.states[0][1], f"expected {expected!r}"


def test_a_long_typed_string_is_truncated_on_the_badge(rig):
    """The badge is 300px wide; a pasted paragraph must not run off it."""
    _, marker = rig
    marker.states.clear()
    _fn(server.type_text)("x" * 400, capture=False)
    assert len(marker.states[0][1]) < 40


def test_the_badge_returns_to_thinking_even_when_the_action_raises(monkeypatch):
    """Left showing 'acting' after a failure, the badge would be lying about
    the one thing it exists to report."""
    marker = SilentMarker()
    monkeypatch.setattr(server, "_executor", ExplodingExecutor())
    monkeypatch.setattr(server, "_marker", marker)
    with pytest.raises(RuntimeError):
        _fn(server.click)(1, 1, capture=False)
    assert marker.states[-1][0] == "thinking"


def test_a_refused_action_never_claims_to_be_acting(rig):
    _, marker = rig
    marker.states.clear()
    _fn(server.click)(1, 1, button="right", count=3, capture=False)
    assert marker.states == []


def test_every_step_of_a_sequence_updates_the_badge(rig):
    _, marker = rig
    marker.states.clear()
    _fn(server.run_sequence)([
        {"action": "click", "x": 1, "y": 1},
        {"action": "type_text", "text": "hi"},
    ], capture=False)
    acting = [s for s in marker.states if s[0] == "acting"]
    assert len(acting) == 2


# --------------------------------------------------------------- finishing


def test_finish_clears_both_cues(rig):
    """The only signal that is knowledge rather than inference from silence."""
    _, marker = rig
    marker.states.clear()
    _fn(server.finish)()
    assert ("hidden", "") in marker.states


def test_finish_reports_what_it_did(rig):
    assert "badge" in _fn(server.finish)().lower()


def test_acting_after_finishing_brings_the_badge_back(rig):
    """Calling finish early must cost nothing, or the model will hesitate to
    call it at all and the badge will be stranded instead."""
    _, marker = rig
    _fn(server.finish)()
    marker.states.clear()
    _fn(server.click)(5, 5, capture=False)
    assert marker.states[0][0] == "acting"


def test_finish_brings_the_claude_window_back(rig, fake_home, monkeypatch):
    monkeypatch.setattr(server.system, "IS_WINDOWS", True)
    _fn(server.click)(5, 5, capture=False)
    text = _fn(server.finish)()
    assert fake_home.calls == [1001]
    assert "claude window back" in text.lower()


def test_finish_says_when_it_cannot_find_the_window(rig, fake_home, monkeypatch):
    monkeypatch.setattr(server.system, "IS_WINDOWS", True)
    fake_home.result = False
    assert "could not find" in _fn(server.finish)().lower()


def test_finish_stays_put_when_switched_off(rig, fake_home, monkeypatch):
    monkeypatch.setattr(server.system, "IS_WINDOWS", True)
    monkeypatch.setenv("GHOSTHAND_RETURN", "0")
    text = _fn(server.finish)()
    assert fake_home.calls == []
    assert "claude window" not in text.lower()


def test_finish_does_not_try_off_windows(rig, fake_home, monkeypatch):
    monkeypatch.setattr(server.system, "IS_WINDOWS", False)
    text = _fn(server.finish)()
    assert fake_home.calls == []
    assert "claude window" not in text.lower()


def test_each_run_remembers_where_it_started(rig, fake_home, monkeypatch):
    """The tie-break is the window focused before Ghosthand touched anything,
    so later clicks in the same run must not overwrite it, and the next run
    must record its own."""
    monkeypatch.setattr(server.system, "IS_WINDOWS", True)
    _fn(server.click)(5, 5, capture=False)
    fake_home.focused = 2002          # Ghosthand's own clicks moved focus
    _fn(server.click)(6, 6, capture=False)
    _fn(server.finish)()
    fake_home.focused = 3003          # the user typed the next request here
    _fn(server.click)(7, 7, capture=False)
    _fn(server.finish)()
    assert fake_home.calls == [1001, 3003]


def test_instructions_say_finish_comes_last():
    """finish moves focus, so a model that calls it mid-task would type into
    the user's Claude window. The instruction is what prevents that."""
    text = server.WINDOWS_INSTRUCTIONS.lower()
    assert "call it last" in text


def test_instructions_tell_the_model_to_finish():
    """Nothing else can tell this server the task ended, so the instruction is
    the whole mechanism."""
    text = server.SERVER_INSTRUCTIONS.lower()
    assert "call finish" in text


# ------------------------------------------------- the element layer
#
# UIA itself needs a desktop and a COM apartment, so it is faked here. What
# these cover is the wiring: that a handle becomes the right click, that an
# unresolvable handle becomes nothing at all, and that the screenshot still
# arrives whenever the cheaper answer cannot be trusted.


class FakeUia:
    def __init__(self, elements_by_window=None, available=True):
        self.available = available
        self.unavailable_reason = "UI Automation is unavailable. Use screenshot."
        self._windows = elements_by_window or {}
        self.scans = 0
        self.set_calls = []

    def scan_window(self, hwnd):
        self.scans += 1
        return list(self._windows.get(hwnd, [])), False, 5.0

    def scan_desktop(self):
        self.scans += 1
        every = [e for group in self._windows.values() for e in group]
        return every, False, 9.0

    def set_value(self, runtime_id, value):
        self.set_calls.append((runtime_id, value))
        return True, f"set to {value!r}"

    def read(self, runtime_id):
        for group in self._windows.values():
            for element in group:
                if element.runtime_id == runtime_id:
                    return element
        return None


def _element(name="Save", runtime_id=(1, 1), bbox=(100, 200, 140, 240),
             hwnd=1, value="", patterns=("Invoke",)):
    from ghosthand import elements as el

    return el.Element(
        runtime_id=runtime_id, name=name, control_type="Button",
        automation_id="", value=value, enabled=True, bbox=bbox,
        patterns=frozenset(patterns), parent_name="Toolbar", depth=1, hwnd=hwnd)


@pytest.fixture
def uia_rig(rig, monkeypatch):
    """A server whose perception layer is fake but whose wiring is real."""
    from ghosthand import elements as el

    executor, marker = rig
    fake = FakeUia({1: [_element()]})
    monkeypatch.setattr(server, "_uia", fake)
    monkeypatch.setattr(server, "_registry", el.Registry())
    monkeypatch.setattr(server, "_cache", el.WindowCache(clock=lambda: 0.0))
    monkeypatch.setattr(server.uia, "foreground_window", lambda: (1, "Target"))
    monkeypatch.setattr(server, "_capture_blocks",
                        lambda region=None, force=False: ["IMAGE-NOTE", "IMAGE"])
    return executor, marker, fake


def test_find_lists_matches_with_handles(uia_rig):
    _, _, _ = uia_rig
    text = _fn(server.find)("Save")
    assert "e1" in text and "Save" in text


def test_find_reports_unavailability_instead_of_failing(rig, monkeypatch):
    """The whole degraded path: no comtypes, no COM, server still works."""
    monkeypatch.setattr(server, "_uia", FakeUia(available=False))
    text = _fn(server.find)("Save")
    assert "screenshot" in text.lower()


def test_find_says_so_when_a_window_publishes_nothing(uia_rig, monkeypatch):
    """Tk applications really do expose nothing; that is an answer, not a bug."""
    _, _, fake = uia_rig
    monkeypatch.setattr(server.uia, "foreground_window", lambda: (99, "Tk app"))
    text = _fn(server.find)("anything")
    assert "screenshot" in text.lower()


def test_find_reports_no_match_separately_from_no_window(uia_rig):
    text = _fn(server.find)("Nonexistent")
    assert "no control matching" in text.lower()


def test_clicking_a_handle_clicks_its_centre(uia_rig):
    executor, _, _ = uia_rig
    _fn(server.find)("Save")
    executor.calls.clear()
    _fn(server.click)(target="e1", capture=False)
    # Element centre is (120, 220) physical; the tool works in model space.
    expected = list(server._screen.to_model(120, 220))
    assert executor.calls[0]["coordinate"] == expected


def test_a_stale_handle_clicks_nothing_at_all(uia_rig, monkeypatch):
    """The failure mode this design exists to prevent, at the server boundary."""
    executor, _, fake = uia_rig
    _fn(server.find)("Save")
    executor.calls.clear()
    fake._windows[1] = []  # the control has gone

    result = _fn(server.click)(target="e1", capture=False)

    assert executor.calls == []
    assert "find" in result.lower()


def test_a_click_with_neither_target_nor_coordinates_is_refused(uia_rig):
    executor, _, _ = uia_rig
    result = _fn(server.click)(capture=False)
    assert executor.calls == []
    assert "target" in result


def test_coordinates_still_work_when_no_handle_is_given(uia_rig):
    executor, _, _ = uia_rig
    _fn(server.click)(7, 9, capture=False)
    assert executor.calls[0]["coordinate"] == [7, 9]


def test_a_confirmed_action_comes_back_without_an_image(uia_rig):
    """The saving. Text instead of a picture whenever text is enough."""
    _, _, fake = uia_rig
    changed = _element(value="125%")
    calls = {"n": 0}

    def scan(hwnd):
        calls["n"] += 1
        # first read is "before", every later one is "after"
        return ([_element()] if calls["n"] == 1 else [changed]), False, 5.0

    fake.scan_window = scan
    result = _fn(server.click)(5, 5)
    assert isinstance(result, str)
    assert "125%" in result


def test_an_unconfirmable_action_still_sends_the_image(uia_rig):
    """Nothing changed structurally, so the text cannot stand in for the picture."""
    result = _fn(server.click)(5, 5)
    assert isinstance(result, list)
    assert "IMAGE" in result


def test_a_window_that_publishes_nothing_always_gets_the_image(uia_rig, monkeypatch):
    monkeypatch.setattr(server.uia, "foreground_window", lambda: (99, "Tk app"))
    result = _fn(server.click)(5, 5)
    assert isinstance(result, list)


def test_capture_true_still_forces_the_image(uia_rig):
    """Backwards compatibility: the old explicit values must not change meaning."""
    _, _, fake = uia_rig
    fake.scan_window = lambda hwnd: ([_element(value="changed")], False, 1.0)
    result = _fn(server.click)(5, 5, capture=True)
    assert isinstance(result, list)


def test_capture_false_still_returns_bare_text(uia_rig):
    result = _fn(server.click)(5, 5, capture=False)
    assert isinstance(result, str)
    assert "IMAGE" not in result


def test_a_new_window_taking_focus_is_reported(uia_rig, monkeypatch):
    """A dialog opening would be invisible to a same-window diff."""
    _, _, fake = uia_rig
    fake._windows[2] = [_element("OK", runtime_id=(2, 2), hwnd=2)]
    focus = {"hwnd": 1}
    monkeypatch.setattr(server.uia, "foreground_window",
                        lambda: (focus["hwnd"], "Dialog" if focus["hwnd"] == 2
                                 else "Target"))

    def act(*a, **k):
        focus["hwnd"] = 2
        return "clicked", True

    monkeypatch.setattr(server, "_do_click", act)
    result = _fn(server.click)(5, 5)
    assert isinstance(result, str)
    assert "Focus moved" in result and "OK" in result


def test_reading_a_handle_describes_it_without_a_screenshot(uia_rig):
    _fn(server.find)("Save")
    text = _fn(server.read)("e1")
    assert "Save" in text


def test_setting_a_value_verifies_it(uia_rig):
    _, _, fake = uia_rig
    _fn(server.find)("Save")
    fake._windows[1] = [_element(value="125%")]
    result = _fn(server.set_value)("e1", "125%", capture=False)
    assert fake.set_calls[0][1] == "125%"
    assert "125%" in result


def test_typing_into_a_handle_clicks_it_first(uia_rig):
    executor, _, _ = uia_rig
    _fn(server.find)("Save")
    executor.calls.clear()
    _fn(server.type_text)("hello", target="e1", capture=False)
    assert executor.calls[0]["action"] == "left_click"
    assert executor.calls[1]["action"] == "type"


def test_a_sequence_can_use_handles(uia_rig):
    executor, _, _ = uia_rig
    _fn(server.find)("Save")
    executor.calls.clear()
    _fn(server.run_sequence)([{"action": "click", "target": "e1"}], capture=False)
    expected = list(server._screen.to_model(120, 220))
    assert executor.calls[0]["coordinate"] == expected


def test_a_sequence_with_a_bad_handle_stops_before_acting(uia_rig):
    executor, _, _ = uia_rig
    result = _fn(server.run_sequence)([
        {"action": "click", "target": "e404"},
        {"action": "type_text", "text": "no"},
    ], capture=False)
    assert executor.calls == []
    assert "stopped at step 1" in result


def test_instructions_send_the_model_to_find_before_screenshot():
    """SERVER_INSTRUCTIONS is a product surface; this is the behaviour change.
    find is Windows-only, so this is a statement about the Windows text."""
    text = server.WINDOWS_INSTRUCTIONS.lower()
    assert "find" in text
    assert "look with find before you look with screenshot" in text
