import pytest

from ghosthand import actions
from ghosthand import screen


class FakeBackend:
    """Records calls instead of moving the real mouse."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def recorder(*args, **kwargs):
            self.calls.append((name, args, kwargs))
        return recorder


class FakeScreen(screen.Screen):
    def __init__(self, native_w=3840, native_h=2160):
        self._native_width = native_w
        self._native_height = native_h
        self._model_width, self._model_height, self._scale = screen.compute_scale(
            native_w, native_h
        )


@pytest.fixture(autouse=True)
def windows_key_names(monkeypatch):
    """These tests describe the Windows key names, whatever OS runs them.
    macOS's names are tested below with the platform passed explicitly."""
    monkeypatch.setattr(actions, "PLATFORM", "win32")


@pytest.fixture
def executor():
    return actions.Executor(FakeScreen(), backend=FakeBackend())


def test_parse_key_combo_splits_and_maps():
    assert actions.parse_key_combo("ctrl+shift+s") == ["ctrl", "shift", "s"]
    assert actions.parse_key_combo("Return") == ["enter"]
    assert actions.parse_key_combo("super") == ["win"]
    assert actions.parse_key_combo("cmd+a") == ["win", "a"]


def test_parse_key_combo_tolerates_spacing():
    assert actions.parse_key_combo(" ctrl + c ") == ["ctrl", "c"]


def test_describe_click_includes_coordinates():
    assert actions.describe({"action": "left_click", "coordinate": [842, 410]}) == (
        "left_click at (842, 410)"
    )


def test_describe_type_quotes_and_truncates():
    assert actions.describe({"action": "type", "text": "hello"}) == 'type "hello"'
    long = actions.describe({"action": "type", "text": "x" * 80})
    assert long.endswith('..."')
    assert len(long) < 60


def test_describe_key():
    assert actions.describe({"action": "key", "text": "ctrl+s"}) == "key ctrl+s"


def test_describe_screenshot():
    assert actions.describe({"action": "screenshot"}) == "screenshot"


def test_mouse_move_scales_to_native_pixels(executor):
    executor.run({"action": "mouse_move", "coordinate": [1288, 724]})
    assert ("moveTo", (1920, 1079), {}) in executor.backend.calls


def test_left_click_moves_then_clicks(executor):
    executor.run({"action": "left_click", "coordinate": [100, 100]})
    names = [c[0] for c in executor.backend.calls]
    assert names == ["moveTo", "click"]


def test_right_click_uses_the_right_button(executor):
    executor.run({"action": "right_click", "coordinate": [10, 10]})
    click = [c for c in executor.backend.calls if c[0] == "click"][0]
    assert click[2].get("button") == "right"


def test_double_click_passes_clicks_two(executor):
    executor.run({"action": "double_click", "coordinate": [10, 10]})
    click = [c for c in executor.backend.calls if c[0] == "click"][0]
    assert click[2].get("clicks") == 2


def test_triple_click_passes_clicks_three(executor):
    executor.run({"action": "triple_click", "coordinate": [10, 10]})
    click = [c for c in executor.backend.calls if c[0] == "click"][0]
    assert click[2].get("clicks") == 3


def test_drag_moves_to_start_then_drags_to_end(executor):
    executor.run({
        "action": "left_click_drag",
        "start_coordinate": [0, 0],
        "coordinate": [1288, 724],
    })
    names = [c[0] for c in executor.backend.calls]
    assert names == ["moveTo", "dragTo"]
    assert executor.backend.calls[1][1] == (1920, 1079)


def test_scroll_down_is_negative(executor):
    executor.run({
        "action": "scroll",
        "coordinate": [10, 10],
        "scroll_direction": "down",
        "scroll_amount": 3,
    })
    scroll = [c for c in executor.backend.calls if c[0] == "scroll"][0]
    assert scroll[1][0] < 0


def test_scroll_up_is_positive(executor):
    executor.run({
        "action": "scroll",
        "coordinate": [10, 10],
        "scroll_direction": "up",
        "scroll_amount": 2,
    })
    scroll = [c for c in executor.backend.calls if c[0] == "scroll"][0]
    assert scroll[1][0] > 0


