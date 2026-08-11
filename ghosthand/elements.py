"""Handles, ranking and snapshot diffing for the UI Automation layer.

Everything here is pure: it takes `Element` values in and returns values out,
touches no COM, opens no window and reads no screen. That is deliberate. The
interesting failures in a perception layer are all decisions -- which of nine
controls called "Icon" did the model mean, is a handle from four calls ago still
the same button, did the screen actually change -- and a decision can only be
tested cheaply if it is separated from the thing that observed it.

The one rule this module must not break: **coordinates in an Element are
physical screen pixels and stay that way.** Scale arithmetic belongs to
Screen.to_model and Screen.to_screen and nowhere else, so anything here that
needs model coordinates takes a converter from the caller.
"""

from __future__ import annotations

import dataclasses
import itertools

#: Patterns that mean a control can actually be operated rather than merely
#: read. Used to rank a button above the label sitting next to it, which matters
#: because a label very often carries the better-matching name.
ACTIONABLE = frozenset({"Invoke", "Toggle", "Value", "Selection",
                        "Expand", "RangeValue"})

#: Handles are minted per find and never expire on their own, so the registry
#: needs a ceiling or a long session grows one entry per element ever seen.
#: Oldest are dropped first; a dropped handle fails resolution loudly, which is
#: the same safe outcome as a stale one.
MAX_HANDLES = 600


@dataclasses.dataclass(frozen=True)
class Element:
    """One control, as UI Automation described it at a moment in time.

    A snapshot, not a live reference. Nothing here can be operated; acting on
    it means resolving it again through the registry, because the interface may
    have moved on since it was read.
    """

    runtime_id: tuple[int, ...]
    name: str
    control_type: str
    automation_id: str
    value: str
    enabled: bool
    #: left, top, right, bottom in PHYSICAL screen pixels.
    bbox: tuple[int, int, int, int]
    patterns: frozenset[str]
    parent_name: str
    depth: int
    #: Top-level window this element was found under.
    hwnd: int = 0

    @property
    def actionable(self) -> bool:
        return bool(self.patterns & ACTIONABLE)

    @property
    def area(self) -> int:
        left, top, right, bottom = self.bbox
        return max(0, right - left) * max(0, bottom - top)


def centre_of(bbox: tuple[int, int, int, int]) -> tuple[int, int]:
    """Physical centre point of a bounding rectangle."""
    left, top, right, bottom = bbox
    return (left + right) // 2, (top + bottom) // 2


#: Which value to believe when a control could answer several. Most specific
#: first: a combo box implements Value and Selection, and its text is the useful
#: answer.
VALUE_PATTERN_ORDER = ("Value", "RangeValue", "Toggle", "Selection")


def pick_value(patterns, readings: dict) -> str:
    """The control's value, from the patterns it actually implements.

    Gating on `patterns` is not a tidiness measure. UI Automation answers a
    property whether or not the control supports the pattern behind it, so an
    element that has nothing to do with sliders still reports a RangeValue of
    0.0 -- which labelled every hyperlink and button on the desktop as `= '0'`
    until this was gated.
    """
    for name in VALUE_PATTERN_ORDER:
        if name in patterns:
            text = readings.get(name, "")
            if text:
                return text
    return ""


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------

#: Field weights, highest first. An exact name beats everything because it is
#: what the user actually said; AutomationId scores well but below an exact name
#: because ids are frequently generic ('name', 'tasklink', 'img' all repeat
#: across Control Panel) and were never meant to be read by a person.
_EXACT_NAME = 100
_PREFIX_NAME = 80
_EXACT_AUTOMATION_ID = 70
_SUBSTRING_NAME = 60
_SUBSTRING_AUTOMATION_ID = 40
_SUBSTRING_VALUE = 30
_EXACT_CONTROL_TYPE = 20
_SUBSTRING_PARENT = 10

#: Enough to lift a button above a label with the same text, not enough to lift
#: a poor match above a good one.
_ACTIONABLE_BONUS = 15
_DISABLED_PENALTY = 25

#: Control types that present information or group other controls rather than
#: accept input. They are demoted because a control very often contains a Text
#: element carrying the same name and the same value -- a combo box literally
#: does -- and that inner element is the wrong thing to click. Measured on the
#: Win32 target, the combo box's inner Text even reports client-relative
#: coordinates, so picking it aimed a click at the top-left of the screen.
PRESENTATIONAL = frozenset({"Text", "Image", "Group", "Pane", "Window",
                            "TitleBar", "Separator", "Thumb"})
_PRESENTATIONAL_PENALTY = 30


