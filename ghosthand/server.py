"""Ghosthand: an MCP server for controlling a desktop (Windows; macOS and Linux experimental).

This process never calls a model. Claude Desktop or Claude Code runs the
inference under the user's own subscription and calls these tools locally, so
there is no API spend at all.

There is also no agent loop here. Each tool call is a discrete action that the
client has already approved. The client is the safety gate; this server ships
no confirmation layer of its own. `pyautogui`'s failsafe remains enabled, so
slamming the pointer into any screen corner still aborts mid-action -- all four
are armed, and a pointer already resting in one aborts before anything moves.
"""

from __future__ import annotations

import contextlib
import ctypes
import gc
import hashlib
import os

from mcp.server.fastmcp import FastMCP, Image

import sys

from ghosthand import actions, elements, home, overlay, privilege, screen, system, uia

MAX_EDGE_DEFAULT = 1280
WINDOWS_INSTRUCTIONS = """\
These tools drive a real Windows desktop: a real mouse, a real keyboard, and \
real screenshots of whatever the user currently has open. Everything you do \
happens on their machine while they are watching.

Call get_screen_info once before your first action so you know the coordinate \
space. Coordinates are in the pixels of the images you receive, origin \
top-left.

Look with find before you look with screenshot. find("Save") searches what is \
actually on screen - the names applications publish for accessibility - and \
hands back the controls that match, each with a handle. It costs a small \
fraction of a screenshot, it is far quicker, and it removes the guessing: you \
click the handle, not a coordinate you estimated off an image. Prefer \
click(target="e3") over click(x=..., y=...) whenever a handle is available.

Not every window can be read this way. Games, drawing canvases and some older \
toolkits paint their own controls and publish nothing at all, so find comes \
back empty - that is a real answer, not a failure, and screenshot is the right \
tool there. Use screenshot when find finds nothing, when you need to judge \
something visual like layout or colour, or when a result looks wrong and you \
want to see it for yourself.

Actions check their own work. When the outcome can be confirmed from what the \
application published, you get a short note of what changed instead of an \
image. When it cannot be confirmed you are sent the picture automatically, so \
you are never reasoning about a step you could not see. Do NOT call screenshot \
after an action - whichever you needed, you already have it. Pass capture=true \
to insist on the image, or capture=false when you genuinely do not need to \
look.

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
on their desktop long after the work ended. finish also brings the user's \
Claude window back to the front, so call it last: anything typed after it \
would land in their Claude window.
"""



def build_instructions(platform: str) -> str:
    """SERVER_INSTRUCTIONS for one platform.

    Windows gets WINDOWS_INSTRUCTIONS exactly. Elsewhere (experimental) whole
    paragraphs are swapped by their opening words, because the Windows text
    promises things that do not exist there: find, the capture-hidden marker,
    the badge and the Start button. Instructions that promise a tool the model
    cannot use send it straight into errors.
    """
    if platform == "win32":
        return WINDOWS_INSTRUCTIONS
    name = system.name(platform)
    if platform == "darwin":
        launch = ("open applications from the Dock or Finder instead of "
                  "pressing cmd+space")
        keys = (" On macOS, shortcuts use cmd rather than ctrl: 'cmd+s', not "
                "'ctrl+s'.")
    else:
        launch = ("open applications from the launcher or menu instead of "
                  "pressing the Super key")
        keys = ""
    swaps = {
        "These tools drive a real Windows desktop": (
            f"These tools drive a real {name} desktop: a real mouse, a real "
            f"keyboard, and real screenshots of whatever the user currently "
            f"has open. Everything you do happens on their machine while they "
            f"are watching. {system.EXPERIMENTAL_NOTE}"),
        "Look with find before you look with screenshot": (
            f"find, read and set_value are not available on {name} yet: they "
            f"use Windows UI Automation. Look with screenshot and click by the "
            f"coordinates you read off the image."),
        "Not every window can be read this way": None,
        "Actions check their own work": (
            "Every action returns the screen it produced. Do NOT call "
            "screenshot after an action - you already have the picture. Pass "
            "capture=false when you genuinely do not need to look."),
        "Work the interface the way a person would": (
            f"Work the interface the way a person would: click the visible "
            f"control rather than pressing its keyboard shortcut. Open a menu "
            f"and click the item instead of using the accelerator; {launch}; "
            f"click into a field before typing. The user is watching their "
            f"real screen, and a run driven by shortcuts shows them nothing "
            f"they can follow.{keys}"),
        "Call finish when the user's task is done": (
            "Call finish when the user's task is done."),
    }
    out = []
    for paragraph in WINDOWS_INSTRUCTIONS.split("\n\n"):
        for opening, replacement in swaps.items():
            if paragraph.startswith(opening):
                if replacement is not None:
                    out.append(replacement)
                break
        else:
            out.append(paragraph)
    return "\n\n".join(out)


