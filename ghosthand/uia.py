"""UI Automation access: the only module in this server that touches COM.

Ghosthand's default way of finding a control used to be to photograph the screen
and have the model read pixels. That costs ~1500 tokens, a full round trip, and
a guess at a coordinate. UI Automation answers the same question from the
application's own accessibility tree in about a tenth of a second, as text.

Three things about this module are structural rather than incidental:

**It runs on its own thread.** UIA COM objects are apartment-bound, and this
process has already lost several rounds to a threading bug that only reproduced
at shutdown (`Tcl_AsyncDelete`). The overlay solved the same problem with a
dedicated thread and a request queue, and that shape is reused here rather than
a second one invented. Every public method is safe to call from the MCP thread
and blocks with a bounded wait, so a wedged provider cannot stall a tool call.

**No COM object ever escapes.** Callers receive `elements.Element`, a frozen
dataclass of plain values. Live element references are retained *inside* the
thread, keyed by RuntimeId, so `set_value` can operate a control without ever
handing a COM pointer to code running somewhere else.

**Coordinates leave here as physical pixels.** `Screen.to_model` remains the
only place scale arithmetic happens; UIA reports physical pixels natively
(verified against `GetWindowRect`, which it matches exactly), so this module
simply does not convert.

Nothing here raises into a tool call. A perception aid that can fail the action
it was describing is worse than no perception aid, so every entry point reports
trouble through its return value and the server falls back to a screenshot.
"""

from __future__ import annotations

import ctypes
import queue
import sys
import threading
import time

from ghosthand.elements import Element, pick_value

#: Upper bounds on a single scan. A pathological tree -- a huge virtualised
#: list, a page that keeps growing while it is read -- must not turn a tool call
#: into a hang. Whichever limit is hit first stops the walk, and the result says
#: it was truncated rather than quietly returning a short list.
MAX_ELEMENTS = 1500
MAX_SCAN_SECONDS = 0.6

#: A whole-desktop scan is many windows, and it gets ONE budget between them
#: rather than one each. Measured here: six visible windows came to 3.5 s when
#: every window had its own 0.6 s allowance and the total was only checked
#: between windows -- which overran the request timeout, so the caller received
#: nothing at all. Partial results are worth a great deal and no results are
#: worth nothing, so the deadline is now shared and enforced inside the walk.
MAX_DESKTOP_SECONDS = 2.0

#: How long a caller on the MCP thread waits for the UIA thread. This must stay
#: comfortably above MAX_DESKTOP_SECONDS: if the wait can expire before the
#: budget does, a slow scan is thrown away instead of returned truncated, which
#: is precisely the failure the budget exists to prevent.
REQUEST_TIMEOUT = 6.0

#: How long to wait for the thread to finish initialising COM before deciding
#: UIA is unavailable. Loading and generating the typelib on first run is slow.
START_TIMEOUT = 25.0


#: UI Automation is a Windows API. On macOS and Linux this module still
#: imports, so the server can start, but none of the Win32 setup below runs
#: and UiaService reports itself unavailable with a reason the model can act on.
_WINDOWS = sys.platform == "win32"

if _WINDOWS:
    import ctypes.wintypes

    _user32 = ctypes.windll.user32
    _user32.GetForegroundWindow.restype = ctypes.wintypes.HWND
    _user32.IsWindowVisible.argtypes = [ctypes.wintypes.HWND]
    _user32.GetWindowTextLengthW.argtypes = [ctypes.wintypes.HWND]
    _user32.GetWindowTextW.argtypes = [ctypes.wintypes.HWND, ctypes.c_wchar_p,
                                       ctypes.c_int]
    _user32.GetWindowRect.argtypes = [ctypes.wintypes.HWND,
                                      ctypes.POINTER(ctypes.wintypes.RECT)]

    _WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.HWND,
                                      ctypes.wintypes.LPARAM)
    _user32.EnumWindows.argtypes = [_WNDENUMPROC, ctypes.wintypes.LPARAM]

