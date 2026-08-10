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

import contextlib
import ctypes
import gc
import hashlib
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

Every action returns the resulting screen with it. Do NOT call screenshot \
after an action - you already have the picture, and asking again doubles how \
long the user waits for every single step. Call screenshot only to look before \
your first action, or to re-examine something without touching anything.

When you already know the next few steps - opening a menu and picking a known \
item, filling a form you can see - send them together with run_sequence \
instead of one call per click. It stops the moment a step is refused, so a \
wrong guess costs you the rest of the batch and nothing more.

If only one part of the screen matters, pass a region to screenshot or to an \
action's capture. A quarter of the screen is roughly a quarter of the reading. \
Region images report their own offset; add it before reusing a coordinate.

Work the interface the way a person would: click the visible control rather \
than pressing its keyboard shortcut. Open a menu and click the item instead of \
using the accelerator; click the Start button instead of pressing the Windows \
key; click into a field before typing. A marker follows your clicks on the \
user's screen, so a run driven by shortcuts shows them nothing.

Typing text is not a shortcut - once the right field has focus, use type_text \
freely. Keyboard shortcuts are a fallback for when there is genuinely no \
clickable path, or when two attempts at a target have already failed.

After launching an application call wait before looking again, rather than \
reading a loading spinner. If an action does not do what you expected, look \
again and reassess instead of repeating it.

Call finish when the user's task is done. A badge stays on their screen for \
the whole run so they can see Ghosthand is still working, and you are the only \
one who knows when that stops being true - this server cannot tell your \
thinking apart from your having stopped. Leaving it uncalled strands a badge \
on their desktop long after the work ended.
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


#: Upper bound on one run_sequence call. A batch trades the client's per-action
#: approval for speed, so the number of actions a single approval can authorise
#: has to be bounded by something. Twelve is about as far as anyone can predict
#: an interface before needing to look at it again, which makes it the point
#: past which batching stops being confidence and starts being guesswork.
MAX_SEQUENCE_STEPS = 12

#: (region, digest) of the last frame handed out, so an identical screen can be
#: reported rather than re-sent. Keyed by region because a crop and a full frame
#: hash differently while showing the same desktop, and comparing across the two
#: would report "unchanged" for a picture the model has never actually seen.
_last_capture: tuple[tuple | None, str] | None = None


def _parse_region(region) -> tuple[tuple | None, str | None]:
    """Validate a region, returning (box, error).

    Returns the complaint instead of raising, and every caller checks it before
    doing anything, so a malformed region is refused while the desktop is still
    untouched. Raising here would have let the click land and then failed the
    call that reported it, which is the worst of both.
    """
    if not region:
        return None, None
    if len(region) != 4:
        return None, (f"region needs four numbers [x, y, width, height], got "
                      f"{len(region)}. Nothing was done.")
    try:
        box = tuple(int(v) for v in region)
    except (TypeError, ValueError):
        return None, f"region values must be numbers, got {region!r}. Nothing was done."
    return box, None


def _frame_note(frame: screen.Frame) -> str:
    if frame.origin_x or frame.origin_y:
        return (
            f"Region {frame.model_width}x{frame.model_height}, top-left at "
            f"({frame.origin_x}, {frame.origin_y}) in full-screen coordinates. "
            f"Add that offset to any coordinate you read off this image before "
            f"passing it to a tool."
        )
    return f"Screen {frame.model_width} x {frame.model_height}."


def _capture_blocks(region=None, force: bool = False) -> list:
    """The picture half of a tool result: a note, and an image when useful."""
    global _last_capture, _captures_since_release

    _marker.working("looking at the screen")
    _marker.hide()
    frame = _screen.capture(region)
    digest = hashlib.sha256(frame.data).hexdigest()
    key = (region, digest)
    unchanged = not force and _last_capture == key
    _last_capture = key

    _captures_since_release += 1
    if _captures_since_release >= RELEASE_MEMORY_EVERY:
        _captures_since_release = 0
        release_memory()

    _marker.thinking()
    if unchanged:
        return ["Screen is byte-for-byte identical to the last image you were "
                "sent, so it is not repeated here. If you need to see it again "
                "anyway, ask with force set."]
    return [_frame_note(frame), Image(data=frame.data,
                                      format=frame.image_format)]