SERVER_INSTRUCTIONS = build_instructions(sys.platform)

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

#: The perception layer. UIA answers "what is on screen" as text, which is both
#: cheaper and more precise than answering it with a picture; the screenshot
#: path below is untouched and remains the fallback for everything UIA cannot
#: see, which is a real and permanent category rather than a transitional one.
_uia = uia.UiaService()
_registry = elements.Registry()
_cache = elements.WindowCache()

#: Running totals, so the decision about what to build next is made on
#: measurements rather than argument. Reported by get_screen_info.
_stats = {
    "find": 0,
    "uia_scans": 0,
    "cache_hits": 0,
    "verified_without_image": 0,
    "escalated_to_image": 0,
    "uia_ms": 0.0,
}


def _uia_enabled() -> bool:
    return os.environ.get("GHOSTHAND_UIA", "1").strip().lower() not in (
        "0", "false", "no", "off"
    )


def _return_enabled() -> bool:
    return os.environ.get("GHOSTHAND_RETURN", "1").strip().lower() not in (
        "0", "false", "no", "off"
    )


#: The window that had focus when the current run began, before Ghosthand
#: touched anything: almost always the one the user typed their request into.
#: It only breaks ties -- home.find_home decides -- for a client that owns
#: several windows. Cleared by finish, so each run records its own.
_run_start_focus: int | None = None


def _note_run_start() -> None:
    """Remember the focused window, once per run. Never raises."""
    global _run_start_focus
    if _run_start_focus is None and system.IS_WINDOWS:
        _run_start_focus = home.foreground()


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


#: capture is tri-state. "auto" sends the picture only when the structured
#: layer could not account for what the action did; True and False keep exactly
#: the meanings they have always had, so no existing caller changes behaviour.
CAPTURE_AUTO = "auto"


def _wants_image(capture) -> bool:
    return capture is True or (isinstance(capture, str)
                               and capture.strip().lower() in ("1", "true", "yes"))


def _is_auto(capture) -> bool:
    if isinstance(capture, str):
        return capture.strip().lower() not in ("0", "false", "no", "1", "true", "yes")
    return capture is None


def _respond(text: str, capture, region=None, force: bool = False,
             structured: str = ""):
    """Fuse an action's outcome with evidence of what it did.

    Returning that evidence from the action itself is the single change that
    most reduces how long a task takes, and none of it is the server going
    faster: it removes an entire model round trip per step.

    The evidence is now whichever kind is cheaper and sufficient. If the
    accessibility tree can say what changed, a line of text says it for a
    fraction of the tokens an image costs. If it cannot -- an unreadable
    window, or a click that produced no structural change -- the picture is
    sent exactly as before. `structured` being empty is precisely that signal.
    """
    if capture is False or (isinstance(capture, str)
                            and capture.strip().lower() in ("0", "false", "no")):
        return text

    if _is_auto(capture) and structured and not force:
        _stats["verified_without_image"] += 1
        return f"{text}\n{structured}"

    if _is_auto(capture):
        _stats["escalated_to_image"] += 1
    blocks = _capture_blocks(region=region, force=force)
    merged = f"{text}\n{blocks[0]}"
    return [merged, *blocks[1:]]


