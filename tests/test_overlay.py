from ghosthand import overlay


# --------------------------------------------------------------- glide_path


def test_ends_exactly_on_the_target():
    assert overlay.glide_path((0, 0), (100, 50))[-1] == (100, 50)


def test_produces_one_point_per_step():
    assert len(overlay.glide_path((0, 0), (100, 50), steps=8)) == 8


def test_same_start_and_end_is_a_single_point():
    assert overlay.glide_path((40, 40), (40, 40)) == [(40, 40)]


def test_zero_steps_still_reaches_the_target():
    assert overlay.glide_path((0, 0), (10, 10), steps=0) == [(10, 10)]


def test_progress_is_monotonic():
    xs = [p[0] for p in overlay.glide_path((0, 0), (100, 0), steps=10)]
    assert xs == sorted(xs)


def test_motion_eases_out():
    """Cubic ease-out covers most of the distance early, so the marker
    decelerates into the target rather than arriving at constant speed."""
    path = overlay.glide_path((0, 0), (1000, 0), steps=10)
    assert path[len(path) // 2 - 1][0] > 500


def test_handles_negative_direction():
    path = overlay.glide_path((100, 100), (0, 0), steps=6)
    assert path[-1] == (0, 0)
    assert all(p[0] <= 100 and p[1] <= 100 for p in path)


# --------------------------------------------------- staying on the screen


SCREEN = (2048, 1280)


def _fully_on_screen(x, y):
    left, top = overlay.clamp_to_screen(x, y, *SCREEN)
    return (left >= 0 and top >= 0
            and left + overlay.SIZE <= SCREEN[0]
            and top + overlay.SIZE <= SCREEN[1])


def test_centres_on_the_target_away_from_edges():
    left, top = overlay.clamp_to_screen(1024, 640, *SCREEN)
    assert (left, top) == (1024 - overlay.SIZE // 2, 640 - overlay.SIZE // 2)


def test_stays_on_screen_at_every_edge_and_corner():
    """Coordinates are clamped to the display, but the marker is drawn CENTRED
    on them — so a target within half a marker of an edge used to push the
    window off the screen entirely."""
    w, h = SCREEN
    for x, y in [(0, 0), (5, 500), (500, 3), (w - 1, 500),
                 (500, h - 1), (w - 1, h - 1), (0, h - 1), (w - 1, 0)]:
        assert _fully_on_screen(x, y), f"marker left the screen at ({x}, {y})"


def test_a_screen_smaller_than_the_marker_still_yields_a_sane_position():
    assert overlay.clamp_to_screen(5, 5, 10, 10) == (0, 0)


# ------------------------------------------------- capture-exclusion proof


def test_a_clear_difference_confirms_exclusion():
    """Turning exclusion off makes the marker's ~50 pixels appear."""
    assert overlay.exclusion_confirmed(3, 55) is True


def test_warm_desktop_colours_alone_do_not_confirm_exclusion():
    """The trap this replaced: an absolute 'any accent pixel?' test reads a
    warm wallpaper behind the marker as a failure."""
    assert overlay.exclusion_confirmed(3, 5) is False


def test_a_marker_that_never_renders_is_not_confirmed():
    """Both captures identical means nothing was drawn — which an absolute
    test would have reported as a success."""
    assert overlay.exclusion_confirmed(0, 0) is False


def test_exclusion_failing_outright_is_not_confirmed():
    """If the marker is captured either way, both counts are high and equal."""
    assert overlay.exclusion_confirmed(52, 55) is False


# ----------------------------------------------------------------- service


def test_an_unstarted_service_is_not_usable():
    """Every call must be a safe no-op before start(), so a tool never fails
    because the marker is unavailable."""
    service = overlay.CursorOverlayService(1920, 1080)
    assert service.usable is False
    service.glide_to(10, 10)
    service.hide()
    service.stop()


def test_glide_returns_immediately_when_the_marker_is_unusable():
    """A disabled marker must not impose the glide timeout on every click."""
    import time

    service = overlay.CursorOverlayService(1920, 1080)
    start = time.monotonic()
    service.glide_to(500, 500, timeout=5.0)
    assert time.monotonic() - start < 0.5



# ------------------------------------------------- animation timer alignment


def test_frame_interval_fits_inside_one_timer_tick():
    """Windows schedules timers on a ~15.6 ms tick and Tk rounds after() up to
    whole ticks, so 16-31 ms all cost the same two ticks. Asking for more than
    one tick per frame doubles the glide for nothing -- which is exactly how a
    nominal 300 ms animation was really taking 405 ms."""
    assert overlay.FRAME_INTERVAL_MS <= 15


def test_default_duration_is_one_tick_per_step():
    assert (overlay.DEFAULT_DURATION_MS
            == overlay.DEFAULT_STEPS * overlay.FRAME_INTERVAL_MS)


def test_the_pump_polls_faster_than_a_frame():
    """Every command waits up to one poll before it is seen, and glide_to
    blocks a tool call on it."""
    assert overlay.PUMP_INTERVAL_MS < overlay.FRAME_INTERVAL_MS


# ------------------------------------------------------------ status badge


def test_badge_sits_in_the_top_right():
    left, top = overlay.badge_origin(1920, 1080)
    assert left == 1920 - overlay.BADGE_W - overlay.BADGE_MARGIN
    assert top == overlay.BADGE_MARGIN


def test_badge_keeps_clear_of_the_failsafe_corner():
    """Top-left is pyautogui's failsafe - the only thing that aborts a run
    mid-action. The badge must never sit anywhere near it."""
    left, top = overlay.badge_origin(1920, 1080)
    assert left > 1920 // 2


def test_badge_origin_stays_on_screen_when_the_display_is_tiny():
    """A display narrower than the badge must not push it to a negative
    coordinate, which would put most of it off the left edge."""
    left, top = overlay.badge_origin(200, 150)
    assert left >= 0
    assert top >= 0


def test_the_badge_outlives_a_long_pause_but_the_marker_does_not():
    """The two cues answer different questions and keep different clocks.

    The marker points at one click and is stale seconds later. The badge says
    "still on this task", which stays true across the long gaps where Claude is
    thinking or busy elsewhere - retiring it on the marker's clock made it
    blink out mid-task, and a missing badge reads as "finished"."""
    assert overlay.MARKER_IDLE_SECONDS > 5.7, "must clear a normal call gap"
    assert overlay.STATUS_IDLE_SECONDS > overlay.MARKER_IDLE_SECONDS * 10


def test_the_badge_fallback_is_long_enough_to_span_real_thinking():
    """A minute of reasoning, or a long unrelated tool call, must not retire
    the badge; only finish() or a genuinely abandoned run should."""
    assert overlay.STATUS_IDLE_SECONDS >= 120.0


def test_the_marker_retires_before_the_badge_at_the_same_stamp():
    now = 10_000.0
    stamp = now - 30.0
    assert overlay.run_looks_over(stamp, now, overlay.MARKER_IDLE_SECONDS)
    assert not overlay.run_looks_over(stamp, now, overlay.STATUS_IDLE_SECONDS)


def test_the_badge_pulse_respects_the_windows_timer_tick():
    """Same constraint as the glide: asking for more than one 15.6ms tick per
    frame silently costs two."""
    assert overlay.BADGE_PULSE_MS <= 15


# ------------------------------------------------- retiring a finished run


def test_a_fresh_service_does_not_retire_anything():
    """A zero stamp means nothing has happened yet, which is not the same as
    a run that just ended - retiring on it would hide the marker the moment
    the server started."""
    assert overlay.run_looks_over(0.0, 1_000_000.0) is False


def test_a_run_is_not_over_while_actions_are_still_arriving():
    now = 1000.0
    assert overlay.run_looks_over(now - 1.0, now) is False
    assert overlay.run_looks_over(now - 5.7, now) is False


def test_a_run_is_over_once_the_timeout_has_passed():
    now = 1000.0
    assert overlay.run_looks_over(now - overlay.STATUS_IDLE_SECONDS - 0.1, now)


def test_the_boundary_itself_is_not_yet_over():
    now = 1000.0
    assert overlay.run_looks_over(now - overlay.STATUS_IDLE_SECONDS, now) is False