class FakeClipboard:
    """Stands in for the real system clipboard."""

    def __init__(self, existing="the user's own clipboard", writable=True):
        self.content = existing
        self.writable = writable
        self.writes = []

    def get_text(self):
        return self.content

    def set_text(self, text):
        if not self.writable:
            return False
        self.writes.append(text)
        self.content = text
        return True


@pytest.fixture
def clip(monkeypatch):
    fake = FakeClipboard()
    monkeypatch.setattr(actions, "clipboard", fake)
    return fake


def test_typing_pastes_rather_than_synthesising_keystrokes(executor, clip):
    """Per-character events race the target's message pump: a capital needs
    shift held across the keystroke, and 'Milk' arrived as 'milk'. Pasting has
    no per-character events, so the race cannot happen."""
    executor.run({"action": "type", "text": "Milk\nEggs"})
    names = [c[0] for c in executor.backend.calls]
    assert "hotkey" in names
    assert "write" not in names


def test_the_text_reaches_the_clipboard_intact(executor, clip):
    executor.run({"action": "type", "text": "Chicken breast"})
    assert "Chicken breast" in clip.writes


def test_the_users_clipboard_is_restored(executor, clip):
    """Typing must not quietly destroy whatever the user had copied."""
    executor.run({"action": "type", "text": "Onions"})
    assert clip.content == "the user's own clipboard"


def test_paste_uses_ctrl_v(executor, clip):
    executor.run({"action": "type", "text": "x"})
    hotkey = [c for c in executor.backend.calls if c[0] == "hotkey"][0]
    assert list(hotkey[1]) == ["ctrl", "v"]


def test_falls_back_to_typing_when_the_clipboard_is_unavailable(executor, monkeypatch):
    """A clipboard locked by another process must degrade to typing rather
    than silently entering nothing."""
    monkeypatch.setattr(actions, "clipboard", FakeClipboard(writable=False))
    executor.run({"action": "type", "text": "hello"})
    write = [c for c in executor.backend.calls if c[0] == "write"][0]
    assert write[1][0] == "hello"


def test_the_fallback_types_more_slowly_than_before(executor, monkeypatch):
    """0.01s per key is what lost the capitals in the first place."""
    monkeypatch.setattr(actions, "clipboard", FakeClipboard(writable=False))
    executor.run({"action": "type", "text": "hello"})
    write = [c for c in executor.backend.calls if c[0] == "write"][0]
    assert write[2]["interval"] >= 0.03


def test_typing_empty_text_does_nothing(executor, clip):
    executor.run({"action": "type", "text": ""})
    assert executor.backend.calls == []
    assert clip.writes == []


def test_key_presses_a_hotkey_combo(executor):
    executor.run({"action": "key", "text": "ctrl+s"})
    hotkey = [c for c in executor.backend.calls if c[0] == "hotkey"][0]
    assert list(hotkey[1]) == ["ctrl", "s"]


def test_single_key_uses_press(executor):
    executor.run({"action": "key", "text": "Return"})
    names = [c[0] for c in executor.backend.calls]
    assert "press" in names


def test_wait_does_not_touch_the_backend(executor):
    result = executor.run({"action": "wait", "duration": 0.01})
    assert executor.backend.calls == []
    assert "0.01" in result


def test_wait_is_capped(executor):
    result = executor.run({"action": "wait", "duration": 999})
    assert "5" in result


def test_cursor_position_returns_model_coordinates(executor):
    executor.backend.position = lambda: (1920, 1079)
    result = executor.run({"action": "cursor_position"})
    assert "1288" in result


def test_unknown_action_raises(executor):
    with pytest.raises(ValueError):
        executor.run({"action": "teleport"})


def test_screenshot_action_is_handled_by_the_caller(executor):
    assert executor.run({"action": "screenshot"}) == "screenshot"
    assert executor.backend.calls == []




# ------------------------------------------------------------------ modifiers


def _names(executor):
    return [c[0] for c in executor.backend.calls]