def score(element: Element, query: str) -> int | None:
    """How well one element answers a query. None means no match at all.

    Deliberately additive across fields rather than first-match-wins: a control
    whose name *and* value both mention the query is a better answer than one
    where only the name does, and that is exactly the "Display scaling / 125%"
    shape this layer exists to serve.
    """
    q = query.strip().lower()
    if not q:
        return None

    name = element.name.lower()
    auto = element.automation_id.lower()
    value = element.value.lower()
    parent = element.parent_name.lower()
    ctype = element.control_type.lower()

    total = 0
    if name == q:
        total += _EXACT_NAME
    elif name.startswith(q):
        total += _PREFIX_NAME
    elif q in name:
        total += _SUBSTRING_NAME

    if auto:
        if auto == q:
            total += _EXACT_AUTOMATION_ID
        elif q in auto:
            total += _SUBSTRING_AUTOMATION_ID

    if value and q in value:
        total += _SUBSTRING_VALUE
    if ctype == q:
        total += _EXACT_CONTROL_TYPE
    if parent and q in parent:
        total += _SUBSTRING_PARENT

    if not total:
        return None

    if element.actionable:
        total += _ACTIONABLE_BONUS
    if element.control_type in PRESENTATIONAL:
        total -= _PRESENTATIONAL_PENALTY
    if not element.enabled:
        total -= _DISABLED_PENALTY
    return total


def rank(elements, query: str, limit: int = 8) -> list[tuple[Element, int]]:
    """Best matches for a query, best first.

    Ties break toward the smaller control. Two elements often carry the same
    name because one contains the other -- a list item and the text inside it,
    a pane and its label -- and the smaller of the pair is almost always the
    thing a person means by that name.
    """
    scored = []
    for element in elements:
        value = score(element, query)
        if value is not None:
            scored.append((element, value))
    scored.sort(key=lambda pair: (-pair[1], pair[0].area, pair[0].depth))
    return scored[:limit]


# ---------------------------------------------------------------------------
# Handles
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Handle:
    """What was recorded about an element when its token was minted."""

    token: str
    runtime_id: tuple[int, ...]
    hwnd: int
    name: str
    control_type: str
    automation_id: str
    parent_name: str
    bbox: tuple[int, int, int, int]


class Registry:
    """Mints short tokens for elements and resolves them again later.

    Tokens are `e1`, `e2`, ... rather than the `window:123;element:45` shape the
    original proposal suggested: the window is already recorded in the entry, so
    spelling it out again costs tokens in every single call that follows without
    telling the model anything it can act on.
    """

    def __init__(self, max_handles: int = MAX_HANDLES) -> None:
        self._handles: dict[str, Handle] = {}
        self._counter = itertools.count(1)
        self._max = max_handles

    def __len__(self) -> int:
        return len(self._handles)

    def mint(self, element: Element) -> str:
        token = f"e{next(self._counter)}"
        self._handles[token] = Handle(
            token=token,
            runtime_id=element.runtime_id,
            hwnd=element.hwnd,
            name=element.name,
            control_type=element.control_type,
            automation_id=element.automation_id,
            parent_name=element.parent_name,
            bbox=element.bbox,
        )
        while len(self._handles) > self._max:
            self._handles.pop(next(iter(self._handles)))
        return token

    def get(self, token: str) -> Handle | None:
        return self._handles.get(str(token).strip())

    def resolve(self, token: str, elements) -> tuple[Element | None, str]:
        """Find the element a token refers to, in a freshly read window.

        Three outcomes, in order of preference:

        1. RuntimeId matches -- exact, and the common case.
        2. Name, control type and parent all match -- survives a control being
           torn down and rebuilt, which happens on every navigation in a XAML
           application.
        3. Nothing matches -- and this returns an error rather than the
           coordinate that was recorded when the token was minted.

        Outcome 3 is the whole point of the class. A remembered coordinate that
        is quietly reused after the interface has moved is how a click aimed at
        one window lands in another, with the reply still reporting success.
        """
        handle = self.get(token)
        if handle is None:
            return None, (f"No element {token!r}. Handles come from find, and "
                          f"are forgotten when the server restarts. Call find "
                          f"again.")

        by_runtime = [e for e in elements if e.runtime_id == handle.runtime_id]
        if by_runtime:
            return by_runtime[0], ""

        by_identity = [
            e for e in elements
            if e.name == handle.name
            and e.control_type == handle.control_type
            and e.parent_name == handle.parent_name
        ]
        if len(by_identity) == 1:
            return by_identity[0], (f"{token} was rebuilt since you found it; "
                                    f"matched again by name.")
        if len(by_identity) > 1:
            return None, (f"{token} ({handle.name!r}) is now ambiguous - "
                          f"{len(by_identity)} controls match it. Call find "
                          f"again to pick the one you want.")

        return None, (f"{token} ({handle.name!r}) is no longer on screen. The "
                      f"interface has changed since you found it - call find "
                      f"again rather than clicking where it used to be.")


# ---------------------------------------------------------------------------
# Snapshots and diffing
# ---------------------------------------------------------------------------


def snapshot(elements) -> dict[tuple[int, ...], Element]:
    """Index a window's elements by RuntimeId, for comparing against later."""
    return {e.runtime_id: e for e in elements if e.runtime_id}


