"""Executes computer-tool actions against the real mouse and keyboard.

Every coordinate arriving here is in the model's coordinate space and is
converted through Screen.to_screen before it touches pyautogui.
"""

from __future__ import annotations

import contextlib
import sys
import time

from ghosthand import clipboard, privilege

MAX_WAIT_SECONDS = 5.0

#: pyautogui sleeps PAUSE seconds after every call it exposes. That is one sleep
#: too many per tool call: the pause after the final click is time nothing is
#: waiting on, because the tool returns immediately afterwards. PAUSE is off and
#: the one delay that earns its place is applied explicitly below.
BACKEND_PAUSE = 0.0

#: Applied after moving the pointer and before pressing it. Controls that appear
#: on hover -- menu items, split buttons, anything with a hot zone -- need the
#: target to process the move before the press arrives, or the click lands on
#: whatever was there beforehand.
MOVE_SETTLE_SECONDS = 0.05

#: Only reached when the clipboard is unavailable. Typing synthesises a key
#: event per character, which races the target's message pump — 0.01s was what
#: turned "Milk" into "milk" and dropped newlines entirely. Slower is not a
#: guarantee, just a much smaller window.
TYPE_FALLBACK_INTERVAL = 0.05

#: Ctrl+V is delivered asynchronously, so the clipboard must stay intact long
#: enough for the target application to actually read it before it is restored.
#:
#: This was 0.15 while pyautogui's own 0.05 PAUSE still ran after the hotkey,
#: making the real window 0.20. Turning PAUSE off would have quietly shortened
#: it by a quarter and reintroduced the truncated-paste failures it was tuned to
#: prevent, so the figure that was always in effect is now stated outright.
PASTE_SETTLE_SECONDS = 0.20

#: pyautogui's failsafe arms **all four** screen corners, not the top-left one
#: alone -- FAILSAFE_POINTS is [(0,0), (0,h-1), (w-1,0), (w-1,h-1)]. The check
#: runs before the pointer moves, so a mouse already parked in a corner aborts
#: every action without anything having travelled anywhere. Bottom-right, next
#: to the clock, is where people actually rest a mouse, which is how this
#: reached a user as an unhandled traceback on a tool that was working fine.
FAILSAFE_EXCEPTION_NAME = "FailSafeException"


def is_failsafe(exc: BaseException) -> bool:
    """True for pyautogui's failsafe abort, identified without importing it.

    The backend is injected so the suite never needs pyautogui or a desktop;
    comparing against the real class here would undo that. The name is the
    stable part of the contract.
    """
    return type(exc).__name__ == FAILSAFE_EXCEPTION_NAME


def explain_failsafe() -> str:
    """What a failsafe abort should say instead of showing a stack trace."""
    return (
        "Aborted before acting: the pointer is resting in a screen corner, "
        "which triggers pyautogui's failsafe. All four corners abort, not just "
        "the top-left. Move the pointer away from the corner and try again."
    )

# The corner watcher in safety.py polls the global cursor and cannot tell the
# user's panic-slam from a click the agent just issued -- and screen.to_screen
# clamps out-of-range model coordinates to exactly (0, 0), which is a corner.
# The executor stamps this clock every time it moves the pointer; the watcher
# reads it and ignores corner presence that follows an agent-driven move.
# A module-level float rather than a back-reference, so safety.py can read it
# without actions.py ever importing safety.py.
_last_agent_move = float("-inf")


def note_agent_move() -> None:
    """Record that the agent just moved the real cursor."""
    global _last_agent_move
    _last_agent_move = time.monotonic()


def seconds_since_agent_move() -> float:
    """Seconds since the executor last moved the cursor; inf if it never has."""
    return time.monotonic() - _last_agent_move


def reset_agent_move() -> None:
    """Forget any recorded move. Called at the start of a run."""
    global _last_agent_move
    _last_agent_move = float("-inf")


KEY_MAP = {
    "return": "enter",
    "enter": "enter",
    "super": "win",
    "cmd": "win",
    "meta": "win",
    "windows": "win",
    "control": "ctrl",
    "ctrl": "ctrl",
    "alt": "alt",
    "option": "alt",
    "shift": "shift",
    "escape": "esc",
    "esc": "esc",
    "page_down": "pagedown",
    "page_up": "pageup",
    "backspace": "backspace",
    "delete": "delete",
    "tab": "tab",
    "space": "space",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "home": "home",
    "end": "end",
}