def test_ctrl_click_holds_and_releases_around_the_click(executor):
    """Ctrl+click is a mouse action with a key held across it, which press_key
    cannot express -- it would release before the click was issued."""
    executor.run({"action": "left_click", "coordinate": [10, 10],
                  "modifiers": "ctrl"})
    assert _names(executor) == ["moveTo", "keyDown", "click", "keyUp"]
    assert executor.backend.calls[1][1] == ("ctrl",)
    assert executor.backend.calls[3][1] == ("ctrl",)


def test_multiple_modifiers_release_in_reverse_order(executor):
    executor.run({"action": "left_click", "coordinate": [10, 10],
                  "modifiers": "ctrl+shift"})
    downs = [c[1][0] for c in executor.backend.calls if c[0] == "keyDown"]
    ups = [c[1][0] for c in executor.backend.calls if c[0] == "keyUp"]
    assert downs == ["ctrl", "shift"]
    assert ups == ["shift", "ctrl"]


def test_modifiers_are_mapped_like_key_combos(executor):
    """"super" and "control" are spellings the model reaches for; they must
    reach the backend as the names pyautogui knows."""
    executor.run({"action": "left_click", "coordinate": [10, 10],
                  "modifiers": "control+super"})
    downs = [c[1][0] for c in executor.backend.calls if c[0] == "keyDown"]
    assert downs == ["ctrl", "win"]


def test_a_failing_click_still_releases_its_modifiers(executor):
    """A modifier left stuck down silently reinterprets everything the user
    types afterwards, so release has to survive the action failing."""
    def explode(**kwargs):
        raise RuntimeError("failsafe")
    executor.backend.click = explode
    with pytest.raises(RuntimeError):
        executor.run({"action": "left_click", "coordinate": [10, 10],
                      "modifiers": "ctrl"})
    assert [c[0] for c in executor.backend.calls if c[0] == "keyUp"] == ["keyUp"]


def test_no_modifiers_means_no_key_events(executor):
    executor.run({"action": "left_click", "coordinate": [10, 10]})
    assert "keyDown" not in _names(executor)


def test_drag_holds_modifiers_across_the_whole_drag(executor):
    executor.run({"action": "left_click_drag", "start_coordinate": [1, 1],
                  "coordinate": [5, 5], "modifiers": "shift"})
    names = _names(executor)
    assert names.index("keyDown") < names.index("dragTo") < names.index("keyUp")


# --------------------------------------------------------------- scroll axis


def test_horizontal_scroll_uses_hscroll(executor):
    executor.run({"action": "scroll", "coordinate": [10, 10],
                  "scroll_direction": "right", "scroll_amount": 2})
    assert ("hscroll", (240,), {}) in executor.backend.calls


def test_scrolling_left_is_negative(executor):
    executor.run({"action": "scroll", "coordinate": [10, 10],
                  "scroll_direction": "left", "scroll_amount": 1})
    assert ("hscroll", (-120,), {}) in executor.backend.calls


def test_vertical_scroll_still_uses_scroll(executor):
    executor.run({"action": "scroll", "coordinate": [10, 10],
                  "scroll_direction": "down", "scroll_amount": 1})
    assert ("scroll", (-120,), {}) in executor.backend.calls


# ------------------------------------------------------------- privilege guard


def test_a_blocked_point_is_reported_not_clicked():
    """Windows discards input aimed at a higher-integrity window and reports
    success, so the executor has to refuse rather than claim it clicked."""
    backend = FakeBackend()
    ex = actions.Executor(FakeScreen(), backend=backend,
                          guard=lambda x, y: "Blocked by Windows UIPI: nope")
    result = ex.run({"action": "left_click", "coordinate": [10, 10]})
    assert "UIPI" in result
    assert backend.calls == []  # not even a pointer move


def test_an_unblocked_point_clicks_normally():
    backend = FakeBackend()
    ex = actions.Executor(FakeScreen(), backend=backend, guard=lambda x, y: None)
    ex.run({"action": "left_click", "coordinate": [10, 10]})
    assert "click" in [c[0] for c in backend.calls]


def test_a_guard_that_raises_does_not_fail_the_action():
    """A diagnostic must never be able to break the thing it describes."""
    backend = FakeBackend()
    def boom(x, y):
        raise OSError("token unreadable")
    ex = actions.Executor(FakeScreen(), backend=backend, guard=boom)
    ex.run({"action": "left_click", "coordinate": [10, 10]})
    assert "click" in [c[0] for c in backend.calls]


