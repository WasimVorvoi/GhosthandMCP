"""Tests for the element layer: ranking, handles, snapshots and caching.

No COM, no display. Everything here is fed fabricated `Element` values, which
is the whole reason the logic was separated from the thing that reads it -- the
decisions worth testing (which control did they mean, is this still the same
button, did anything change) are all pure, and the part that cannot run without
a desktop is the part that has no decisions in it.
"""

from __future__ import annotations

import pytest

from ghosthand import elements


_UNSET = object()


def make(name="Save", control_type="Button", *, runtime_id=_UNSET, value="",
         automation_id="", enabled=True, bbox=(0, 0, 40, 20),
         patterns=("Invoke",), parent_name="", depth=1, hwnd=1):
    # `is _UNSET` rather than a falsy check, so a test can deliberately build an
    # element with no runtime id -- which is a real case worth covering.
    if runtime_id is _UNSET:
        runtime_id = (42, hash(name) & 0xFFFF)
    return elements.Element(
        runtime_id=runtime_id,
        name=name,
        control_type=control_type,
        automation_id=automation_id,
        value=value,
        enabled=enabled,
        bbox=bbox,
        patterns=frozenset(patterns),
        parent_name=parent_name,
        depth=depth,
        hwnd=hwnd,
    )


# --------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------


def test_an_exact_name_outranks_a_substring():
    exact = make("Save", runtime_id=(1,))
    longer = make("Save As...", runtime_id=(2,))
    ranked = elements.rank([longer, exact], "Save")
    assert [e.name for e, _ in ranked] == ["Save", "Save As..."]


def test_a_query_matching_nothing_returns_no_matches():
    assert elements.rank([make("Save")], "Cancel") == []


def test_an_empty_query_matches_nothing_rather_than_everything():
    # Guards a plausible bug: treating "" as a wildcard would make an empty
    # find return the entire window, which is the cost this layer exists to
    # avoid paying.
    assert elements.score(make("Save"), "") is None
    assert elements.rank([make("Save"), make("Open")], "  ") == []


def test_an_operable_control_outranks_a_label_with_the_same_text():
    label = make("Display scaling", control_type="Text", patterns=(),
                 runtime_id=(1,))
    combo = make("Display scaling", control_type="ComboBox",
                 patterns=("Value",), runtime_id=(2,))
    ranked = elements.rank([label, combo], "Display scaling")
    assert ranked[0][0].control_type == "ComboBox"


def test_a_disabled_control_ranks_below_an_enabled_one():
    off = make("Next", enabled=False, runtime_id=(1,))
    on = make("Next", enabled=True, runtime_id=(2,))
    ranked = elements.rank([off, on], "Next")
    assert ranked[0][0].enabled is True


def test_matching_on_both_name_and_value_beats_matching_on_one():
    name_only = make("Scaling", value="", runtime_id=(1,))
    both = make("Scaling", value="scaling 125%", runtime_id=(2,))
    ranked = elements.rank([name_only, both], "scaling")
    assert ranked[0][0].value == "scaling 125%"


def test_the_smaller_of_two_equal_matches_wins():
    """A pane and the label inside it share a name; the label is what was meant."""
    outer = make("Group 1", bbox=(0, 0, 400, 300), runtime_id=(1,))
    inner = make("Group 1", bbox=(10, 10, 90, 30), runtime_id=(2,))
    ranked = elements.rank([outer, inner], "Group 1")
    assert ranked[0][0].bbox == (10, 10, 90, 30)


def test_nine_controls_called_icon_all_come_back_rather_than_one():
    """Real Control Panel has 'Icon' nine times. Ambiguity must be visible."""
    icons = [make("Icon", runtime_id=(i,), parent_name=f"Row {i}")
             for i in range(9)]
    ranked = elements.rank(icons, "Icon", limit=8)
    assert len(ranked) == 8  # capped by limit, not collapsed to a single answer


def test_the_limit_is_honoured():
    many = [make(f"Item {i}", runtime_id=(i,)) for i in range(20)]
    assert len(elements.rank(many, "Item", limit=3)) == 3


# --------------------------------------------------------------------------
# Handles
# --------------------------------------------------------------------------


def test_a_handle_resolves_by_runtime_id():
    registry = elements.Registry()
    element = make("Save", runtime_id=(7, 7))
    token = registry.mint(element)
    found, note = registry.resolve(token, [make("Other", runtime_id=(9,)), element])
    assert found is element
    assert note == ""


