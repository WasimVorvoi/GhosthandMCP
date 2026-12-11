"""The on-screen cursor marker that shows where Claude is about to act.

This is a real always-on-top window on the real desktop, distinct from the
crosshair `screen.annotate` draws into the timeline after the fact.

Two Windows-specific properties make it viable at all:

- It must not receive the clicks Claude issues, or every click would land on
  this window instead of the target application. WS_EX_TRANSPARENT handles that.
- It must not appear in the screenshots Claude sees, or Claude would be looking
  at a marker that is not part of the user's desktop. SetWindowDisplayAffinity
  with WDA_EXCLUDEFROMCAPTURE handles that, and `verify_capture_exclusion`
  proves it rather than assuming it.

The whole module is owned by the UI thread. The agent worker never touches it;
it asks for a move through the event queue and waits on a threading.Event.
"""

from __future__ import annotations

import io
import math
import queue
import threading
import sys
import time

try:
    import tkinter as tk
except ImportError:  # e.g. Linux without python3-tk; the marker needs Windows anyway
    tk = None  # type: ignore[assignment]

ACCENT_RGB = (217, 119, 87)  # #D97757
ACCENT_HEX = "#D97757"

# ---------------------------------------------------------------- status badge
ACCENT_DIM_HEX = "#8A5040"
BADGE_BG = "#16161A"
BADGE_BORDER = "#33333D"
BADGE_TEXT = "#F5F5F7"
BADGE_TEXT_DIM = "#9AA0A6"

BADGE_W, BADGE_H = 300, 38
BADGE_MARGIN = 16

#: How long the marker may sit before it is retired.
#:
#: The marker points at one click. Seconds after that click it is describing
#: something that already happened, so it goes early and often -- a stale ring
#: on the desktop reads as "still working" when nothing is.
MARKER_IDLE_SECONDS = 8.0

#: Fallback for the badge only, and deliberately long.
#:
#: The badge answers "is Ghosthand still on this task?", and the honest answer
#: spans the whole run, including the stretches where Claude is reading, running
#: something else, or thinking for a minute. Retiring it on the same short clock
#: as the marker made it blink out mid-task, which is worse than useless: the
#: user reads "gone" as "finished".
#:
#: This process is never told a task ended, so the reliable signal is the client
#: calling finish(). Three minutes is the backstop for when that does not
#: happen -- long enough to cover any realistic gap between calls, short enough
#: that a forgotten badge does not sit there all afternoon.
STATUS_IDLE_SECONDS = 180.0

#: Pulse animation frame interval, capped at one Windows timer tick for the same
#: reason the glide is -- see FRAME_INTERVAL_MS.
BADGE_PULSE_MS = 15

# A colour that never appears in the marker artwork, used as the transparency
# key so the square window reads as just the ring.
TRANSPARENT_KEY = "#010203"

SIZE = 28
DEFAULT_STEPS = 12

#: Windows schedules timers on a ~15.6 ms tick, and Tk's after() rounds up to
#: whole ticks. Anything from 16 to 31 ms therefore costs the same two ticks as
#: 31 ms does, so a frame interval must stay at or below one tick to be worth
#: asking for. It also has to hold when another process raises the system timer
#: resolution to 1 ms, which happens whenever media is playing: at 15 ms the
#: frame lands at 15-15.6 ms either way, where 18 would swing between 18 and 31.
FRAME_INTERVAL_MS = 15

#: How often the Tk thread drains commands posted from the MCP thread.
PUMP_INTERVAL_MS = 5

#: 12 frames at one tick each. The previous 300 ms over 12 steps asked for
#: after(25), which is two ticks -- so the glide really took ~405 ms, not 300.
#: Same path, same easing, same frame count, roughly half the wait.
DEFAULT_DURATION_MS = DEFAULT_STEPS * FRAME_INTERVAL_MS

# Win32 constants
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_NOACTIVATE = 0x08000000
_WS_EX_TOOLWINDOW = 0x00000080
_WDA_EXCLUDEFROMCAPTURE = 0x00000011
_LWA_ALPHA = 0x00000002