def _respond(text: str, capture: bool, region=None, force: bool = False):
    """Fuse an action's outcome with the screen it produced.

    Returning the resulting frame from the action itself is the single change
    that most reduces how long a task takes, and none of it is the server going
    faster: it removes an entire model round trip per step. Acting and then
    looking used to be two calls and two rounds of inference; it is now one.
    """
    if not capture:
        return text
    blocks = _capture_blocks(region=region, force=force)
    merged = f"{text}\n{blocks[0]}"
    return [merged, *blocks[1:]]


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
def screenshot(region: list[int] | None = None, force: bool = False):
    """Look at the screen without touching anything.

    You do not need this after an action - actions return the resulting screen
    themselves. Use it to look before your first action, or to re-examine
    something you have not changed.

    region is [x, y, width, height] and captures only that rectangle, which
    costs proportionally less to send and to read. The reply states the
    region's offset; add it before reusing any coordinate from the image.

    An unchanged screen is reported rather than sent again. Pass force to get
    the image regardless.
    """
    box, error = _parse_region(region)
    if error:
        return error
    return _capture_blocks(region=box, force=force)


# --------------------------------------------------------------------------
# One implementation per action, shared by the single-action tool and by
# run_sequence. Each returns (message, ok); ok is False when the action did not
# happen, which is what stops a batch rather than letting it carry on pressing
# keys into a window that never received the click before them.
# --------------------------------------------------------------------------

_CLICK_ACTIONS = {
    ("left", 1): "left_click", ("left", 2): "double_click",
    ("left", 3): "triple_click", ("right", 1): "right_click",
    ("middle", 1): "middle_click",
}


def _ran(text: str) -> tuple[str, bool]:
    return text, not privilege.is_block_message(text)


@contextlib.contextmanager
def _status(label: str):
    """Show what is happening on the badge for the duration of an action.

    The user cannot otherwise tell a run that is mid-step from one that has
    finished, because the pause between two tool calls is the model thinking
    and looks exactly like the pause after the last one. Dropping back to
    "thinking" in a finally is what makes the badge fall silent on its own when
    a run really does end, including the paths where an action raises.
    """
    _marker.working(label)
    try:
        yield
    finally:
        _marker.thinking()


def _do_click(x: int, y: int, button: str = "left", count: int = 1,
              modifiers: str = "") -> tuple[str, bool]:
    action = _CLICK_ACTIONS.get((button, count))
    if action is None:
        return (f"Unsupported combination: button={button!r} count={count}. "
                "Use left with 1-3, or right/middle with 1."), False
    verb = {2: "double-clicking", 3: "triple-clicking"}.get(count, "clicking")
    with _status(f"{verb} ({x}, {y})"):
        return _ran(_act(
            {"action": action, "coordinate": [x, y], "modifiers": modifiers},
            point=(x, y),
        ))


def _do_move(x: int, y: int) -> tuple[str, bool]:
    with _status(f"moving to ({x}, {y})"):
        return _ran(_act({"action": "mouse_move", "coordinate": [x, y]},
                         point=(x, y)))


def _do_drag(from_x: int, from_y: int, to_x: int, to_y: int,
             modifiers: str = "") -> tuple[str, bool]:
    with _status(f"dragging to ({to_x}, {to_y})"):
        return _ran(_act(
            {"action": "left_click_drag", "modifiers": modifiers,
             "start_coordinate": [from_x, from_y], "coordinate": [to_x, to_y]},
            point=(to_x, to_y),
        ))


def _do_scroll(x: int, y: int, direction: str = "down", amount: int = 3,
               modifiers: str = "") -> tuple[str, bool]:
    if direction not in ("up", "down", "left", "right"):
        return (f"direction must be 'up', 'down', 'left' or 'right', "
                f"got {direction!r}"), False
    with _status(f"scrolling {direction}"):
        return _ran(_act(
            {"action": "scroll", "coordinate": [x, y], "modifiers": modifiers,
             "scroll_direction": direction, "scroll_amount": amount},
            point=(x, y),
        ))


def _do_type(text: str) -> tuple[str, bool]:
    preview = text if len(text) <= 18 else text[:18] + "..."
    with _status(f'typing "{preview}"'):
        return _ran(_executor.run({"action": "type", "text": text}))


