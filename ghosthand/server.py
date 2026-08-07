"""Ghosthand: an MCP server for controlling a Windows desktop.

This process never calls a model. Claude Desktop or Claude Code runs the
inference under the user's own subscription and calls these tools locally, so
there is no API spend at all.

There is also no agent loop here. Each tool call is a discrete action that the
client has already approved. The client is the safety gate; this server ships
no confirmation layer of its own. `pyautogui`'s failsafe remains enabled, so
slamming the pointer into the top-left corner still raises mid-action.
"""

from __future__ import annotations

import ctypes
import gc
import os

from mcp.server.fastmcp import FastMCP, Image

from ghosthand import actions, overlay, privilege, screen

MAX_EDGE_DEFAULT = 1280
SERVER_INSTRUCTIONS = """\
These tools drive a real Windows desktop: a real mouse, a real keyboard, and \
real screenshots of whatever the user currently has open. Everything you do \
happens on their machine while they are watching.

Call get_screen_info once before your first click so you know the coordinate \
space, then screenshot to see the current state. Coordinates are in the pixels \
of the images you receive, origin top-left.

Work the interface the way a person would: click the visible control rather \
than pressing its keyboard shortcut. Open a menu and click the item instead of \
using the accelerator; click the Start button instead of pressing the Windows \
key; click into a field before typing. A marker follows your clicks on the \
user's screen, so a run driven by shortcuts shows them nothing.

Typing text is not a shortcut - once the right field has focus, use type_text \
freely. Keyboard shortcuts are a fallback for when there is genuinely no \
clickable path, or when two attempts at a target have already failed.

After launching an application call wait before the next screenshot, rather \
than capturing a loading spinner. If an action does not do what you expected, \
take a fresh screenshot and reassess instead of repeating it.
"""

mcp = FastMCP("ghosthand", instructions=SERVER_INSTRUCTIONS)


def _max_edge() -> int:
    try:
        return max(int(os.environ.get("GHOSTHAND_MAX_EDGE", MAX_EDGE_DEFAULT)), 1)
    except ValueError:
        return MAX_EDGE_DEFAULT


def _cursor_enabled() -> bool:
    return os.environ.get("GHOSTHAND_CURSOR", "1").strip().lower() not in (
        "0", "false", "no", "off"
    )


_screen = screen.Screen(max_edge=_max_edge())
_executor = actions.Executor(_screen)
_marker = overlay.CursorOverlayService(_screen.native_width, _screen.native_height)


def _start_marker() -> None:
    """Bring the on-screen marker up, proving it is invisible to capture first.

    A marker the model can see would put a cursor in every screenshot that is
    not part of the user's desktop, so failing to prove exclusion disables it.
    """
    if _cursor_enabled():
        _marker.start(verify_with=_screen)


def _act(tool_input: dict, point: tuple[int, int] | None = None) -> str:
    """Run one action, moving the marker there first when there is a target."""
    if point is not None:
        _marker.glide_to(*_screen.to_screen(point[0], point[1]))
    return _executor.run(tool_input)


#: release_memory() costs about 4.6 ms -- 3.9 of it gc.collect() -- and over a
#: 40-capture run changed resident size by nothing at all, because the large
#: transient buffers are already returned to the OS directly and the capture
#: path builds no reference cycles for the collector to find. The reasoning in
#: its docstring still holds over a long session, so it runs periodically rather
#: than on every screenshot, which keeps the intent and drops 7/8 of the cost.
RELEASE_MEMORY_EVERY = 8
_captures_since_release = 0


def release_memory() -> None:
    """Hand freed pages back to Windows after a heavy tool call.

    A capture allocates roughly 20 MB transiently: a full-resolution BGRA grab,
    an RGB conversion, and a downscaled copy. Python frees all of it, but frees
    it into its own allocator rather than back to the operating system, so the
    process keeps looking large between calls.

    This process is long-lived by design - an MCP server over stdio is spawned
    once and kept for the whole session, because exiting after each task would
    mean re-paying Python, Tk and PIL startup on every tool call. Since it
    stays resident, it should at least not sit on memory it is no longer using.

    Trimming is safe here because it happens after the work is finished, not
    during it: the pages being released are ones nothing is about to touch.
    """
    gc.collect()
    try:
        # -1 for min and max asks Windows to trim the working set.
        ctypes.windll.kernel32.SetProcessWorkingSetSize(
            ctypes.windll.kernel32.GetCurrentProcess(),
            ctypes.c_size_t(-1),
            ctypes.c_size_t(-1),
        )
    except Exception:
        pass  # a memory optimisation must never fail a tool call