def glide_path(
    start: tuple[int, int], end: tuple[int, int], steps: int = DEFAULT_STEPS
) -> list[tuple[int, int]]:
    """Interpolated points from start to end with a cubic ease-out.

    Pure and deterministic — no Tk, no display, no clock. The last point is
    always exactly `end`, so an animation can never leave the marker a pixel or
    two off the place the click will actually happen.
    """
    ex, ey = int(end[0]), int(end[1])
    if steps < 1:
        return [(ex, ey)]

    sx, sy = int(start[0]), int(start[1])
    if (sx, sy) == (ex, ey):
        return [(ex, ey)]

    points: list[tuple[int, int]] = []
    for i in range(1, steps + 1):
        t = i / steps
        eased = 1 - (1 - t) ** 3
        points.append((round(sx + (ex - sx) * eased), round(sy + (ey - sy) * eased)))
    points[-1] = (ex, ey)
    return points


def toplevel_hwnd(win) -> int:
    """The real top-level window handle for a Tk toplevel.

    Tk's winfo_id() hands back a CHILD window — Tk wraps each toplevel in a
    frame. SetWindowDisplayAffinity requires an actual top-level window and
    rejects a child with ERROR_INVALID_PARAMETER, so walk up to the root.
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    handle = int(win.winfo_id())
    while True:
        parent = user32.GetParent(wintypes.HWND(handle))
        if not parent:
            return handle
        handle = int(parent)


def set_click_through(win, enabled: bool, opaque: bool = False) -> None:
    """Let clicks pass through the window, or stop them.

    Overlays must not swallow the clicks Claude issues. The status panel turns
    this off once a run has finished, so its dismiss control becomes usable at
    a point when Claude is no longer clicking anything.
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
        user32.SetWindowLongW.restype = ctypes.c_long

        hwnd = wintypes.HWND(toplevel_hwnd(win))
        style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
        if enabled:
            style |= _WS_EX_TRANSPARENT
        else:
            style &= ~_WS_EX_TRANSPARENT
        user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, style)
        if opaque:
            # Changing extended styles can drop a window's layered attributes,
            # and a layered window without them is invisible. Re-assert them.
            make_opaque(win)
    except Exception:
        pass


def make_opaque(win) -> None:
    """Give a layered window full-opacity layered attributes.

    WS_EX_LAYERED without a SetLayeredWindowAttributes or UpdateLayeredWindow
    call produces a window that is completely INVISIBLE — it is mapped, it
    reports IsWindowVisible true, it has a correct rectangle, and it paints
    nothing. Windows that set their own transparency (Tk's -transparentcolor
    does this) already carry the attributes; any window that does not must set
    them here or it will never appear on screen.

    Changing extended styles can also drop these attributes, so this is
    re-applied after any style toggle.
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetLayeredWindowAttributes.argtypes = [
            wintypes.HWND, wintypes.COLORREF, ctypes.c_byte, wintypes.DWORD
        ]
        user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
        user32.SetLayeredWindowAttributes(
            wintypes.HWND(toplevel_hwnd(win)), 0, 255, _LWA_ALPHA
        )
    except Exception:
        pass


def apply_overlay_styles(
    win, click_through: bool = True, opaque: bool = False
) -> tuple[bool, str | None]:
    """Make a window click-through and invisible to screen capture.

    Pass opaque=True for a window that manages no transparency of its own —
    see make_opaque for why omitting it yields an invisible window.

    Returns (capture_safe, failure_reason). Never raises — an overlay is a
    viewing aid and must not be able to break a run.
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
        user32.SetWindowLongW.restype = ctypes.c_long

        hwnd = wintypes.HWND(toplevel_hwnd(win))
        style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
        style |= _WS_EX_LAYERED | _WS_EX_NOACTIVATE | _WS_EX_TOOLWINDOW
        if click_through:
            style |= _WS_EX_TRANSPARENT
        user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, style)
        if opaque:
            make_opaque(win)

        ctypes.set_last_error(0)
        if not user32.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE):
            code = ctypes.get_last_error()
            return False, f"Windows rejected SetWindowDisplayAffinity (error {code})"
        return True, None
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def clamp_to_screen(
    x: int, y: int, screen_w: int, screen_h: int, size: int = SIZE
) -> tuple[int, int]:
    """Top-left corner for a `size` window centred on (x, y), kept on screen.

    `Screen.to_screen` clamps the target coordinate to the display, but the
    marker is drawn centred on that target — so a click within half a marker of
    any edge would push the window past it. Near an edge the marker is nudged
    inward and sits slightly off-centre from the click point, which is the right
    trade: a visible marker two pixels off beats an invisible one.
    """
    half = size // 2
    left = max(0, min(x - half, screen_w - size))
    top = max(0, min(y - half, screen_h - size))
    return left, top