def test_drag_is_guarded_at_the_point_the_button_goes_down():
    seen = []
    def guard(x, y):
        seen.append((x, y))
        return None
    ex = actions.Executor(FakeScreen(), backend=FakeBackend(), guard=guard)
    ex.run({"action": "left_click_drag", "start_coordinate": [100, 100],
            "coordinate": [900, 900]})
    assert seen == [ex.screen.to_screen(100, 100)]


class FailSafeException(Exception):
    """Carries pyautogui's exception name, which is how actions identifies it.

    The real class cannot be used here: the backend is injected precisely so the
    suite never imports pyautogui, and a test that needed it would be a test
    that needed a desktop.
    """


class RaisingBackend(FakeBackend):
    """Fails every call with a chosen exception."""

    def __init__(self, exc):
        super().__init__()
        self._exc = exc

    def __getattr__(self, name):
        def raiser(*args, **kwargs):
            raise self._exc
        return raiser


def test_is_failsafe_identifies_the_abort_by_name():
    assert actions.is_failsafe(FailSafeException("corner"))
    assert not actions.is_failsafe(RuntimeError("boom"))


def test_failsafe_names_all_four_corners_not_just_the_top_left():
    # The README and the server docstring both used to say top-left. Measured,
    # pyautogui arms every corner, and the bottom-right one is where a real
    # user parks the mouse.
    message = actions.explain_failsafe().lower()
    assert "four" in message
    # Naming top-left is right, but only to correct it -- a message that named
    # it alone would repeat the bug the README shipped.
    assert "not just" in message
    assert "move the pointer" in message


def test_failsafe_corner_returns_a_readable_message_not_a_traceback():
    executor = actions.Executor(
        FakeScreen(), backend=RaisingBackend(FailSafeException("corner"))
    )
    result = executor.run({"action": "left_click", "coordinate": [10, 10]})
    assert "corner" in result.lower()


def test_failsafe_is_reported_for_keystrokes_too():
    executor = actions.Executor(
        FakeScreen(), backend=RaisingBackend(FailSafeException("corner"))
    )
    result = executor.run({"action": "key", "text": "ctrl+s"})
    assert "corner" in result.lower()


def test_other_backend_failures_still_propagate():
    executor = actions.Executor(
        FakeScreen(), backend=RaisingBackend(RuntimeError("boom"))
    )
    with pytest.raises(RuntimeError):
        executor.run({"action": "left_click", "coordinate": [10, 10]})


def test_unsupported_action_still_raises():
    executor = actions.Executor(FakeScreen(), backend=FakeBackend())
    with pytest.raises(ValueError):
        executor.run({"action": "teleport"})


# ------------------------------------------------- other platforms (experimental)


def test_macos_cmd_is_command_not_the_windows_key():
    assert actions.parse_key_combo("cmd+a", platform="darwin") == ["command", "a"]
    assert actions.parse_key_combo("super", platform="darwin") == ["command"]
    assert actions.parse_key_combo("win+e", platform="darwin") == ["command", "e"]


def test_macos_alt_is_option():
    assert actions.parse_key_combo("alt+tab", platform="darwin") == ["option", "tab"]


def test_macos_leaves_ctrl_and_plain_keys_alone():
    assert actions.parse_key_combo("ctrl+Return", platform="darwin") == ["ctrl", "enter"]


def test_linux_uses_the_windows_names():
    assert actions.parse_key_combo("cmd+a", platform="linux") == ["win", "a"]
    assert actions.parse_key_combo("option", platform="linux") == ["alt"]


def test_paste_keys_per_platform():
    assert actions.paste_keys("win32") == ("ctrl", "v")
    assert actions.paste_keys("linux") == ("ctrl", "v")
    assert actions.paste_keys("darwin") == ("command", "v")


def test_macos_pastes_with_cmd_v(executor, clip, monkeypatch):
    monkeypatch.setattr(actions, "PLATFORM", "darwin")
    executor.run({"action": "type", "text": "x"})
    hotkey = [c for c in executor.backend.calls if c[0] == "hotkey"][0]
    assert list(hotkey[1]) == ["command", "v"]