#: A UWP application that is not running still owns a top-level window; Windows
#: hides it by "cloaking" rather than by making it invisible, so IsWindowVisible
#: reports True for a window that is not on screen at all.
_DWMWA_CLOAKED = 14


def _window_title(hwnd) -> str:
    length = _user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def foreground_window() -> tuple[int, str]:
    """(hwnd, title) of the window with focus. Needs no COM, so no round trip."""
    if not _WINDOWS:
        return 0, ""
    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return 0, ""
        return int(hwnd), _window_title(hwnd)
    except Exception:
        return 0, ""


def _is_cloaked(hwnd) -> bool:
    value = ctypes.c_int(0)
    try:
        result = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.wintypes.HWND(hwnd), _DWMWA_CLOAKED,
            ctypes.byref(value), ctypes.sizeof(value))
        return result == 0 and value.value != 0
    except Exception:
        return False


def top_level_windows() -> list[tuple[int, str]]:
    """Visible, titled, on-screen top-level windows -- without touching COM.

    This exists because asking UI Automation to enumerate the desktop's children
    is astonishingly expensive: the desktop owns every top-level window in the
    session, including hundreds that are hidden, and reading one property off
    each is a blocking cross-process call into its owning process. Measured
    here, that enumeration cost **3.9 seconds** while scanning the six windows
    that actually mattered cost 384 ms.

    EnumWindows answers the same question locally, in about a millisecond.
    """
    found: list[tuple[int, str]] = []
    if not _WINDOWS:
        return found

    def visit(hwnd, _lparam):
        try:
            if not _user32.IsWindowVisible(hwnd):
                return True
            title = _window_title(hwnd)
            if not title:
                return True
            rect = ctypes.wintypes.RECT()
            _user32.GetWindowRect(hwnd, ctypes.byref(rect))
            if rect.right - rect.left < 8 or rect.bottom - rect.top < 8:
                return True
            if _is_cloaked(hwnd):
                return True
            found.append((int(hwnd), title))
        except Exception:
            pass  # one awkward window must not end the enumeration
        return True

    try:
        _user32.EnumWindows(_WNDENUMPROC(visit), 0)
    except Exception:
        return []
    return found


def _usable_rect(box, window_box) -> bool:
    """Can a click derived from this rectangle be trusted?

    Rejects empty rectangles, and rectangles that share no area at all with the
    window they were read from. The window itself is always allowed through.
    """
    left, top, right, bottom = box
    if right <= left or bottom <= top:
        return False
    if window_box is None:
        return True
    wl, wt, wr, wb = window_box
    if (left, top, right, bottom) == window_box:
        return True
    return not (right <= wl or left >= wr or bottom <= wt or top >= wb)


class _Request:
    __slots__ = ("fn", "reply")

    def __init__(self, fn) -> None:
        self.fn = fn
        self.reply: queue.Queue = queue.Queue(maxsize=1)


#: What find, read and set_value say on macOS and Linux. Apple's Accessibility
#: API and Linux's AT-SPI could answer the same questions; neither is wired up.
UNAVAILABLE_OFF_WINDOWS = (
    "find, read and set_value use Windows UI Automation, which is not "
    "available on this platform yet. Use screenshot to see the screen and "
    "click by coordinates."
)