@dataclasses.dataclass(frozen=True)
class Change:
    element: Element
    field: str
    before: str
    after: str


@dataclasses.dataclass(frozen=True)
class Diff:
    changed: list[Change]
    appeared: list[Element]
    removed: list[Element]

    @property
    def is_empty(self) -> bool:
        return not (self.changed or self.appeared or self.removed)


def diff(before: dict, after: dict) -> Diff:
    """What changed between two snapshots of the same window.

    Only fields a person would notice are compared. Bounding boxes are
    deliberately excluded: a window that merely scrolls moves every rectangle
    in it, which would report a change for every element on screen and drown
    the one that actually matters.
    """
    changed: list[Change] = []
    for runtime_id, new in after.items():
        old = before.get(runtime_id)
        if old is None:
            continue
        if old.value != new.value:
            changed.append(Change(new, "value", old.value, new.value))
        if old.name != new.name:
            changed.append(Change(new, "name", old.name, new.name))
        if old.enabled != new.enabled:
            changed.append(Change(new, "enabled", str(old.enabled),
                                  str(new.enabled)))

    appeared = [e for rid, e in after.items() if rid not in before]
    removed = [e for rid, e in before.items() if rid not in after]
    return Diff(changed=changed, appeared=appeared, removed=removed)


# ---------------------------------------------------------------------------
# Caching
# ---------------------------------------------------------------------------

#: Short enough that a change the user made with their own hands cannot survive
#: unnoticed across a round trip that already costs ~5.7 s, long enough that a
#: find immediately followed by a read on the same window is free.
CACHE_TTL_SECONDS = 2.0


class WindowCache:
    """Remembers the last scan of each window for a couple of seconds.

    Takes its clock as an argument so expiry can be tested without sleeping.

    Only changes *this server* caused are tracked exactly: acting on a window
    bumps its generation and drops the entry outright. Anything else -- the user
    clicking something, an application updating itself on a timer -- is caught
    only by the TTL, which is why the TTL is short.
    """

    def __init__(self, ttl: float = CACHE_TTL_SECONDS, clock=None) -> None:
        self._ttl = ttl
        self._clock = clock
        self._entries: dict[int, tuple[float, list]] = {}

    def _now(self) -> float:
        if self._clock is not None:
            return self._clock()
        import time

        return time.monotonic()

    def get(self, hwnd: int):
        entry = self._entries.get(hwnd)
        if entry is None:
            return None
        stamped, elements = entry
        if self._now() - stamped > self._ttl:
            del self._entries[hwnd]
            return None
        return elements

    def put(self, hwnd: int, elements) -> None:
        self._entries[hwnd] = (self._now(), list(elements))

    def invalidate(self, hwnd: int | None = None) -> None:
        """Forget one window, or all of them when hwnd is None."""
        if hwnd is None:
            self._entries.clear()
        else:
            self._entries.pop(hwnd, None)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

#: Only named, actionable arrivals are worth listing by name. A dialog opening
#: adds dozens of panes and separators nobody can click.
_MAX_LISTED = 6


def render_matches(matches, to_model, registry: Registry) -> str:
    """Compact text for a find result, one line per candidate.

    Mints a handle for each match as a side effect, because a candidate the
    model cannot then act on is not worth sending.

    `to_model` converts physical pixels to the model's coordinate space; it is
    passed in rather than imported so this module never does scale arithmetic.
    """
    if not matches:
        return ""
    lines = []
    for element, _ in matches:
        token = registry.mint(element)
        x, y = to_model(*centre_of(element.bbox))
        where = f" in {element.parent_name!r}" if element.parent_name else ""
        value = f" = {element.value!r}" if element.value else ""
        state = "" if element.enabled else " [disabled]"
        lines.append(f"{token}  [{element.control_type}] {element.name!r}"
                     f"{value}{where}  ({x}, {y}){state}")
    return "\n".join(lines)


def render_diff(diff_result: Diff) -> str:
    """One or two lines describing what an action did, or "" if nothing did.

    Returning "" is meaningful: it is the signal that structured verification
    could not account for the action, and the caller should fall back to
    sending the picture.
    """
    if diff_result.is_empty:
        return ""

    parts = []
    for change in diff_result.changed[:_MAX_LISTED]:
        label = change.element.name or change.element.control_type
        parts.append(f"{label!r} {change.field}: "
                     f"{change.before!r} -> {change.after!r}")
    extra = len(diff_result.changed) - _MAX_LISTED
    if extra > 0:
        parts.append(f"and {extra} more changed")

    named_new = [e for e in diff_result.appeared if e.name and e.actionable]
    if named_new:
        shown = ", ".join(repr(e.name) for e in named_new[:_MAX_LISTED])
        parts.append(f"appeared: {shown}")
    elif diff_result.appeared:
        parts.append(f"{len(diff_result.appeared)} elements appeared")

    if diff_result.removed:
        parts.append(f"{len(diff_result.removed)} elements removed")

    return "; ".join(parts)
