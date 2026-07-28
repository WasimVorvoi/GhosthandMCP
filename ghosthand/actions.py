"""Executes computer-tool actions against the real mouse and keyboard.

Every coordinate arriving here is in the model's coordinate space and is
converted through Screen.to_screen before it touches pyautogui.
"""

from __future__ import annotations

import time

from ghosthand import clipboard

MAX_WAIT_SECONDS = 5.0

#: Only reached when the clipboard is unavailable. Typing synthesises a key
#: event per character, which races the target's message pump — 0.01s was what
#: turned "Milk" into "milk" and dropped newlines entirely. Slower is not a
#: guarantee, just a much smaller window.
TYPE_FALLBACK_INTERVAL = 0.05

#: Ctrl+V is delivered asynchronously, so the clipboard must stay intact long
#: enough for the target application to actually read it before it is restored.
PASTE_SETTLE_SECONDS = 0.15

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


def parse_key_combo(combo: str) -> list[str]:
    parts = [p.strip().lower() for p in (combo or "").split("+") if p.strip()]
    return [KEY_MAP.get(p, p) for p in parts]


def describe(tool_input: dict) -> str:
    action = tool_input.get("action", "?")
    coordinate = tool_input.get("coordinate")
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
        return f"scroll {direction} {amount}"
    if coordinate:
        return f"{action} at ({coordinate[0]}, {coordinate[1]})"
    return action


class Executor:
    def __init__(self, screen_obj, backend=None) -> None:
        self.screen = screen_obj
        if backend is None:
            import pyautogui

            pyautogui.FAILSAFE = True
            pyautogui.PAUSE = 0.05
            backend = pyautogui
        self.backend = backend

    def _point(self, tool_input: dict, key: str = "coordinate") -> tuple[int, int]:
        coordinate = tool_input.get(key)
        if not coordinate or len(coordinate) != 2:
            raise ValueError(f"Action {tool_input.get('action')!r} needs a {key}")
        return self.screen.to_screen(int(coordinate[0]), int(coordinate[1]))

    def _move_to(self, x: int, y: int) -> None:
        """Every pointer move goes through here so the corner watcher can tell
        an agent-driven move from the user's panic-slam."""
        note_agent_move()
        self.backend.moveTo(x, y)
        note_agent_move()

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
                self.backend.hotkey("ctrl", "v")
                time.sleep(PASTE_SETTLE_SECONDS)
            finally:
                if previous is not None:
                    clipboard.set_text(previous)
            return describe(tool_input)

        self.backend.write(text, interval=TYPE_FALLBACK_INTERVAL)
        return describe(tool_input)

    def run(self, tool_input: dict) -> str:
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

        if action in ("left_click", "right_click", "middle_click",
                      "double_click", "triple_click"):
            self._move_to(*self._point(tool_input))
            button = {"right_click": "right", "middle_click": "middle"}.get(
                action, "left"
            )
            clicks = {"double_click": 2, "triple_click": 3}.get(action, 1)
            self.backend.click(button=button, clicks=clicks)
            note_agent_move()
            return describe(tool_input)

        if action == "left_click_drag":
            start = tool_input.get("start_coordinate")
            if start:
                self._move_to(*self.screen.to_screen(int(start[0]), int(start[1])))
            note_agent_move()
            self.backend.dragTo(*self._point(tool_input), duration=0.3, button="left")
            note_agent_move()
            return describe(tool_input)

        if action == "scroll":
            self._move_to(*self._point(tool_input))
            amount = int(tool_input.get("scroll_amount", 1)) * 120
            if tool_input.get("scroll_direction", "down") == "down":
                amount = -amount
            self.backend.scroll(amount)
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