def test_a_rebuilt_control_still_resolves_by_identity():
    """Navigation tears controls down and builds them again with new ids."""
    registry = elements.Registry()
    before = make("Save", runtime_id=(1, 1), parent_name="Toolbar")
    token = registry.mint(before)
    after = make("Save", runtime_id=(2, 2), parent_name="Toolbar")
    found, note = registry.resolve(token, [after])
    assert found is after
    assert "rebuilt" in note


def test_a_handle_that_became_ambiguous_refuses_to_guess():
    registry = elements.Registry()
    token = registry.mint(make("Icon", runtime_id=(1,), parent_name="Row"))
    twins = [make("Icon", runtime_id=(2,), parent_name="Row"),
             make("Icon", runtime_id=(3,), parent_name="Row")]
    found, note = registry.resolve(token, twins)
    assert found is None
    assert "ambiguous" in note


def test_an_unknown_token_is_reported_not_invented():
    registry = elements.Registry()
    found, note = registry.resolve("e999", [make("Save")])
    assert found is None
    assert "find" in note


def test_a_vanished_handle_never_yields_its_old_coordinate():
    """The failure this whole design exists to prevent.

    A handle whose control has gone must produce an error. Returning the
    position recorded when it was minted is how a click aimed at one window
    lands in another while the reply still reports success.
    """
    registry = elements.Registry()
    element = make("Windows Security", runtime_id=(5,), bbox=(900, 400, 1000, 430))
    token = registry.mint(element)

    found, note = registry.resolve(token, [make("Unrelated", runtime_id=(6,))])

    assert found is None
    assert "900" not in note and "400" not in note
    assert "call find again" in note.lower()


def test_the_registry_does_not_grow_without_bound():
    registry = elements.Registry(max_handles=10)
    for i in range(50):
        registry.mint(make(f"Item {i}", runtime_id=(i,)))
    assert len(registry) == 10


def test_a_dropped_handle_fails_like_any_other_stale_one():
    registry = elements.Registry(max_handles=2)
    first = registry.mint(make("Gone", runtime_id=(1,)))
    registry.mint(make("B", runtime_id=(2,)))
    registry.mint(make("C", runtime_id=(3,)))
    found, note = registry.resolve(first, [make("Gone", runtime_id=(1,))])
    assert found is None
    assert "find" in note


# --------------------------------------------------------------------------
# Snapshots and diffing
# --------------------------------------------------------------------------


def test_a_changed_value_is_reported_with_both_sides():
    before = elements.snapshot([make("Scaling", runtime_id=(1,), value="100%")])
    after = elements.snapshot([make("Scaling", runtime_id=(1,), value="125%")])
    result = elements.diff(before, after)
    assert len(result.changed) == 1
    assert (result.changed[0].before, result.changed[0].after) == ("100%", "125%")
    assert "100%" in elements.render_diff(result)
    assert "125%" in elements.render_diff(result)


def test_new_and_removed_elements_are_reported():
    before = elements.snapshot([make("A", runtime_id=(1,))])
    after = elements.snapshot([make("B", runtime_id=(2,))])
    result = elements.diff(before, after)
    assert [e.name for e in result.appeared] == ["B"]
    assert [e.name for e in result.removed] == ["A"]


def test_an_identical_screen_produces_an_empty_diff():
    snap = elements.snapshot([make("A", runtime_id=(1,), value="x")])
    result = elements.diff(snap, dict(snap))
    assert result.is_empty
    assert elements.render_diff(result) == ""


def test_an_empty_diff_renders_empty_because_that_is_the_escalation_signal():
    """"" is what tells the server to send the picture instead."""
    assert elements.render_diff(elements.Diff([], [], [])) == ""


def test_a_window_that_only_moved_is_not_reported_as_changed():
    """Scrolling moves every rectangle; reporting that would drown the signal."""
    before = elements.snapshot([make("Row", runtime_id=(1,), bbox=(0, 0, 10, 10))])
    after = elements.snapshot([make("Row", runtime_id=(1,), bbox=(0, 90, 10, 100))])
    assert elements.diff(before, after).is_empty


def test_a_disabled_control_becoming_enabled_is_a_change():
    before = elements.snapshot([make("OK", runtime_id=(1,), enabled=False)])
    after = elements.snapshot([make("OK", runtime_id=(1,), enabled=True)])
    result = elements.diff(before, after)
    assert [c.field for c in result.changed] == ["enabled"]