# --------------------------------------------------------------------------
# Perception. Everything below answers "what is on screen" without a picture,
# and every one of these degrades to a plain message rather than raising: a
# perception aid that can fail the action it describes is worse than none.
# --------------------------------------------------------------------------


def _uia_ready() -> bool:
    return _uia_enabled() and _uia.available


def _elements_for(hwnd: int, fresh: bool = False):
    """This window's controls, from cache when it is fresh enough."""
    if not fresh:
        cached = _cache.get(hwnd)
        if cached is not None:
            _stats["cache_hits"] += 1
            return cached
    found, truncated, elapsed = _uia.scan_window(hwnd)
    _stats["uia_scans"] += 1
    _stats["uia_ms"] += elapsed
    if found:
        _cache.put(hwnd, found)
    return found


def _visible_elements(scope: str, fresh: bool = False):
    """Controls in scope, plus a note about where they came from."""
    if scope.strip().lower() in ("desktop", "all"):
        found, truncated, elapsed = _uia.scan_desktop()
        _stats["uia_scans"] += 1
        _stats["uia_ms"] += elapsed
        return found, "the whole desktop", truncated
    hwnd, title = uia.foreground_window()
    if not hwnd:
        return [], "no focused window", False
    return _elements_for(hwnd, fresh=fresh), f"{title!r}", False


def _resolve_element(token: str):
    """A handle -> the control it names, read again right now.

    Returns (element, note, error). A handle that cannot be resolved produces
    an error and never a coordinate: the position recorded when the handle was
    minted is exactly what must not be reused once the interface has moved on.
    """
    handle = _registry.get(token)
    if handle is None:
        return None, "", (f"No element {token!r}. Call find first; handles come "
                          f"from it and do not survive a server restart.")
    if not _uia_ready():
        return None, "", _uia.unavailable_reason
    found = _elements_for(handle.hwnd, fresh=True)
    element, note = _registry.resolve(token, found)
    if element is None:
        return None, "", note
    return element, note, ""


def _resolve_target(token: str):
    """A handle -> a point to click, in model coordinates."""
    element, note, error = _resolve_element(token)
    if element is None:
        return None, note, error
    x, y = _screen.to_model(*elements.centre_of(element.bbox))
    return (x, y), note, ""


class _Before:
    """What the screen looked like before an action, for comparing after."""

    __slots__ = ("hwnd", "title", "snapshot")

    def __init__(self, hwnd: int, title: str, snapshot: dict) -> None:
        self.hwnd = hwnd
        self.title = title
        self.snapshot = snapshot


def _before_action(capture) -> _Before | None:
    """Snapshot the focused window, but only when it could be used.

    Skipped entirely unless capture is "auto" -- a caller who has already asked
    for the image, or for nothing, must not pay for a scan whose answer is
    going to be discarded.
    """
    if not _is_auto(capture) or not _uia_ready():
        return None
    hwnd, title = uia.foreground_window()
    if not hwnd:
        return None
    found = _elements_for(hwnd)
    if not found:
        return None
    return _Before(hwnd, title, elements.snapshot(found))