#: The desktop the keys are pressed on. Read at call time rather than baked
#: into KEY_MAP, so tests can describe any platform from any platform.
PLATFORM = sys.platform

#: macOS names the same physical keys differently. "cmd" there is Command, the
#: key every shortcut uses, not the Windows key; and Alt is Option. Experimental:
#: these are pyautogui's documented macOS key names, not verified on a real Mac.
MAC_KEY_OVERRIDES = {
    "super": "command",
    "cmd": "command",
    "command": "command",
    "meta": "command",
    "windows": "command",
    "win": "command",
    "alt": "option",
    "option": "option",
}


def key_map(platform: str | None = None) -> dict[str, str]:
    platform = PLATFORM if platform is None else platform
    if platform == "darwin":
        return {**KEY_MAP, **MAC_KEY_OVERRIDES}
    return KEY_MAP


def parse_key_combo(combo: str, platform: str | None = None) -> list[str]:
    mapping = key_map(platform)
    parts = [p.strip().lower() for p in (combo or "").split("+") if p.strip()]
    return [mapping.get(p, p) for p in parts]


def paste_keys(platform: str | None = None) -> tuple[str, str]:
    """The paste shortcut: Ctrl+V, or Cmd+V on macOS."""
    platform = PLATFORM if platform is None else platform
    return ("command", "v") if platform == "darwin" else ("ctrl", "v")


def describe(tool_input: dict) -> str:
    action = tool_input.get("action", "?")
    coordinate = tool_input.get("coordinate")
    held = tool_input.get("modifiers", "")
    suffix = f" holding {'+'.join(parse_key_combo(held))}" if held.strip() else ""
    if action == "type":
        text = tool_input.get("text", "")
        if len(text) > 32:
            text = text[:32] + "..."
        return f'type "{text}"'
    if action == "key":
        return f"key {tool_input.get('text', '')}"
    if action == "wait":
        return f"wait {tool_input.get('duration', 1)}s"
    if action == "scroll":
        direction = tool_input.get("scroll_direction", "down")
        amount = tool_input.get("scroll_amount", 1)
        return f"scroll {direction} {amount}{suffix}"
    if coordinate:
        return f"{action} at ({coordinate[0]}, {coordinate[1]}){suffix}"
    return f"{action}{suffix}" if suffix else action