class CursorOverlay:
    """A click-through, capture-excluded marker window."""

    def __init__(
        self,
        master,
        screen_w: int | None = None,
        screen_h: int | None = None,
    ) -> None:
        # Real physical pixels. Falls back to Tk's view, which is correct only
        # because enable_dpi_awareness() has already run.
        self._screen_w = int(screen_w or master.winfo_screenwidth())
        self._screen_h = int(screen_h or master.winfo_screenheight())
        self.capture_safe = True
        self.fallback_reason: str | None = None
        self._x = 0
        self._y = 0
        self._visible = False
        self._destroyed = False

        self._win = tk.Toplevel(master)
        self._win.withdraw()
        self._win.overrideredirect(True)
        self._win.attributes("-topmost", True)
        try:
            self._win.attributes("-transparentcolor", TRANSPARENT_KEY)
        except tk.TclError:
            # Non-Windows Tk, or a build without the attribute. The marker still
            # works, it just carries a small square backdrop.
            pass

        self._canvas = tk.Canvas(
            self._win, width=SIZE, height=SIZE, bg=TRANSPARENT_KEY,
            highlightthickness=0, bd=0,
        )
        self._canvas.pack()
        self._draw()
        self._win.geometry(f"{SIZE}x{SIZE}+0+0")
        self._win.update_idletasks()
        self._apply_win32_styles()

    # ------------------------------------------------------------- appearance

    def _draw(self) -> None:
        pad = 3
        self._canvas.create_oval(
            pad, pad, SIZE - pad, SIZE - pad,
            outline=ACCENT_HEX, width=2,
        )
        centre = SIZE // 2
        self._canvas.create_oval(
            centre - 3, centre - 3, centre + 3, centre + 3,
            fill=ACCENT_HEX, outline=ACCENT_HEX,
        )

    # ------------------------------------------------------------------ win32

    def _hwnd(self) -> int:
        return toplevel_hwnd(self._win)

    def _apply_win32_styles(self) -> None:
        self.capture_safe, self.fallback_reason = apply_overlay_styles(
            self._win, click_through=True
        )

    # ---------------------------------------------------------------- motion

    def _place(self, x: int, y: int) -> None:
        self._x, self._y = int(x), int(y)
        left, top = clamp_to_screen(
            self._x, self._y, self._screen_w, self._screen_h
        )
        self._win.geometry(f"{SIZE}x{SIZE}+{left}+{top}")

    @property
    def position(self) -> tuple[int, int]:
        return self._x, self._y

    @property
    def visible(self) -> bool:
        return self._visible

    def show(self, x: int, y: int) -> None:
        if self._destroyed:
            return
        self._place(x, y)
        self._win.deiconify()
        self._win.lift()
        self._visible = True

    def hide(self) -> None:
        if self._destroyed:
            return
        self._win.withdraw()
        self._visible = False

    def glide_to(
        self,
        x: int,
        y: int,
        on_done=None,
        duration_ms: int = DEFAULT_DURATION_MS,
        steps: int = DEFAULT_STEPS,
    ) -> None:
        """Animate to (x, y) in real screen pixels, then call on_done.

        on_done is invoked exactly once on every path, including the ones that
        skip the animation — the worker is blocked on it.
        """
        if self._destroyed:
            if on_done is not None:
                on_done()
            return

        if not self._visible:
            # Nothing to glide from; just appear.
            self.show(x, y)
            if on_done is not None:
                on_done()
            return

        path = glide_path((self._x, self._y), (x, y), steps)
        # Capped at one timer tick: asking for longer than FRAME_INTERVAL_MS
        # buys a whole extra tick per frame, which is how the previous 25 ms
        # request turned a nominal 300 ms glide into a real 405 ms one.
        interval = min(max(duration_ms // max(len(path), 1), 1), FRAME_INTERVAL_MS)

        def advance(index: int) -> None:
            if self._destroyed or index >= len(path):
                if on_done is not None:
                    on_done()
                return
            px, py = path[index]
            self._place(px, py)
            self._win.after(interval, lambda: advance(index + 1))

        advance(0)

    def destroy_overlay(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self._visible = False
        try:
            self._win.destroy()
        except tk.TclError:
            pass


def run_looks_over(last_status: float, now: float,
                   timeout: float = STATUS_IDLE_SECONDS) -> bool:
    """Has enough silence passed to treat the run as finished?

    Pure, so the rule can be tested without a display or a clock. A zero stamp
    means nothing has happened yet, which is not the same as a run that has
    just ended and must not retire anything.
    """
    if last_status <= 0.0:
        return False
    return (now - last_status) > timeout


def badge_origin(
    screen_w: int, screen_h: int, margin: int = BADGE_MARGIN
) -> tuple[int, int]:
    """Top-left corner for the badge, pinned to the top-right of the screen.

    Pure so the placement is testable without a display. Deliberately not the
    top-left: that corner is pyautogui's failsafe, the one thing that aborts a
    run mid-action, and it should stay unobstructed and unambiguous.
    """
    return max(0, screen_w - BADGE_W - margin), max(0, margin)


class StatusBadge:
    """A small always-on-top badge saying whether Ghosthand is currently acting.

    Three states, because that is exactly what this process can honestly report:

        acting   - a tool call is executing right now, and the label says which
        thinking - no call in flight, but one happened recently, so the model
                   is presumably deciding what to do next
        hidden   - nothing for STATUS_IDLE_SECONDS, which is the closest thing
                   to "finished" that the server is in a position to claim

    Like the cursor marker this must be invisible to screen capture. A badge
    Claude could see would sit in the corner of every screenshot describing what
    Claude was doing at the time, which is both noise and a feedback loop.
    """

    def __init__(self, master, screen_w: int, screen_h: int) -> None:
        self._screen_w = int(screen_w)
        self._screen_h = int(screen_h)
        self.capture_safe = True
        self.fallback_reason: str | None = None
        self._state = "hidden"
        self._label = ""
        self._phase = 0
        self._visible = False
        self._destroyed = False
        self._pulsing = False

        self._win = tk.Toplevel(master)
        self._win.withdraw()
        self._win.overrideredirect(True)
        self._win.attributes("-topmost", True)
        try:
            self._win.attributes("-transparentcolor", TRANSPARENT_KEY)
        except tk.TclError:
            pass

        self._canvas = tk.Canvas(
            self._win, width=BADGE_W, height=BADGE_H, bg=TRANSPARENT_KEY,
            highlightthickness=0, bd=0,
        )
        self._canvas.pack()
        self._build()

        left, top = badge_origin(self._screen_w, self._screen_h)
        self._win.geometry(f"{BADGE_W}x{BADGE_H}+{left}+{top}")
        self._win.update_idletasks()
        self.capture_safe, self.fallback_reason = apply_overlay_styles(
            self._win, click_through=True
        )

    # ------------------------------------------------------------- appearance

    def _rounded(self, x0, y0, x1, y1, r, **kw):
        points = [
            x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
            x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0,
        ]
        return self._canvas.create_polygon(points, smooth=True, **kw)

    def _build(self) -> None:
        self._rounded(1, 1, BADGE_W - 1, BADGE_H - 1, 10,
                      fill=BADGE_BG, outline=BADGE_BORDER, width=1)
        self._dot = self._canvas.create_oval(
            15, BADGE_H // 2 - 4, 23, BADGE_H // 2 + 4,
            fill=ACCENT_HEX, outline="",
        )
        self._title = self._canvas.create_text(
            34, BADGE_H // 2, anchor="w", text="GHOSTHAND",
            fill=BADGE_TEXT, font=("Segoe UI", 9, "bold"),
        )
        # Measured, not guessed: the rendered width of "GHOSTHAND" depends on
        # the font Windows actually resolves, and a hardcoded offset put the
        # caption on top of the title.
        bounds = self._canvas.bbox(self._title)
        caption_x = (bounds[2] if bounds else 110) + 10
        self._caption = self._canvas.create_text(
            caption_x, BADGE_H // 2, anchor="w", text="",
            fill=BADGE_TEXT_DIM, font=("Segoe UI", 9),
        )

    def _fit_caption(self, text: str) -> None:
        """Set the caption, shortened until it actually fits the badge.

        Trimming by character count does not work: forty characters of "M" is
        609 px against a 300 px badge, so a long label ran straight out of the
        pill. Width is the only thing that can be trimmed against, and it has
        to be measured because it depends on the font Windows resolves.

        Binary search rather than one character at a time, because this runs on
        the Tk thread and every probe is a real text-layout call.
        """
        limit = BADGE_W - 12
        self._canvas.itemconfigure(self._caption, text=text)
        bounds = self._canvas.bbox(self._caption)
        if bounds is None or bounds[2] <= limit:
            return
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            self._canvas.itemconfigure(self._caption, text=text[:mid] + "...")
            probe = self._canvas.bbox(self._caption)
            if probe is not None and probe[2] <= limit:
                low = mid
            else:
                high = mid - 1
        self._canvas.itemconfigure(self._caption, text=text[:low] + "...")

    def _redraw(self) -> None:
        acting = self._state == "acting"
        # Acting breathes noticeably; thinking barely stirs, so the two read
        # differently out of the corner of an eye without needing to be read.
        amplitude = 2.4 if acting else 0.9
        period = 26.0 if acting else 70.0
        radius = 4 + amplitude * (0.5 + 0.5 * math.sin(self._phase / period * math.tau))
        cx, cy = 19, BADGE_H // 2
        self._canvas.coords(
            self._dot, cx - radius, cy - radius, cx + radius, cy + radius
        )
        self._canvas.itemconfigure(
            self._dot, fill=ACCENT_HEX if acting else ACCENT_DIM_HEX
        )
        # Colour only. The caption's text is fitted in set_state, because
        # measuring it costs a text-layout call and this runs every pulse frame.
        self._canvas.itemconfigure(
            self._caption, fill=BADGE_TEXT if acting else BADGE_TEXT_DIM
        )

    def _pulse(self) -> None:
        if self._destroyed or not self._visible:
            self._pulsing = False
            return
        self._phase += 1
        self._redraw()
        self._win.after(BADGE_PULSE_MS, self._pulse)

    # ------------------------------------------------------------------ state

    @property
    def state(self) -> str:
        return self._state

    @property
    def label(self) -> str:
        return self._label

    def set_state(self, state: str, label: str = "") -> None:
        if self._destroyed:
            return
        if state == "hidden":
            self.hide()
            return
        self._state = state
        self._label = label[:120]  # a bound on layout work, not on appearance
        self._fit_caption(self._label)
        if not self._visible:
            left, top = badge_origin(self._screen_w, self._screen_h)
            self._win.geometry(f"{BADGE_W}x{BADGE_H}+{left}+{top}")
            self._win.deiconify()
            self._visible = True
        self._win.lift()
        self._redraw()
        if not self._pulsing:
            self._pulsing = True
            self._pulse()

    def hide(self) -> None:
        if self._destroyed:
            return
        self._state = "hidden"
        self._label = ""
        self._visible = False
        self._win.withdraw()

    def destroy_overlay(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self._visible = False
        try:
            self._win.destroy()
        except tk.TclError:
            pass


#: Why there is no marker or badge on macOS and Linux.
MARKER_UNAVAILABLE_OFF_WINDOWS = (
    "the on-screen marker and status badge are Windows-only for now"
)


class CursorOverlayService:
    """Owns the marker on a dedicated Tk thread, with a thread-safe interface.

    Tk must be created and driven from a single thread, and the MCP server runs
    its own loop elsewhere. So Tk gets its own thread with a hidden root, and
    every request is posted onto a queue drained by an `after()` pump on that
    thread — the same queue-and-pump pattern the GUI build used, with the roles
    inverted: the MCP handler is now the worker and Tk is the passive side.

    Every method is safe to call from the MCP thread. If the marker could not
    be created, or could not be proven invisible to screen capture, the service
    degrades to doing nothing rather than failing a tool call.
    """

    def __init__(self, screen_w: int, screen_h: int) -> None:
        self._screen_w = screen_w
        self._screen_h = screen_h
        self._commands: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._usable = False
        self._reason: str | None = None
        self._overlay: CursorOverlay | None = None
        self._badge: StatusBadge | None = None
        #: Monotonic stamp of the last status update, read by the idle watchdog
        #: on the Tk thread. Written from the MCP thread; a float assignment is
        #: atomic under the GIL, and a stale read costs one 5 ms poll.
        self._last_status = 0.0
        self._root = None
        self._stopping = False

    @property
    def usable(self) -> bool:
        return self._usable

    @property
    def reason(self) -> str | None:
        return self._reason

    def start(self, verify_with=None, timeout: float = 15.0) -> bool:
        """Bring the marker up. `verify_with` is a Screen used to prove that
        capture exclusion actually works; without proof the marker stays off.

        Off Windows the marker never starts. Hiding a window from screen capture
        is a Win32 call here, so on macOS and Linux it could never be proven
        invisible -- and macOS would abort the process outright, because AppKit
        only allows windows on the main thread and Tk runs on a worker here.
        """
        if sys.platform != "win32" or tk is None:
            self._usable = False
            self._reason = MARKER_UNAVAILABLE_OFF_WINDOWS
            self._ready.set()
            return False
        self._thread = threading.Thread(target=self._run, args=(verify_with,),
                                        daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self._usable

    def _run(self, verify_with) -> None:
        try:
            root = tk.Tk()
            root.withdraw()
            # Tk records the first root created in the process as the module
            # global tkinter._default_root. Ours is created on this worker
            # thread, so leaving it there hands the MAIN thread a reference to
            # an interpreter it does not own -- and the main thread is where
            # interpreter finalisation runs at exit, which aborts the process
            # with "Tcl_AsyncDelete: async handler deleted by the wrong thread".
            # Every widget in this module passes its master explicitly, so the
            # default root is never needed; dropping the global is what keeps
            # this interpreter reachable only from the thread that owns it.
            if getattr(tk, "_default_root", None) is root:
                tk._default_root = None
            self._root = root
            overlay = CursorOverlay(root, self._screen_w, self._screen_h)
            if overlay.capture_safe and verify_with is not None:
                overlay.capture_safe = verify_capture_exclusion(
                    overlay, verify_with
                )
                if not overlay.capture_safe and overlay.fallback_reason is None:
                    overlay.fallback_reason = (
                        "the marker appeared in a test capture"
                    )
            overlay.hide()
            self._overlay = overlay
            self._usable = overlay.capture_safe
            self._reason = overlay.fallback_reason

            # The badge rides on the marker's verdict rather than being proven
            # separately: it uses the same exclusion API in the same process, so
            # if the marker could not be hidden from capture the badge cannot be
            # either -- and an unexcluded badge would put a caption describing
            # Claude's own actions into every screenshot Claude reads.
            if self._usable:
                try:
                    badge = StatusBadge(root, self._screen_w, self._screen_h)
                    if badge.capture_safe:
                        self._badge = badge
                    else:
                        badge.destroy_overlay()
                except Exception:
                    self._badge = None  # a viewing aid never fails a tool call
        except Exception as exc:
            self._usable = False
            self._reason = f"{type(exc).__name__}: {exc}"
            self._ready.set()
            return

        self._ready.set()
        self._pump()
        try:
            self._root.mainloop()
        except Exception:
            pass

    def _pump(self) -> None:
        while True:
            try:
                command, args, done = self._commands.get_nowait()
            except queue.Empty:
                break

            if command == "glide" and self._overlay is not None:
                # glide_to signals completion itself when the animation ends.
                self._overlay.glide_to(
                    args[0], args[1], on_done=(done.set if done else None)
                )
                continue
            if command == "hide" and self._overlay is not None:
                self._overlay.hide()
            elif command == "status" and self._badge is not None:
                self._badge.set_state(args[0], args[1])
            elif command == "stop":
                # Every reference to a Tk object has to be dropped here, on the
                # thread that owns the interpreter. destroy() alone is not
                # enough: the Python wrappers survive it, and whichever thread
                # later collects them runs Tkinter teardown there. Held on the
                # service, they outlive the Tk thread and are collected on the
                # main one at process exit, which aborts with
                # "Tcl_AsyncDelete: async handler deleted by the wrong thread"
                # -- and an abort replaces the exit code, so a harness that
                # passed every check still reports failure.
                self._usable = False
                self._stopping = True
                if self._overlay is not None:
                    self._overlay.destroy_overlay()
                    self._overlay = None
                if self._badge is not None:
                    self._badge.destroy_overlay()
                    self._badge = None
                root, self._root = self._root, None
                if root is not None:
                    # Both, here, on the thread that owns the interpreter.
                    # quit() alone leaves the interpreter alive to be finalised
                    # by whichever thread happens to collect it later, which is
                    # the Tcl_AsyncDelete abort; deferring destroy() to after
                    # mainloop in _run reintroduced it in the modes that also
                    # spawn a subprocess.
                    root.quit()
                    try:
                        root.destroy()
                    except Exception:
                        pass
                if done is not None:
                    done.set()
                # Nothing below may run: the widgets are gone, so the idle
                # watchdog and the reschedule would both touch dead objects.
                return
            if done is not None:
                done.set()

        # The two cues answer different questions and so keep different clocks.
        #
        # The marker points at one click and is stale seconds later, so it goes
        # early. It is otherwise only ever hidden by a capture, which left an
        # orange ring on the desktop after any run that ended without one.
        #
        # The badge answers "still on this task?", which stays true across the
        # long gaps where Claude is thinking or busy elsewhere. Retiring it on
        # the marker's clock made it blink out mid-task, and a missing badge
        # reads as "finished".
        now = time.monotonic()
        if (self._overlay is not None and self._overlay.visible
                and run_looks_over(self._last_status, now, MARKER_IDLE_SECONDS)):
            self._overlay.hide()
        if (self._badge is not None and self._badge.state != "hidden"
                and run_looks_over(self._last_status, now, STATUS_IDLE_SECONDS)):
            self._badge.hide()

        if self._root is not None and not self._stopping:
            # Every command waits up to one poll interval before it is even
            # seen, and glide_to blocks a tool call on that. 5 ms of polling on
            # an otherwise idle Tk thread costs nothing measurable and takes the
            # average dead time from ~10 ms to ~2.5 ms.
            self._root.after(PUMP_INTERVAL_MS, self._pump)

    def glide_to(self, x: int, y: int, timeout: float = 3.0) -> None:
        """Move the marker and wait for it to arrive.

        Blocking is deliberate: the click must not fire while the marker is
        still travelling, or it shows the wrong place. The wait is bounded so a
        wedged Tk thread cannot stall a tool call indefinitely.
        """
        if not self._usable:
            return
        self._last_status = time.monotonic()
        done = threading.Event()
        self._commands.put(("glide", (x, y), done))
        done.wait(timeout)

    def hide(self) -> None:
        if self._usable:
            self._commands.put(("hide", (), None))

    # ------------------------------------------------------------ status badge

    def _status(self, state: str, label: str) -> None:
        """Post a badge state. Never blocks: the user's read-out of what is
        happening must not be able to slow down the thing it describes."""
        # Stamped before the badge check, because the marker retires on this
        # clock too and must still do so when there is no badge to drive.
        self._last_status = time.monotonic()
        if self._badge is None:
            return
        self._commands.put(("status", (state, label), None))

    def working(self, label: str = "") -> None:
        """An action is executing right now."""
        self._status("acting", label)

    def thinking(self, label: str = "") -> None:
        """No action in flight; the model is presumably deciding the next one."""
        self._status("thinking", label or "thinking...")

    def idle(self) -> None:
        """Clear both cues now: the task is over and we were told so.

        This is the only signal that is actually knowledge rather than
        inference. Everything else in this file is guessing from silence.
        """
        self._last_status = 0.0
        if self._badge is not None:
            self._commands.put(("status", ("hidden", ""), None))
        self._commands.put(("hide", (), None))

    def stop(self) -> None:
        """Ask the Tk thread to tear the overlays down and end.

        Deliberately does NOT join. Blocking the caller here while the Tk
        thread dismantles its own interpreter reliably produced a
        Tcl_AsyncDelete abort at exit; the thread is a daemon and its teardown
        is self-contained, so posting the command and returning is both safe
        and what the measured-clean path does.
        """
        if self._thread is None:
            return
        self._commands.put(("stop", (), None))
        self._thread = None


#: The marker contributes on the order of fifty accent pixels. A desktop with
#: warm colours behind it contributes a handful. This sits well clear of both.
MARKER_PIXEL_FLOOR = 15


def set_capture_affinity(win, excluded: bool) -> bool:
    """Turn capture exclusion on or off for a window."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        return bool(user32.SetWindowDisplayAffinity(
            wintypes.HWND(toplevel_hwnd(win)),
            _WDA_EXCLUDEFROMCAPTURE if excluded else 0,
        ))
    except Exception:
        return False


def exclusion_confirmed(with_exclusion: int, without_exclusion: int) -> bool:
    """Did turning exclusion off make the marker appear?

    Kept separate from the capture machinery so the decision itself is testable
    without a display.
    """
    return without_exclusion - with_exclusion >= MARKER_PIXEL_FLOOR


def _accent_pixels_near(screen_obj, x: int, y: int) -> int:
    from PIL import Image

    frame = screen_obj.capture()
    image = Image.open(io.BytesIO(frame.data)).convert("RGB")
    mx, my = screen_obj.to_model(x, y)
    box = (
        max(mx - SIZE, 0), max(my - SIZE, 0),
        min(mx + SIZE, image.width), min(my + SIZE, image.height),
    )
    if box[0] >= box[2] or box[1] >= box[3]:
        return 0
    ar, ag, ab = ACCENT_RGB
    region = image.crop(box)
    data = (region.get_flattened_data() if hasattr(region, "get_flattened_data")
            else region.getdata())
    return sum(1 for pr, pg, pb in data
               if abs(pr - ar) < 40 and abs(pg - ag) < 40 and abs(pb - ab) < 40)


def verify_capture_exclusion(overlay: CursorOverlay, screen_obj) -> bool:
    """Prove the marker really is invisible to screen capture.

    Silent failure here would put a phantom cursor into every screenshot the
    model sees, so this is measured rather than assumed.

    The comparison matters. Asking "are there any accent pixels?" cannot tell
    exclusion apart from two other states: a desktop with warm colours behind
    the marker reads as a failure, and a marker that never rendered at all
    reads as a success. Capturing once with exclusion and once without isolates
    the marker's own pixels from whatever is behind it, and a marker that is
    not drawing shows no difference either way — correctly reported as unusable.

    Returns True only when disabling exclusion visibly adds the marker.
    """
    try:
        x = screen_obj.native_width // 2
        y = screen_obj.native_height // 2
        overlay.show(x, y)
        overlay._win.update()

        with_exclusion = _accent_pixels_near(screen_obj, x, y)

        set_capture_affinity(overlay._win, False)
        overlay._win.update()
        without_exclusion = _accent_pixels_near(screen_obj, x, y)

        set_capture_affinity(overlay._win, True)
        overlay.hide()
        return exclusion_confirmed(with_exclusion, without_exclusion)
    except Exception:
        # Could not prove it either way; assume the marker is unsafe to show.
        return False