@mcp.tool()
def get_screen_info() -> str:
    """Report the coordinate space for every other tool in this server.

    Call this once before your first click. Screenshots are downscaled, so the
    numbers here are the dimensions of the images you will receive - not the
    physical display. Every coordinate you pass to any tool must be in this
    space, with the origin at the top-left.
    """
    note = (
        "" if privilege.is_elevated() else
        " This server is NOT running elevated, so Windows will silently discard "
        "clicks and keystrokes aimed at any window owned by an elevated program "
        "- Task Manager, regedit, Device Manager and most installers. Those "
        "tools will tell you when a specific window is out of reach. To fix it, "
        "the user restarts Claude Desktop or Claude Code as Administrator; this "
        "server cannot elevate itself."
    )
    return (
        f"Screenshots are {_screen.model_width} x {_screen.model_height} pixels. "
        f"Use coordinates in that range, origin top-left. "
        f"(The physical display is {_screen.native_width} x "
        f"{_screen.native_height}; this server converts for you.)"
        f"{note}"
    )


@mcp.tool()
def screenshot() -> Image:
    """Capture the screen right now.

    Take one before acting when you are unsure of the current state, and after
    any action that changes what is on screen. Coordinates in the returned
    image are what every other tool expects.
    """
    global _captures_since_release
    _marker.hide()
    frame = _screen.capture()
    payload, image_format = frame.data, frame.image_format
    del frame
    _captures_since_release += 1
    if _captures_since_release >= RELEASE_MEMORY_EVERY:
        _captures_since_release = 0
        release_memory()
    return Image(data=payload, format=image_format)


@mcp.tool()
def click(x: int, y: int, button: str = "left", count: int = 1,
          modifiers: str = "") -> str:
    """Click at a point, in screenshot coordinates.

    Prefer this over keyboard shortcuts: click the visible control, open menus
    and click their items. button is "left", "right" or "middle"; count is 1
    for a single click, 2 to double-click, 3 to triple-click.

    modifiers holds keys down across the click, as "ctrl", "shift" or
    "ctrl+shift". Use it to add to a selection, extend a range, or open an item
    in a new tab - things a click alone cannot express.
    """
    action = {
        ("left", 1): "left_click", ("left", 2): "double_click",
        ("left", 3): "triple_click", ("right", 1): "right_click",
        ("middle", 1): "middle_click",
    }.get((button, count))
    if action is None:
        return (f"Unsupported combination: button={button!r} count={count}. "
                "Use left with 1-3, or right/middle with 1.")
    return _act({"action": action, "coordinate": [x, y], "modifiers": modifiers},
                point=(x, y))


@mcp.tool()
def move_mouse(x: int, y: int) -> str:
    """Move the pointer without clicking, in screenshot coordinates.

    Useful for revealing hover states before deciding where to click.
    """
    return _act({"action": "mouse_move", "coordinate": [x, y]}, point=(x, y))


@mcp.tool()
def drag(from_x: int, from_y: int, to_x: int, to_y: int,
         modifiers: str = "") -> str:
    """Press at one point, drag to another, and release.

    For selecting text, moving windows, and dragging sliders. modifiers holds
    keys down for the whole drag, as "ctrl" or "shift".
    """
    return _act(
        {"action": "left_click_drag", "modifiers": modifiers,
         "start_coordinate": [from_x, from_y], "coordinate": [to_x, to_y]},
        point=(to_x, to_y),
    )


@mcp.tool()
def scroll(x: int, y: int, direction: str = "down", amount: int = 3,
           modifiers: str = "") -> str:
    """Scroll the surface under a point.

    direction is "up", "down", "left" or "right". modifiers holds keys down
    across the scroll - "ctrl" zooms in most applications.
    """
    if direction not in ("up", "down", "left", "right"):
        return (f"direction must be 'up', 'down', 'left' or 'right', "
                f"got {direction!r}")
    return _act(
        {"action": "scroll", "coordinate": [x, y], "modifiers": modifiers,
         "scroll_direction": direction, "scroll_amount": amount},
        point=(x, y),
    )


@mcp.tool()
def type_text(text: str) -> str:
    """Type text into whatever currently has focus.

    Click into the field first. This types literal characters; use press_key
    for Enter, Tab and shortcuts.
    """
    return _executor.run({"action": "type", "text": text})


@mcp.tool()
def press_key(combo: str) -> str:
    """Press a key or a combination, such as "Return", "ctrl+s", "alt+F4".

    A fallback for when there is no clickable path to what you need, or when
    two attempts at a target have already failed.
    """
    if not combo.strip():
        return "press_key needs a key name, for example 'Return' or 'ctrl+s'."
    return _executor.run({"action": "key", "text": combo})


@mcp.tool()
def wait(seconds: float = 1.0) -> str:
    """Pause, capped at 5 seconds.

    Use after launching an application so the next screenshot shows the app
    rather than a loading spinner.
    """
    return _executor.run({"action": "wait", "duration": seconds})


def main() -> None:
    screen.enable_dpi_awareness()
    _start_marker()
    try:
        mcp.run(transport="stdio")
    finally:
        _marker.stop()

