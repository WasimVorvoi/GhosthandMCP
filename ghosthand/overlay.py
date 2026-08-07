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
import queue
import threading
import tkinter as tk

ACCENT_RGB = (217, 119, 87)  # #D97757
ACCENT_HEX = "#D97757"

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
        self._root = None

    @property
    def usable(self) -> bool:
        return self._usable

    @property
    def reason(self) -> str | None:
        return self._reason

    def start(self, verify_with=None, timeout: float = 15.0) -> bool:
        """Bring the marker up. `verify_with` is a Screen used to prove that
        capture exclusion actually works; without proof the marker stays off."""
        self._thread = threading.Thread(target=self._run, args=(verify_with,),
                                        daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self._usable

    def _run(self, verify_with) -> None:
        try:
            root = tk.Tk()
            root.withdraw()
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
            elif command == "stop":
                if self._overlay is not None:
                    self._overlay.destroy_overlay()
                if self._root is not None:
                    self._root.quit()
            if done is not None:
                done.set()

        if self._root is not None:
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
        done = threading.Event()
        self._commands.put(("glide", (x, y), done))
        done.wait(timeout)

    def hide(self) -> None:
        if self._usable:
            self._commands.put(("hide", (), None))

    def stop(self) -> None:
        if self._thread is not None:
            self._commands.put(("stop", (), None))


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