def _do_key(combo: str) -> tuple[str, bool]:
    if not combo.strip():
        return "press_key needs a key name, for example 'Return' or 'ctrl+s'.", False
    with _status(f"pressing {combo}"):
        return _ran(_executor.run({"action": "key", "text": combo}))


def _do_wait(seconds: float = 1.0) -> tuple[str, bool]:
    with _status(f"waiting {seconds:g}s"):
        return _ran(_executor.run({"action": "wait", "duration": seconds}))


@mcp.tool()
def click(x: int, y: int, button: str = "left", count: int = 1,
          modifiers: str = "", capture: bool = True,
          region: list[int] | None = None):
    """Click at a point, in screenshot coordinates, and see the result.

    Prefer this over keyboard shortcuts: click the visible control, open menus
    and click their items. button is "left", "right" or "middle"; count is 1
    for a single click, 2 to double-click, 3 to triple-click.

    modifiers holds keys down across the click, as "ctrl", "shift" or
    "ctrl+shift". Use it to add to a selection, extend a range, or open an item
    in a new tab - things a click alone cannot express.

    The resulting screen comes back with the click, so do not follow this with
    screenshot. Pass region to receive only part of it, or capture=false when
    you genuinely do not need to look.
    """
    box, error = _parse_region(region)
    if error:
        return error
    text, ok = _do_click(x, y, button, count, modifiers)
    if not ok:
        return text  # nothing happened, so there is nothing new to look at
    return _respond(text, capture, region=box)


@mcp.tool()
def move_mouse(x: int, y: int, capture: bool = True,
               region: list[int] | None = None):
    """Move the pointer without clicking, in screenshot coordinates.

    Useful for revealing hover states before deciding where to click; the
    returned screen shows the hover.
    """
    box, error = _parse_region(region)
    if error:
        return error
    text, ok = _do_move(x, y)
    if not ok:
        return text
    return _respond(text, capture, region=box)


@mcp.tool()
def drag(from_x: int, from_y: int, to_x: int, to_y: int, modifiers: str = "",
         capture: bool = True, region: list[int] | None = None):
    """Press at one point, drag to another, release, and see the result.

    For selecting text, moving windows, and dragging sliders. modifiers holds
    keys down for the whole drag, as "ctrl" or "shift".
    """
    box, error = _parse_region(region)
    if error:
        return error
    text, ok = _do_drag(from_x, from_y, to_x, to_y, modifiers)
    if not ok:
        return text
    return _respond(text, capture, region=box)


@mcp.tool()
def scroll(x: int, y: int, direction: str = "down", amount: int = 3,
           modifiers: str = "", capture: bool = True,
           region: list[int] | None = None):
    """Scroll the surface under a point and see the result.

    direction is "up", "down", "left" or "right". modifiers holds keys down
    across the scroll - "ctrl" zooms in most applications.
    """
    box, error = _parse_region(region)
    if error:
        return error
    text, ok = _do_scroll(x, y, direction, amount, modifiers)
    if not ok:
        return text
    return _respond(text, capture, region=box)


@mcp.tool()
def type_text(text: str, capture: bool = True,
              region: list[int] | None = None):
    """Type text into whatever currently has focus, and see the result.

    Click into the field first. This types literal characters; use press_key
    for Enter, Tab and shortcuts.
    """
    box, error = _parse_region(region)
    if error:
        return error
    message, ok = _do_type(text)
    if not ok:
        return message
    return _respond(message, capture, region=box)


@mcp.tool()
def press_key(combo: str, capture: bool = True,
              region: list[int] | None = None):
    """Press a key or a combination, such as "Return", "ctrl+s", "alt+F4".

    A fallback for when there is no clickable path to what you need, or when
    two attempts at a target have already failed.
    """
    box, error = _parse_region(region)
    if error:
        return error
    message, ok = _do_key(combo)
    if not ok:
        return message
    return _respond(message, capture, region=box)


@mcp.tool()
def wait(seconds: float = 1.0, capture: bool = True,
         region: list[int] | None = None):
    """Pause, capped at 5 seconds, then show what is on screen.

    Use after launching an application, so what comes back is the app rather
    than a loading spinner.
    """
    box, error = _parse_region(region)
    if error:
        return error
    message, ok = _do_wait(seconds)
    if not ok:
        return message
    return _respond(message, capture, region=box)