def test_elements_without_a_runtime_id_are_left_out_of_snapshots():
    assert elements.snapshot([make("Ghost", runtime_id=())]) == {}


def test_a_flood_of_changes_is_summarised_rather_than_listed():
    before = elements.snapshot(
        [make(f"F{i}", runtime_id=(i,), value="0") for i in range(30)])
    after = elements.snapshot(
        [make(f"F{i}", runtime_id=(i,), value="1") for i in range(30)])
    rendered = elements.render_diff(elements.diff(before, after))
    assert "more changed" in rendered
    assert len(rendered) < 500


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------


def test_rendering_matches_mints_a_usable_handle_for_each():
    registry = elements.Registry()
    matches = elements.rank([make("Save", runtime_id=(1,))], "Save")
    text = elements.render_matches(matches, lambda x, y: (x, y), registry)
    assert "e1" in text and "Save" in text
    assert registry.get("e1") is not None


def test_rendering_uses_the_converter_it_is_given_for_coordinates():
    """Proof this module never does scale arithmetic of its own."""
    registry = elements.Registry()
    matches = elements.rank([make("Save", runtime_id=(1,), bbox=(100, 200, 140, 220))],
                            "Save")
    text = elements.render_matches(
        matches, lambda x, y: (x // 2, y // 2), registry)
    assert "(60, 105)" in text  # centre (120, 210), halved by the converter


def test_a_disabled_match_says_so():
    registry = elements.Registry()
    matches = elements.rank([make("Next", enabled=False, runtime_id=(1,))], "Next")
    assert "disabled" in elements.render_matches(
        matches, lambda x, y: (x, y), registry)


# --------------------------------------------------------------------------
# Caching
# --------------------------------------------------------------------------


def test_a_cached_window_is_returned_within_the_ttl():
    clock = [100.0]
    cache = elements.WindowCache(ttl=2.0, clock=lambda: clock[0])
    cache.put(7, [make("A")])
    clock[0] += 1.5
    assert cache.get(7) is not None


def test_a_cached_window_expires_after_the_ttl():
    clock = [100.0]
    cache = elements.WindowCache(ttl=2.0, clock=lambda: clock[0])
    cache.put(7, [make("A")])
    clock[0] += 2.5
    assert cache.get(7) is None


def test_acting_on_a_window_drops_its_cached_state():
    cache = elements.WindowCache(ttl=1000.0, clock=lambda: 0.0)
    cache.put(7, [make("A")])
    cache.invalidate(7)
    assert cache.get(7) is None


def test_invalidating_everything_clears_every_window():
    cache = elements.WindowCache(ttl=1000.0, clock=lambda: 0.0)
    cache.put(1, [make("A")])
    cache.put(2, [make("B")])
    cache.invalidate()
    assert cache.get(1) is None and cache.get(2) is None


def test_an_unknown_window_is_simply_absent():
    cache = elements.WindowCache(clock=lambda: 0.0)
    assert cache.get(1234) is None


# --------------------------------------------------------------------------
# Choosing which value to believe
# --------------------------------------------------------------------------


def test_a_reading_from_an_unsupported_pattern_is_ignored():
    """The bug this guards shipped and was caught live.

    UI Automation answers a property whether or not the control implements the
    pattern behind it, so every hyperlink on the desktop reported a RangeValue
    of 0.0 and was rendered as `= '0'`.
    """
    assert pick("Invoke", {"RangeValue": "0"}) == ""


def test_a_reading_from_a_supported_pattern_is_used():
    assert pick("RangeValue", {"RangeValue": "61.1"}) == "61.1"


def test_the_most_specific_supported_pattern_wins():
    """A combo box implements both; its text is the useful answer."""
    got = elements.pick_value(frozenset({"Value", "Selection"}),
                              {"Value": "125%", "Selection": "selected"})
    assert got == "125%"


def test_an_empty_reading_falls_through_to_the_next_pattern():
    got = elements.pick_value(frozenset({"Value", "Toggle"}),
                              {"Value": "", "Toggle": "on"})
    assert got == "on"


def test_no_readings_at_all_is_no_value():
    assert elements.pick_value(frozenset({"Value"}), {}) == ""


def pick(pattern, readings):
    return elements.pick_value(frozenset({pattern}), readings)


@pytest.mark.parametrize("patterns,expected", [
    (("Invoke",), True),
    (("Value",), True),
    ((), False),
    (("SomethingElse",), False),
])
def test_actionable_means_the_control_can_be_operated(patterns, expected):
    assert make("X", patterns=patterns).actionable is expected
