"""The UIPI decision, tested without needing a window at a given privilege."""

import sys

import pytest

from ghosthand import privilege


def test_equal_integrity_is_not_blocked():
    assert privilege.explain_block(
        privilege.INTEGRITY_MEDIUM, privilege.INTEGRITY_MEDIUM) is None


def test_higher_integrity_target_is_blocked():
    reason = privilege.explain_block(
        privilege.INTEGRITY_MEDIUM, privilege.INTEGRITY_HIGH)
    assert reason is not None
    assert "UIPI" in reason
    assert "Administrator" in reason


def test_lower_integrity_target_is_not_blocked():
    """Input flows downward freely; only the upward direction is discarded."""
    assert privilege.explain_block(
        privilege.INTEGRITY_HIGH, privilege.INTEGRITY_LOW) is None


def test_an_elevated_server_is_not_blocked_by_an_elevated_window():
    assert privilege.explain_block(
        privilege.INTEGRITY_HIGH, privilege.INTEGRITY_HIGH) is None


def test_unknown_levels_do_not_block():
    """A failed lookup is not evidence of a block. Refusing on 'unknown' would
    turn an unreadable token into a tool that never clicks anything."""
    assert privilege.explain_block(None, privilege.INTEGRITY_HIGH) is None
    assert privilege.explain_block(privilege.INTEGRITY_MEDIUM, None) is None


def test_describe_integrity_names_the_common_levels():
    assert "elevated" in privilege.describe_integrity(privilege.INTEGRITY_HIGH)
    assert privilege.describe_integrity(None) == "unknown"


@pytest.mark.skipif(sys.platform != "win32", reason="integrity levels are Windows-only")
def test_current_integrity_is_readable_on_this_machine():
    """The ctypes plumbing either works or silently returns None; this is the
    only place that distinction is visible without a display."""
    assert privilege.current_integrity() is not None