class UiaService:
    """Owns the UI Automation client on a thread, and answers questions on it."""

    def __init__(self) -> None:
        self._requests: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._available = False
        self._why_unavailable = "UI Automation has not been started."
        self._stopping = False

        # Touched only on the UIA thread.
        self._uia = None
        self._mod = None
        self._cache_request = None
        self._control_types: dict[int, str] = {}
        self._live: dict[tuple, object] = {}

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        if not _WINDOWS:
            self._available = False
            self._why_unavailable = UNAVAILABLE_OFF_WINDOWS
            self._ready.set()
            return
        self._thread = threading.Thread(
            target=self._run, name="ghosthand-uia", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=START_TIMEOUT)

    def stop(self) -> None:
        """Ask the thread to exit. Deliberately does not join it.

        `CursorOverlayService.stop()` learned this the hard way: blocking the
        caller while a worker dismantles an interpreter it owns reproduced a
        shutdown abort every time, and an abort replaces the process exit code.
        Posting the command and returning is the measured-clean path.
        """
        self._stopping = True
        self._requests.put(None)

    @property
    def available(self) -> bool:
        return self._available

    @property
    def unavailable_reason(self) -> str:
        return self._why_unavailable

    # -- the thread --------------------------------------------------------

    def _run(self) -> None:
        try:
            self._init_com()
            self._available = True
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            self._available = False
            self._why_unavailable = (
                f"UI Automation is unavailable ({type(exc).__name__}: {exc}). "
                f"Use screenshot to see the screen instead."
            )
        finally:
            self._ready.set()

        while True:
            request = self._requests.get()
            if request is None:
                break
            try:
                result = request.fn()
                request.reply.put((True, result))
            except Exception as exc:  # noqa: BLE001
                request.reply.put((False, exc))

        self._live.clear()
        self._uia = None
        self._cache_request = None

    def _init_com(self) -> None:
        import sys

        # COINIT_MULTITHREADED. Must be set before comtypes is first imported.
        # A worker thread with no message pump cannot safely host an STA: a
        # cross-apartment call into it would wait for a pump that never runs.
        if "comtypes" not in sys.modules:
            sys.coinit_flags = 0

        import comtypes.client

        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as UIA

        self._mod = UIA
        self._uia = comtypes.client.CreateObject(
            UIA.CUIAutomation, interface=UIA.IUIAutomation)
        self._control_types = {
            v: k[4:-13] for k, v in vars(UIA).items()
            if k.startswith("UIA_") and k.endswith("ControlTypeId")
        }
        self._cache_request = self._build_cache_request()

    def _build_cache_request(self):
        """One cross-process call should fetch everything an Element needs.

        Reading properties one at a time off a live element is a COM call per
        property per element; on a 200-element window that is thousands of
        round trips into another process. A cache request pulls the whole
        subtree in a single call, which is the difference between this layer
        being cheaper than a screenshot and being slower than one.
        """
        UIA = self._mod
        request = self._uia.CreateCacheRequest()
        for prop in (
            UIA.UIA_NamePropertyId,
            UIA.UIA_ControlTypePropertyId,
            UIA.UIA_AutomationIdPropertyId,
            UIA.UIA_IsEnabledPropertyId,
            UIA.UIA_BoundingRectanglePropertyId,
            UIA.UIA_RuntimeIdPropertyId,
            UIA.UIA_IsOffscreenPropertyId,
            UIA.UIA_ValueValuePropertyId,
            UIA.UIA_ToggleToggleStatePropertyId,
            UIA.UIA_RangeValueValuePropertyId,
            UIA.UIA_SelectionItemIsSelectedPropertyId,
            UIA.UIA_IsInvokePatternAvailablePropertyId,
            UIA.UIA_IsTogglePatternAvailablePropertyId,
            UIA.UIA_IsValuePatternAvailablePropertyId,
            UIA.UIA_IsSelectionItemPatternAvailablePropertyId,
            UIA.UIA_IsExpandCollapsePatternAvailablePropertyId,
            UIA.UIA_IsRangeValuePatternAvailablePropertyId,
        ):
            request.AddProperty(prop)
        request.TreeScope = UIA.TreeScope_Subtree
        return request

    # -- dispatch ----------------------------------------------------------

    def _call(self, fn, default):
        """Run fn on the UIA thread, returning `default` if anything goes wrong."""
        if not self._available or self._stopping:
            return default
        request = _Request(fn)
        try:
            self._requests.put(request)
            ok, payload = request.reply.get(timeout=REQUEST_TIMEOUT)
        except queue.Empty:
            return default
        except Exception:
            return default
        return payload if ok else default

    # -- reading -----------------------------------------------------------

    def _pattern_names(self, element) -> frozenset[str]:
        UIA = self._mod
        pairs = (
            ("Invoke", UIA.UIA_IsInvokePatternAvailablePropertyId),
            ("Toggle", UIA.UIA_IsTogglePatternAvailablePropertyId),
            ("Value", UIA.UIA_IsValuePatternAvailablePropertyId),
            ("Selection", UIA.UIA_IsSelectionItemPatternAvailablePropertyId),
            ("Expand", UIA.UIA_IsExpandCollapsePatternAvailablePropertyId),
            ("RangeValue", UIA.UIA_IsRangeValuePatternAvailablePropertyId),
        )
        found = []
        for label, prop in pairs:
            try:
                if element.GetCachedPropertyValue(prop):
                    found.append(label)
            except Exception:
                pass
        return frozenset(found)

    def _value_of(self, element, patterns: frozenset[str]) -> str:
        """Whichever of the value-bearing properties this control populates.

        Gated on the pattern actually being supported. An element that does not
        implement RangeValue still answers its RangeValue property -- with a
        default of 0.0 -- so reading these unconditionally labelled every
        hyperlink and button on the desktop as `= '0'`.
        """
        UIA = self._mod
        candidates = (
            ("Value", UIA.UIA_ValueValuePropertyId, str),
            ("RangeValue", UIA.UIA_RangeValueValuePropertyId,
             lambda v: f"{float(v):g}"),
            ("Toggle", UIA.UIA_ToggleToggleStatePropertyId,
             lambda v: ("off", "on", "mixed")[int(v)] if int(v) < 3 else "?"),
            ("Selection", UIA.UIA_SelectionItemIsSelectedPropertyId,
             lambda v: "selected" if v else ""),
        )
        readings: dict[str, str] = {}
        for pattern, prop, render in candidates:
            if pattern not in patterns:
                continue  # do not even pay for a property that cannot apply
            try:
                raw = element.GetCachedPropertyValue(prop)
            except Exception:
                continue
            if raw is None or raw == "":
                continue
            try:
                readings[pattern] = render(raw)
            except (TypeError, ValueError):
                continue
        return pick_value(patterns, readings)

    def _bounding_box(self, node):
        """Cached screen rectangle of one node, or None if it has none."""
        try:
            rect = node.GetCachedPropertyValue(
                self._mod.UIA_BoundingRectanglePropertyId)
            return (int(rect[0]), int(rect[1]),
                    int(rect[0]) + int(rect[2]), int(rect[1]) + int(rect[3]))
        except Exception:
            return None

    def _to_element(self, node, parent_name: str, depth: int,
                    hwnd: int) -> Element | None:
        UIA = self._mod
        try:
            raw_id = node.GetCachedPropertyValue(UIA.UIA_RuntimeIdPropertyId)
            runtime_id = tuple(int(v) for v in raw_id) if raw_id else ()
        except Exception:
            runtime_id = ()
        if not runtime_id:
            return None

        def prop(pid, default=""):
            try:
                v = node.GetCachedPropertyValue(pid)
                return default if v is None else v
            except Exception:
                return default

        try:
            rect = node.GetCachedPropertyValue(
                UIA.UIA_BoundingRectanglePropertyId)
            bbox = (int(rect[0]), int(rect[1]),
                    int(rect[0]) + int(rect[2]), int(rect[1]) + int(rect[3]))
        except Exception:
            bbox = (0, 0, 0, 0)

        control_type = self._control_types.get(
            int(prop(UIA.UIA_ControlTypePropertyId, 0) or 0), "Unknown")
        patterns = self._pattern_names(node)

        return Element(
            runtime_id=runtime_id,
            name=str(prop(UIA.UIA_NamePropertyId) or ""),
            control_type=control_type,
            automation_id=str(prop(UIA.UIA_AutomationIdPropertyId) or ""),
            value=self._value_of(node, patterns),
            enabled=bool(prop(UIA.UIA_IsEnabledPropertyId, True)),
            bbox=bbox,
            patterns=patterns,
            parent_name=parent_name,
            depth=depth,
            hwnd=hwnd,
        )

    def _scan_element(self, root, hwnd: int, deadline: float,
                      budget: int = MAX_ELEMENTS):
        """Walk one cached subtree into Elements. Runs on the UIA thread.

        `deadline` is absolute and may be shared with other windows, so this
        stops when the *whole* operation has run out of time rather than when
        its own share has.
        """
        started = time.perf_counter()
        try:
            cached = root.BuildUpdatedCache(self._cache_request)
        except Exception:
            cached = root

        # An element whose rectangle falls entirely outside the window that owns
        # it has reported client-relative coordinates, not screen ones. This is
        # not hypothetical: the ComboBox provider's inner Text element reports
        # (3, 3, 176, 30) for a window at (120, 120), and clicking its centre
        # aims at the top-left of the screen -- which is also where pyautogui's
        # failsafe lives. Such elements are dropped rather than handed out.
        window_box = self._bounding_box(cached)

        out: list[Element] = []
        truncated = False
        stack = [(cached, "", 0)]
        while stack:
            if len(out) >= budget or time.perf_counter() > deadline:
                truncated = True
                break
            node, parent_name, depth = stack.pop()
            element = self._to_element(node, parent_name, depth, hwnd)
            if element is not None and not _usable_rect(element.bbox, window_box):
                element = None
            if element is not None:
                out.append(element)
                self._live[element.runtime_id] = node
                own_name = element.name or parent_name
            else:
                own_name = parent_name
            try:
                children = node.GetCachedChildren()
            except Exception:
                children = None
            if not children:
                continue
            kids = []
            for index in range(children.Length):
                try:
                    kids.append((children.GetElement(index), own_name, depth + 1))
                except Exception:
                    break
            stack.extend(reversed(kids))

        return out, truncated, (time.perf_counter() - started) * 1000.0

    # -- public API --------------------------------------------------------

    def scan_window(self, hwnd: int):
        """Every element under one top-level window.

        Returns (elements, truncated, elapsed_ms); an empty list means the
        window could not be read, which is a normal outcome -- Tk applications
        expose nothing at all -- and the caller falls back to a screenshot.
        """
        def work():
            self._live.clear()
            root = self._uia.ElementFromHandle(
                ctypes.wintypes.HWND(hwnd))
            if root is None:
                return [], False, 0.0
            return self._scan_element(
                root, hwnd, time.perf_counter() + MAX_SCAN_SECONDS)

        return self._call(work, ([], False, 0.0))

    def scan_desktop(self):
        """Every element under every visible top-level window."""
        windows = top_level_windows()

        def work():
            self._live.clear()
            out: list[Element] = []
            truncated = False
            started = time.perf_counter()
            deadline = started + MAX_DESKTOP_SECONDS
            for hwnd, _title in windows:
                if time.perf_counter() > deadline or len(out) >= MAX_ELEMENTS:
                    truncated = True
                    break
                try:
                    root = self._uia.ElementFromHandle(ctypes.wintypes.HWND(hwnd))
                except Exception:
                    continue
                if root is None:
                    continue
                part, part_truncated, _ = self._scan_element(
                    root, hwnd, deadline, MAX_ELEMENTS - len(out))
                out.extend(part)
                truncated = truncated or part_truncated
            return out, truncated, (time.perf_counter() - started) * 1000.0

        return self._call(work, ([], False, 0.0))

    def set_value(self, runtime_id: tuple, value: str) -> tuple[bool, str]:
        """Operate a control through its pattern. The one non-click action.

        Reserved for controls where clicking is genuinely impractical -- picking
        an item in a combo box, driving a slider to an exact number. Everything
        else goes through the real mouse, because a run the user cannot see
        happening is the thing this server is built not to do.
        """
        def work():
            UIA = self._mod
            node = self._live.get(tuple(runtime_id))
            if node is None:
                return False, "That element is no longer available; call find again."

            # A drop-down is driven by selecting one of its items, and that has
            # to be tried BEFORE Value even though Value looks like it works.
            # Writing Value on a CBS_DROPDOWNLIST combo succeeds and updates the
            # text UI Automation reports, while leaving the actual selection
            # untouched -- so the application is never notified and a read-back
            # happily confirms a change that did not happen. This is the one
            # ordering in this function that is not a matter of taste.
            try:
                has_expand = bool(node.GetCurrentPattern(
                    UIA.UIA_ExpandCollapsePatternId))
            except Exception:
                has_expand = False
            if has_expand:
                chosen = self._select_child_item(node, value)
                if chosen is not None:
                    return chosen

            # Value: the only pattern that takes an arbitrary string.
            try:
                pattern = node.GetCurrentPattern(UIA.UIA_ValuePatternId)
                if pattern:
                    vp = pattern.QueryInterface(UIA.IUIAutomationValuePattern)
                    if not vp.CurrentIsReadOnly:
                        vp.SetValue(value)
                        return True, f"set to {value!r}"
            except Exception:
                pass

            try:
                pattern = node.GetCurrentPattern(UIA.UIA_RangeValuePatternId)
                if pattern:
                    rp = pattern.QueryInterface(UIA.IUIAutomationRangeValuePattern)
                    rp.SetValue(float(value))
                    return True, f"set to {value}"
            except (ValueError, TypeError):
                return False, f"{value!r} is not a number, and this is a slider."
            except Exception:
                pass

            try:
                pattern = node.GetCurrentPattern(UIA.UIA_SelectionItemPatternId)
                if pattern:
                    pattern.QueryInterface(
                        UIA.IUIAutomationSelectionItemPattern).Select()
                    return True, "selected"
            except Exception:
                pass

            if not has_expand:
                chosen = self._select_child_item(node, value)
                if chosen is not None:
                    return chosen

            try:
                pattern = node.GetCurrentPattern(UIA.UIA_TogglePatternId)
                if pattern:
                    tp = pattern.QueryInterface(UIA.IUIAutomationTogglePattern)
                    wanted = str(value).strip().lower() in ("on", "true", "1",
                                                            "yes", "checked")
                    for _ in range(3):
                        if bool(tp.CurrentToggleState) == wanted:
                            break
                        tp.Toggle()
                    return True, f"toggled {'on' if wanted else 'off'}"
            except Exception:
                pass

            return False, ("This control does not expose a settable value. "
                           "Click it instead.")

        return self._call(work, (False, "UI Automation did not respond."))

    def open_list(self, runtime_id: tuple, value: str):
        """Expand a drop-down and report where the named option is on screen.

        Returns (bbox, error). The list is left open, because the caller is
        about to click the option with the real mouse.

        Clicking rather than selecting is not ceremony. Selecting through UI
        Automation ends up calling CB_SETCURSEL, and Windows documents that
        message as *not* notifying the parent window -- so the control changes,
        the value reads back correctly, and the application is never told. That
        is the "reported success, nothing happened" failure this server already
        guards against for UIPI, arriving by a different route. A real click on
        the option notifies exactly as a person would, and the user sees it.
        """
        def work():
            UIA = self._mod
            node = self._live.get(tuple(runtime_id))
            if node is None:
                return None, "That element is no longer available; call find again."
            try:
                pattern = node.GetCurrentPattern(UIA.UIA_ExpandCollapsePatternId)
                if pattern:
                    pattern.QueryInterface(
                        UIA.IUIAutomationExpandCollapsePattern).Expand()
                    time.sleep(0.15)
            except Exception:
                pass

            try:
                condition = self._uia.CreatePropertyCondition(
                    UIA.UIA_ControlTypePropertyId, UIA.UIA_ListItemControlTypeId)
                items = node.FindAll(UIA.TreeScope_Subtree, condition)
            except Exception:
                items = None

            wanted = str(value).strip().lower()
            names = []
            for index in range(items.Length if items else 0):
                try:
                    item = items.GetElement(index)
                    name = item.CurrentName or ""
                except Exception:
                    continue
                names.append(name)
                if name.strip().lower() == wanted:
                    rect = item.CurrentBoundingRectangle
                    return (int(rect.left), int(rect.top),
                            int(rect.right), int(rect.bottom)), ""

            listed = ", ".join(repr(n) for n in names[:8] if n)
            return None, (f"No option named {value!r}."
                          + (f" Available: {listed}." if listed else ""))

        return self._call(work, (None, "UI Automation did not respond."))

    def collapse(self, runtime_id: tuple) -> None:
        """Shut a drop-down again after failing to use it."""
        def work():
            node = self._live.get(tuple(runtime_id))
            if node is None:
                return None
            try:
                pattern = node.GetCurrentPattern(
                    self._mod.UIA_ExpandCollapsePatternId)
                if pattern:
                    pattern.QueryInterface(
                        self._mod.IUIAutomationExpandCollapsePattern).Collapse()
            except Exception:
                pass
            return None

        self._call(work, None)

    def _select_child_item(self, node, value: str):
        """Pick a named item out of a list-like control. Runs on the UIA thread.

        Expands first when the control supports it, because a drop-down's items
        frequently do not exist in the tree until it has been opened, and
        collapses again afterwards so the interface is left as it was found.
        """
        UIA = self._mod
        expander = None
        try:
            pattern = node.GetCurrentPattern(UIA.UIA_ExpandCollapsePatternId)
            if pattern:
                expander = pattern.QueryInterface(
                    UIA.IUIAutomationExpandCollapsePattern)
                expander.Expand()
                time.sleep(0.08)
        except Exception:
            expander = None

        try:
            condition = self._uia.CreatePropertyCondition(
                UIA.UIA_ControlTypePropertyId, UIA.UIA_ListItemControlTypeId)
            items = node.FindAll(UIA.TreeScope_Subtree, condition)
        except Exception:
            items = None

        wanted = str(value).strip().lower()
        try:
            for index in range(items.Length if items else 0):
                item = items.GetElement(index)
                try:
                    if (item.CurrentName or "").strip().lower() != wanted:
                        continue
                    pattern = item.GetCurrentPattern(
                        UIA.UIA_SelectionItemPatternId)
                    if not pattern:
                        continue
                    pattern.QueryInterface(
                        UIA.IUIAutomationSelectionItemPattern).Select()
                    return True, f"selected {value!r}"
                except Exception:
                    continue
        finally:
            if expander is not None:
                try:
                    expander.Collapse()
                except Exception:
                    pass

        if items is not None and items.Length:
            names = []
            for index in range(min(items.Length, 8)):
                try:
                    names.append(items.GetElement(index).CurrentName)
                except Exception:
                    pass
            return False, (f"No option named {value!r}. Available: "
                           f"{', '.join(repr(n) for n in names if n)}.")
        return None

    def read(self, runtime_id: tuple) -> Element | None:
        """Re-read one element live, for verifying a set_value."""
        def work():
            node = self._live.get(tuple(runtime_id))
            if node is None:
                return None
            try:
                refreshed = node.BuildUpdatedCache(self._cache_request)
            except Exception:
                refreshed = node
            return self._to_element(refreshed, "", 0,
                                    0)

        return self._call(work, None)