class Executor:
    def __init__(self, screen_obj, backend=None, guard=None) -> None:
        self.screen = screen_obj
        if backend is None:
            import pyautogui

            pyautogui.FAILSAFE = True
            pyautogui.PAUSE = BACKEND_PAUSE
            backend = pyautogui
        self.backend = backend
        #: Answers "would input at this screen point be silently discarded?".
        #: Injected so the suite can exercise both answers without needing a
        #: window at a particular privilege level.
        self.guard = privilege.blocked_reason if guard is None else guard

    def _point(self, tool_input: dict, key: str = "coordinate") -> tuple[int, int]:
        coordinate = tool_input.get(key)
        if not coordinate or len(coordinate) != 2:
            raise ValueError(f"Action {tool_input.get('action')!r} needs a {key}")
        return self.screen.to_screen(int(coordinate[0]), int(coordinate[1]))

    def _move_to(self, x: int, y: int, settle: bool = True) -> None:
        """Every pointer move goes through here so the corner watcher can tell
        an agent-driven move from the user's panic-slam."""
        note_agent_move()
        self.backend.moveTo(x, y)
        if settle:
            time.sleep(MOVE_SETTLE_SECONDS)
        note_agent_move()

    @contextlib.contextmanager
    def _holding(self, keys: list[str]):
        """Hold modifier keys down for the duration of a mouse action.

        Ctrl+click, Shift+click and Alt+drag are mouse actions with a key held
        across them, which `press_key` cannot express -- it presses and releases
        before the click is issued.

        Release runs in a finally and in reverse order. A modifier left stuck
        down does not stay contained: every later keystroke the user types is
        reinterpreted, and nothing on screen shows why.
        """
        for key in keys:
            self.backend.keyDown(key)
        try:
            yield
        finally:
            for key in reversed(keys):
                try:
                    self.backend.keyUp(key)
                except Exception:
                    pass  # keep releasing the rest

    def _guard_point(self, x: int, y: int) -> str | None:
        """Refuse a point whose window would discard the input, with a reason."""
        try:
            return self.guard(x, y)
        except Exception:
            return None  # a diagnostic must never fail the action it describes

    def _type_text(self, text: str, tool_input: dict) -> str:
        """Enter text by pasting it, falling back to typing.

        Pasting is the primary path because it has no per-character key events
        to race, and because it can enter text that synthetic keystrokes cannot
        produce at all — accented characters, emoji, CJK.

        The user's own clipboard is saved and put back. Losing whatever someone
        had copied would be a poor trade for entering a shopping list.
        """
        if not text:
            return describe(tool_input)

        previous = clipboard.get_text()
        if clipboard.set_text(text):
            try:
                self.backend.hotkey(*paste_keys())
                time.sleep(PASTE_SETTLE_SECONDS)
            finally:
                if previous is not None:
                    clipboard.set_text(previous)
            return describe(tool_input)

        self.backend.write(text, interval=TYPE_FALLBACK_INTERVAL)
        return describe(tool_input)

    def run(self, tool_input: dict) -> str:
        """Perform one action, reporting a failsafe abort rather than raising.

        Only the failsafe is translated. Every other failure still propagates:
        a bug that reads as a returned string is a bug the client cannot tell
        from a successful action.
        """
        try:
            return self._run(tool_input)
        except Exception as exc:
            if is_failsafe(exc):
                return explain_failsafe()
            raise

    def _run(self, tool_input: dict) -> str:
        action = tool_input.get("action", "")

        if action == "screenshot":
            # The agent loop captures the screen itself after every action.
            return "screenshot"

        if action == "wait":
            duration = min(float(tool_input.get("duration", 1)), MAX_WAIT_SECONDS)
            time.sleep(duration)
            return f"waited {duration}s"

        if action == "cursor_position":
            x, y = self.backend.position()
            mx, my = self.screen.to_model(int(x), int(y))
            return f"cursor at ({mx}, {my})"

        if action == "mouse_move":
            self._move_to(*self._point(tool_input))
            return describe(tool_input)

        modifiers = parse_key_combo(tool_input.get("modifiers", ""))

        if action in ("left_click", "right_click", "middle_click",
                      "double_click", "triple_click"):
            x, y = self._point(tool_input)
            # Checked before the pointer moves, so a refused action leaves the
            # desktop exactly as it was.
            blocked = self._guard_point(x, y)
            if blocked:
                return blocked
            self._move_to(x, y)
            button = {"right_click": "right", "middle_click": "middle"}.get(
                action, "left"
            )
            clicks = {"double_click": 2, "triple_click": 3}.get(action, 1)
            with self._holding(modifiers):
                self.backend.click(button=button, clicks=clicks)
            note_agent_move()
            return describe(tool_input)

        if action == "left_click_drag":
            end = self._point(tool_input)
            start = tool_input.get("start_coordinate")
            origin = (self.screen.to_screen(int(start[0]), int(start[1]))
                      if start else end)
            # The button goes down at the start, so that is the point whose
            # window decides whether any of this is delivered.
            blocked = self._guard_point(*origin)
            if blocked:
                return blocked
            if start:
                self._move_to(*origin)
            note_agent_move()
            with self._holding(modifiers):
                self.backend.dragTo(*end, duration=0.3, button="left")
            note_agent_move()
            return describe(tool_input)

        if action == "scroll":
            x, y = self._point(tool_input)
            blocked = self._guard_point(x, y)
            if blocked:
                return blocked
            # No settle: a wheel event is delivered to whatever is under the
            # pointer, with no hover state to wait for.
            self._move_to(x, y, settle=False)
            direction = tool_input.get("scroll_direction", "down")
            # One wheel notch is 120; the backend passes the value straight
            # through to mouse_event as the raw delta.
            amount = int(tool_input.get("scroll_amount", 1)) * 120
            with self._holding(modifiers):
                if direction in ("left", "right"):
                    self.backend.hscroll(-amount if direction == "left" else amount)
                else:
                    self.backend.scroll(-amount if direction == "down" else amount)
            note_agent_move()
            return describe(tool_input)

        if action == "type":
            return self._type_text(tool_input.get("text", ""), tool_input)

        if action in ("key", "hold_key"):
            keys = parse_key_combo(tool_input.get("text", ""))
            if not keys:
                raise ValueError("key action needs text")
            if len(keys) == 1:
                self.backend.press(keys[0])
            else:
                self.backend.hotkey(*keys)
            return describe(tool_input)

        raise ValueError(f"Unsupported action: {action!r}")

