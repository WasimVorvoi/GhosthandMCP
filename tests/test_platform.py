"""macOS and Linux support (experimental), tested from any platform.

None of these need a Mac, a Linux desktop or a display: every decision about
another platform is either a pure function that takes the platform as an
argument, or a module flag the test flips. What they cannot tell you is whether
pyautogui and mss actually behave on a real Mac or Linux desktop -- that has not
been tested, which is why the server calls the support experimental.
"""

from ghosthand import overlay, privilege, server, system, uia


# ------------------------------------------------------------------- system


def test_platform_names():
    assert system.name("win32") == "Windows"
    assert system.name("darwin") == "macOS"
    assert system.name("linux") == "Linux"


def test_windows_has_nothing_to_warn_about():
    assert system.explain_limits("win32") == ""


def test_other_platforms_say_they_are_experimental():
    for platform in ("darwin", "linux"):
        assert "experimental" in system.explain_limits(platform)


def test_macos_names_a_missing_accessibility_grant():
    text = system.explain_limits("darwin", accessibility=False)
    assert "Accessibility" in text and "silently discarded" in text


def test_macos_names_a_missing_screen_recording_grant():
    text = system.explain_limits("darwin", screen_capture=False)
    assert "Screen Recording" in text


def test_macos_unknown_permissions_are_not_reported_as_missing():
    """Unknown is not evidence of a problem, the same rule privilege.py uses."""
    text = system.explain_limits("darwin", accessibility=None, screen_capture=None)
    assert "has NOT granted" not in text


def test_macos_tells_the_model_to_use_cmd():
    assert "cmd" in system.explain_limits("darwin")


def test_wayland_is_named_as_the_likely_problem():
    assert "Wayland" in system.explain_limits("linux", session="wayland")
    assert "Wayland" not in system.explain_limits("linux", session="x11")


def test_linux_session_detection():
    assert system.linux_session({"XDG_SESSION_TYPE": "x11"}) == "x11"
    assert system.linux_session({"XDG_SESSION_TYPE": "wayland"}) == "wayland"
    assert system.linux_session({"WAYLAND_DISPLAY": "wayland-0"}) == "wayland"
    assert system.linux_session({"DISPLAY": ":0"}) == "x11"
    assert system.linux_session({}) == "unknown"


def test_current_limits_never_raises():
    assert isinstance(system.current_limits(), str)


# ------------------------------------------------- Windows-only layers stand down


def test_find_reports_itself_unavailable_off_windows(monkeypatch):
    monkeypatch.setattr(uia, "_WINDOWS", False)
    service = uia.UiaService()
    service.start()
    assert service.available is False
    assert service.unavailable_reason == uia.UNAVAILABLE_OFF_WINDOWS
    assert service._thread is None
    service.stop()


def test_window_lookups_are_empty_off_windows(monkeypatch):
    monkeypatch.setattr(uia, "_WINDOWS", False)
    assert uia.foreground_window() == (0, "")
    assert uia.top_level_windows() == []


def test_no_privilege_block_off_windows(monkeypatch):
    """There is no UIPI elsewhere, so nothing may be refused on its account."""
    monkeypatch.setattr(privilege, "_WINDOWS", False)
    assert privilege.current_integrity() is None
    assert privilege.integrity_at(10, 10) is None
    assert privilege.blocked_reason(10, 10) is None
    assert privilege.is_elevated() is False


def test_marker_never_starts_off_windows(monkeypatch):
    """On macOS a Tk window on a worker thread would abort the process, and
    capture exclusion could never be proven anyway."""
    monkeypatch.setattr(overlay.sys, "platform", "darwin")
    service = overlay.CursorOverlayService(1920, 1080)
    assert service.start() is False
    assert service.usable is False
    assert service.reason == overlay.MARKER_UNAVAILABLE_OFF_WINDOWS
    assert service._thread is None
    service.glide_to(10, 10)   # must be a harmless no-op
    service.working("click")
    service.stop()


# ------------------------------------------------------------- instructions


def test_windows_instructions_are_unchanged():
    assert server.build_instructions("win32") == server.WINDOWS_INSTRUCTIONS


def test_other_platforms_drop_what_does_not_exist_there():
    for platform in ("darwin", "linux"):
        text = server.build_instructions(platform)
        for absent in ("Windows desktop", "Start button", "badge", "Look with find"):
            assert absent not in text, (platform, absent)
        assert "not available on" in text


def test_other_platforms_keep_the_load_bearing_guidance():
    for platform in ("darwin", "linux"):
        text = server.build_instructions(platform).lower()
        for needed in ("top-left", "click the visible control", "fallback",
                       "do not call screenshot", "run_sequence", "region",
                       "experimental"):
            assert needed in text, (platform, needed)


def test_macos_instructions_mention_cmd():
    assert "cmd" in server.build_instructions("darwin")


def test_screen_info_off_windows_drops_the_elevation_warning(monkeypatch):
    monkeypatch.setattr(system, "IS_WINDOWS", False)
    monkeypatch.setattr(system, "current_limits",
                        lambda: " " + system.EXPERIMENTAL_NOTE)
    text = server.get_screen_info()
    assert "NOT running elevated" not in text
    assert uia.UNAVAILABLE_OFF_WINDOWS in text
    assert "experimental" in text