def _after_action(before: _Before | None) -> str:
    """What the action changed, as text, or "" if that cannot be established.

    Returning "" is the escalation signal, and it is deliberately returned for
    two quite different situations: a window that publishes nothing, and a
    click that genuinely changed nothing structural. Both mean the same thing
    to the caller -- the text cannot stand in for the picture, so send the
    picture.
    """
    if before is None:
        return ""
    _cache.invalidate(before.hwnd)

    hwnd, title = uia.foreground_window()
    if hwnd and hwnd != before.hwnd:
        # A new window took focus. Diffing the old one would report nothing
        # while a dialog the model needs to know about sits on top of it.
        _cache.invalidate(hwnd)
        arrived = _elements_for(hwnd, fresh=True)
        if not arrived:
            return ""
        listed = [e for e in arrived if e.name and e.actionable][:6]
        names = ", ".join(repr(e.name) for e in listed)
        detail = f" Controls: {names}." if names else ""
        return f"Focus moved to {title!r}.{detail}"

    after = _elements_for(before.hwnd, fresh=True)
    if not after:
        return ""
    return elements.render_diff(
        elements.diff(before.snapshot, elements.snapshot(after)))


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
    _note_run_start()
    note = (
        "" if not system.IS_WINDOWS or privilege.is_elevated() else
        " This server is NOT running elevated, so Windows will silently discard "
        "clicks and keystrokes aimed at any window owned by an elevated program "
        "- Task Manager, regedit, Device Manager and most installers. Those "
        "tools will tell you when a specific window is out of reach. To fix it, "
        "the user restarts Claude Desktop or Claude Code as Administrator; this "
        "server cannot elevate itself."
    )
    if not system.IS_WINDOWS:
        perception = f" {uia.UNAVAILABLE_OFF_WINDOWS}"
    elif not _uia_enabled():
        perception = (" Element lookup is switched off (GHOSTHAND_UIA), so "
                      "find is unavailable and screenshot is the only way to "
                      "look.")
    elif _uia.available:
        perception = (
            " find is available: it reads the controls applications publish "
            "for accessibility, which is much cheaper than a screenshot and "
            "needs no coordinate. Prefer it, and fall back to screenshot for "
            "windows that publish nothing."
        )
    else:
        perception = f" {_uia.unavailable_reason}"

    measured = ""
    if _stats["uia_scans"]:
        average = _stats["uia_ms"] / _stats["uia_scans"]
        measured = (
            f" So far this session: {_stats['find']} find calls, "
            f"{_stats['uia_scans']} scans averaging {average:.0f} ms, "
            f"{_stats['cache_hits']} served from cache, "
            f"{_stats['verified_without_image']} actions confirmed without an "
            f"image, {_stats['escalated_to_image']} needing one."
        )

    return (
        f"Screenshots are {_screen.model_width} x {_screen.model_height} pixels. "
        f"Use coordinates in that range, origin top-left. "
        f"(The physical display is {_screen.native_width} x "
        f"{_screen.native_height}; this server converts for you.)"
        f"{note}{perception}{measured}{system.current_limits()}"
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
    _note_run_start()
    box, error = _parse_region(region)
    if error:
        return error
    return _capture_blocks(region=box, force=force)


@mcp.tool()
def find(query: str, scope: str = "foreground", limit: int = 8,
         fresh: bool = False) -> str:
    """Find controls by name, without taking a screenshot.

    This is the cheap way to look. Applications publish their controls for
    accessibility - names, types, current values - and this reads that
    directly, so a whole window costs a fraction of what one picture of it
    costs and there is no coordinate to estimate.

    query matches names, ids, values and control types, case-insensitively.
    Each result comes back with a handle:

        e3  [Button] 'Save' in 'Toolbar'  (412, 96)

    Pass that handle straight to another tool - click(target="e3") - and the
    right thing is clicked even if the window has moved since.

    scope is "foreground" for the focused window, or "desktop" to search every
    visible window. fresh=true re-reads instead of using the last couple of
    seconds of cached state.

    An empty result is a real answer: some windows publish nothing at all.
    Use screenshot for those.
    """
    if not _uia_ready():
        return _uia.unavailable_reason
    _stats["find"] += 1

    with _status(f"looking for {query!r}"):
        found, where, truncated = _visible_elements(scope, fresh=fresh)

    if not found:
        return (f"Nothing readable in {where}. This window publishes no "
                f"accessibility information - use screenshot to see it.")

    matches = elements.rank(found, query, limit=max(1, min(int(limit), 25)))
    if not matches:
        return (f"No control matching {query!r} in {where} "
                f"({len(found)} readable). Try a shorter query, scope="
                f"\"desktop\", or screenshot to look directly.")

    header = f"{len(matches)} match(es) in {where}:"
    if truncated:
        header += " (scan truncated - there may be more)"
    return header + "\n" + elements.render_matches(
        matches, _screen.to_model, _registry)


@mcp.tool()
def read(target: str) -> str:
    """Read one control's current state, by handle, without a screenshot.

    Use it to confirm a setting is what you think it is before changing it, or
    to check the result of something you did.
    """
    element, note, error = _resolve_element(target)
    if element is None:
        return error
    x, y = _screen.to_model(*elements.centre_of(element.bbox))
    value = element.value if element.value else "(no value)"
    state = "enabled" if element.enabled else "disabled"
    prefix = f"{note} " if note else ""
    return (f"{prefix}{target}: [{element.control_type}] {element.name!r} = "
            f"{value}, {state}, at ({x}, {y}).")


def _pick_from_list(element, target: str, value: str, capture, box):
    """Open a drop-down and click the option named, like a person would.

    Kept out of set_value because it is a different mechanism wearing the same
    name: nothing here sets anything, it opens a list and clicks an item, and
    the value changes as a consequence.
    """
    with _status(f"opening {element.name or target!r}"):
        item_box, error = _uia.open_list(element.runtime_id, value)
    if item_box is None:
        _uia.collapse(element.runtime_id)
        return error

    x, y = _screen.to_model(*elements.centre_of(item_box))
    text, ok = _do_click(x, y)
    if not ok:
        _uia.collapse(element.runtime_id)
        return text

    _cache.invalidate(element.hwnd)
    after = _uia.read(element.runtime_id)
    if after is None:
        return _respond(f"Clicked {value!r} in {element.name or target!r}, but "
                        f"it could not be read back to confirm.", capture,
                        region=box)
    verified = str(after.value).strip().lower() == str(value).strip().lower()
    summary = (f"{element.name or target!r} is now {after.value!r}"
               if verified else
               f"Clicked {value!r} in {element.name or target!r}, but it reads "
               f"{after.value!r}.")
    return _respond(summary, capture, region=box,
                    structured="verified" if verified else "")


@mcp.tool()
def set_value(target: str, value: str, capture=CAPTURE_AUTO,
              region: list[int] | None = None):
    """Set a control's value directly, for the few where clicking is impractical.

    Choosing an item in a long dropdown or putting a slider on an exact number
    takes several imprecise clicks; this does it in one step and confirms the
    result. Everything else should be a real click - the user is watching, and
    a marker follows your clicks so they can see what is happening.

    value is text for a text box, a number for a slider, and "on" or "off" for
    a checkbox. The control is read back afterwards and the reply says whether
    the change actually took.
    """
    box, error = _parse_region(region)
    if error:
        return error

    element, note, error = _resolve_element(target)
    if element is None:
        return error

    if "Expand" in element.patterns:
        # A drop-down is opened and its option clicked for real, because
        # selecting one programmatically does not notify the application.
        return _pick_from_list(element, target, value, capture, box)

    with _status(f"setting {element.name or target!r}"):
        ok, detail = _uia.set_value(element.runtime_id, value)
    if not ok:
        return detail

    _cache.invalidate(element.hwnd)
    after = _uia.read(element.runtime_id)
    if after is None:
        return _respond(f"{element.name or target!r} {detail}, but it could "
                        f"not be read back to confirm.", capture, region=box)

    verified = after.value == value or str(after.value).lower() == str(value).lower()
    summary = (f"{element.name or target!r} {detail}; now {after.value!r}"
               f"{'' if verified else ' (asked for ' + repr(value) + ')'}.")
    return _respond(summary, capture, region=box,
                    structured="verified" if verified else "")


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
    _note_run_start()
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


def _point_for(target, x, y, what: str):
    """Work out where an action should happen. Returns (point, note, error).

    Accepts either a handle from find or a raw coordinate, and insists on
    exactly one of them being usable.
    """
    if target:
        point, note, error = _resolve_target(str(target))
        if error:
            return None, "", error
        return point, note, ""
    if x is None or y is None:
        return None, "", (f"{what} needs either target=... from find, or both "
                          f"x and y. find is usually the better one: it does "
                          f"not require you to estimate a coordinate.")
    return (int(x), int(y)), "", ""


@mcp.tool()
def click(x: int | None = None, y: int | None = None,
          target: str | None = None, button: str = "left", count: int = 1,
          modifiers: str = "", capture=CAPTURE_AUTO,
          region: list[int] | None = None):
    """Click a control, and get back evidence of what happened.

    Prefer target, from find: click(target="e3") clicks the control that handle
    names, wherever it currently is, with no coordinate to estimate. Fall back
    to x and y for windows that publish nothing.

    Prefer clicking over keyboard shortcuts: click the visible control, open
    menus and click their items. button is "left", "right" or "middle"; count
    is 1 for a single click, 2 to double-click, 3 to triple-click.

    modifiers holds keys down across the click, as "ctrl", "shift" or
    "ctrl+shift". Use it to add to a selection, extend a range, or open an item
    in a new tab - things a click alone cannot express.

    Do not follow this with screenshot. The reply already carries either a note
    of what changed or the picture, whichever was needed.
    """
    box, error = _parse_region(region)
    if error:
        return error
    point, note, error = _point_for(target, x, y, "click")
    if error:
        return error
    before = _before_action(capture)
    text, ok = _do_click(point[0], point[1], button, count, modifiers)
    if not ok:
        return text  # nothing happened, so there is nothing new to look at
    return _respond(f"{note} {text}".strip(), capture, region=box,
                    structured=_after_action(before))


@mcp.tool()
def move_mouse(x: int | None = None, y: int | None = None,
               target: str | None = None, capture=CAPTURE_AUTO,
               region: list[int] | None = None):
    """Move the pointer without clicking.

    Useful for revealing hover states before deciding where to click; the
    reply shows the hover.
    """
    box, error = _parse_region(region)
    if error:
        return error
    point, note, error = _point_for(target, x, y, "move_mouse")
    if error:
        return error
    before = _before_action(capture)
    text, ok = _do_move(point[0], point[1])
    if not ok:
        return text
    return _respond(f"{note} {text}".strip(), capture, region=box,
                    structured=_after_action(before))


@mcp.tool()
def drag(from_x: int, from_y: int, to_x: int, to_y: int, modifiers: str = "",
         capture=CAPTURE_AUTO, region: list[int] | None = None):
    """Press at one point, drag to another, release, and see the result.

    For selecting text, moving windows, and dragging sliders. modifiers holds
    keys down for the whole drag, as "ctrl" or "shift".

    To put a slider on an exact value, set_value is more precise than a drag.
    """
    box, error = _parse_region(region)
    if error:
        return error
    before = _before_action(capture)
    text, ok = _do_drag(from_x, from_y, to_x, to_y, modifiers)
    if not ok:
        return text
    return _respond(text, capture, region=box,
                    structured=_after_action(before))


@mcp.tool()
def scroll(x: int | None = None, y: int | None = None,
           target: str | None = None, direction: str = "down", amount: int = 3,
           modifiers: str = "", capture=CAPTURE_AUTO,
           region: list[int] | None = None):
    """Scroll the surface under a point, or under a control from find.

    direction is "up", "down", "left" or "right". modifiers holds keys down
    across the scroll - "ctrl" zooms in most applications.
    """
    box, error = _parse_region(region)
    if error:
        return error
    point, note, error = _point_for(target, x, y, "scroll")
    if error:
        return error
    before = _before_action(capture)
    text, ok = _do_scroll(point[0], point[1], direction, amount, modifiers)
    if not ok:
        return text
    return _respond(f"{note} {text}".strip(), capture, region=box,
                    structured=_after_action(before))


@mcp.tool()
def type_text(text: str, target: str | None = None, capture=CAPTURE_AUTO,
              region: list[int] | None = None):
    """Type text, into the focused field or into one you name.

    Passing target clicks that field first and then types, which is the whole
    interaction in one call. Without it, this types wherever focus already is,
    so click into the field first.

    This types literal characters; use press_key for Enter, Tab and shortcuts.
    """
    box, error = _parse_region(region)
    if error:
        return error

    note = ""
    before = _before_action(capture)
    if target:
        point, note, error = _resolve_target(str(target))
        if error:
            return error
        clicked, ok = _do_click(point[0], point[1])
        if not ok:
            return clicked

    message, ok = _do_type(text)
    if not ok:
        return message
    return _respond(f"{note} {message}".strip(), capture, region=box,
                    structured=_after_action(before))


@mcp.tool()
def press_key(combo: str, capture=CAPTURE_AUTO,
              region: list[int] | None = None):
    """Press a key or a combination, such as "Return", "ctrl+s", "alt+F4".

    A fallback for when there is no clickable path to what you need, or when
    two attempts at a target have already failed.
    """
    box, error = _parse_region(region)
    if error:
        return error
    before = _before_action(capture)
    message, ok = _do_key(combo)
    if not ok:
        return message
    return _respond(message, capture, region=box,
                    structured=_after_action(before))


@mcp.tool()
def wait(seconds: float = 1.0, capture=CAPTURE_AUTO,
         region: list[int] | None = None):
    """Pause, capped at 5 seconds, then report what is on screen.

    Use after launching an application, so what comes back is the app rather
    than a loading spinner.
    """
    box, error = _parse_region(region)
    if error:
        return error
    before = _before_action(capture)
    message, ok = _do_wait(seconds)
    if not ok:
        return message
    return _respond(message, capture, region=box,
                    structured=_after_action(before))


@mcp.tool()
def finish() -> str:
    """Call this when you have finished what the user asked for.

    A badge sits on the user's screen for as long as Ghosthand is working, so
    they can tell a run that is still going from one that is over. This server
    is never told a task has ended - the pause where you decide the next click
    looks exactly like the pause after your last one - so you are the only
    thing that knows. Calling this clears the badge and the marker at once.

    It also brings the user's Claude window back to the front, so they land
    on your answer instead of the app you were driving. That makes it the last
    call of a task, not a pause: anything typed after it goes to their Claude
    window. If you must act again, click into the target first.
    """
    global _run_start_focus
    _marker.idle()
    hint, _run_start_focus = _run_start_focus, None
    text = "Cleared the on-screen badge and marker."
    if system.IS_WINDOWS and _return_enabled():
        if home.return_home(hint):
            text += " Brought the user's Claude window back to the front."
        else:
            text += " Could not find the user's Claude window to bring back."
    return text


@mcp.tool()
def run_sequence(steps: list[dict], capture=CAPTURE_AUTO,
                 region: list[int] | None = None):
    """Run several actions in order, and see the screen once at the end.

    For steps you can already predict: opening a menu and picking a known
    item, filling a form that is fully visible, working a dropdown. One call,
    one round of thinking, instead of one of each per click.

    Each step is an object with "action" and that action's arguments:

        {"action": "click", "target": "e3"}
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
    before = _before_action(capture)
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
                point, note, error = _point_for(
                    step.get("target"), step.get("x"), step.get("y"), name)
                if error:
                    text, ok = error, False
                else:
                    text, ok = _do_click(point[0], point[1], button, count,
                                         step.get("modifiers", ""))
                    text = f"{note} {text}".strip()
            elif name == "move_mouse":
                point, note, error = _point_for(
                    step.get("target"), step.get("x"), step.get("y"), name)
                if error:
                    text, ok = error, False
                else:
                    text, ok = _do_move(point[0], point[1])
            elif name == "drag":
                text, ok = _do_drag(int(step["from_x"]), int(step["from_y"]),
                                    int(step["to_x"]), int(step["to_y"]),
                                    step.get("modifiers", ""))
            elif name == "scroll":
                point, note, error = _point_for(
                    step.get("target"), step.get("x"), step.get("y"), name)
                if error:
                    text, ok = error, False
                else:
                    text, ok = _do_scroll(point[0], point[1],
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
    # A batch that failed part-way is exactly when the picture is worth having:
    # the model has to work out where it actually ended up.
    structured = "" if failed else _after_action(before)
    return _respond(header + "\n" + "\n".join(log), capture, region=box,
                    structured=structured)


def main() -> None:
    screen.enable_dpi_awareness()
    _start_marker()
    if _uia_enabled():
        _uia.start()
    try:
        mcp.run(transport="stdio")
    finally:
        _marker.stop()
        _uia.stop()