@mcp.tool()
def finish() -> str:
    """Call this when you have finished what the user asked for.

    A badge sits on the user's screen for as long as Ghosthand is working, so
    they can tell a run that is still going from one that is over. This server
    is never told a task has ended - the pause where you decide the next click
    looks exactly like the pause after your last one - so you are the only
    thing that knows. Calling this clears the badge and the marker at once.

    Call it once, at the end. If you act again afterwards the badge simply
    comes back, so calling it early costs nothing and forgetting it leaves the
    user watching a badge for a task that finished minutes ago.
    """
    _marker.idle()
    return "Cleared the on-screen badge and marker."


@mcp.tool()
def run_sequence(steps: list[dict], capture: bool = True,
                 region: list[int] | None = None):
    """Run several actions in order, and see the screen once at the end.

    For steps you can already predict: opening a menu and picking a known
    item, filling a form that is fully visible, working a dropdown. One call,
    one round of thinking, instead of one of each per click.

    Each step is an object with "action" and that action's arguments:

        {"action": "click", "x": 480, "y": 300}
        {"action": "click", "x": 12, "y": 40, "button": "right"}
        {"action": "double_click", "x": 90, "y": 120}
        {"action": "move_mouse", "x": 200, "y": 200}
        {"action": "drag", "from_x": 10, "from_y": 10, "to_x": 90, "to_y": 90}
        {"action": "scroll", "x": 640, "y": 400, "direction": "down"}
        {"action": "type_text", "text": "hello"}
        {"action": "press_key", "combo": "Return"}
        {"action": "wait", "seconds": 1.5}

    Execution stops at the first step that does not happen - a refused click,
    an unknown action, a bad argument - and the reply tells you which step and
    why, so you can look and recover from there. Steps after it do not run.

    Only batch what you are confident about. If you need to see the screen to
    decide the next click, that is a separate call.
    """
    box, error = _parse_region(region)
    if error:
        return error
    if not steps:
        return "run_sequence needs at least one step."
    if len(steps) > MAX_SEQUENCE_STEPS:
        return (f"run_sequence takes at most {MAX_SEQUENCE_STEPS} steps, got "
                f"{len(steps)}. Send the part you are sure of, look, then "
                f"continue.")

    log: list[str] = []
    failed = False
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            log.append(f"{index}. not an object: {step!r}")
            failed = True
            break
        name = str(step.get("action", "")).strip()
        try:
            if name in ("click", "double_click", "triple_click",
                        "right_click", "middle_click"):
                button = step.get("button", "left")
                count = int(step.get("count", 1))
                if name == "double_click":
                    count = 2
                elif name == "triple_click":
                    count = 3
                elif name == "right_click":
                    button = "right"
                elif name == "middle_click":
                    button = "middle"
                text, ok = _do_click(int(step["x"]), int(step["y"]), button,
                                     count, step.get("modifiers", ""))
            elif name == "move_mouse":
                text, ok = _do_move(int(step["x"]), int(step["y"]))
            elif name == "drag":
                text, ok = _do_drag(int(step["from_x"]), int(step["from_y"]),
                                    int(step["to_x"]), int(step["to_y"]),
                                    step.get("modifiers", ""))
            elif name == "scroll":
                text, ok = _do_scroll(int(step["x"]), int(step["y"]),
                                      step.get("direction", "down"),
                                      int(step.get("amount", 3)),
                                      step.get("modifiers", ""))
            elif name == "type_text":
                text, ok = _do_type(str(step.get("text", "")))
            elif name == "press_key":
                text, ok = _do_key(str(step.get("combo", "")))
            elif name == "wait":
                text, ok = _do_wait(float(step.get("seconds", 1.0)))
            else:
                text, ok = f"unknown action {name!r}", False
        except (KeyError, TypeError, ValueError) as exc:
            text, ok = f"bad arguments for {name!r}: {exc}", False

        log.append(f"{index}. {text}")
        if not ok:
            failed = True
            break

    done = len(log) - (1 if failed else 0)
    header = (f"Ran {done} of {len(steps)} steps; stopped at step {len(log)}."
              if failed else f"Ran all {len(steps)} steps.")
    return _respond(header + "\n" + "\n".join(log), capture, region=box)


def main() -> None:
    screen.enable_dpi_awareness()
    _start_marker()
    try:
        mcp.run(transport="stdio")
    finally:
        _marker.stop()

