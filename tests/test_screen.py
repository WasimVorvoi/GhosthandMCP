import io

from PIL import Image

from ghosthand import screen


def test_no_downscale_when_within_limit():
    w, h, scale = screen.compute_scale(1638, 1024)
    assert (w, h, scale) == (1638, 1024, 1.0)


def test_exactly_at_limit_is_not_downscaled():
    w, h, scale = screen.compute_scale(2576, 1449)
    assert (w, h, scale) == (2576, 1449, 1.0)


def test_landscape_4k_downscales_long_edge_to_limit():
    w, h, scale = screen.compute_scale(3840, 2160)
    assert w == 2576
    assert h == round(2160 * (2576 / 3840))
    assert scale == 3840 / 2576


def test_portrait_downscales_on_height():
    w, h, scale = screen.compute_scale(2160, 3840)
    assert h == 2576
    assert w == round(2160 * (2576 / 3840))
    assert scale == 3840 / 2576


def test_custom_max_edge_downscales_further():
    w, h, scale = screen.compute_scale(1920, 1080, max_edge=1280)
    assert w == 1280
    assert h == round(1080 * (1280 / 1920))
    assert scale == 1920 / 1280


def test_custom_max_edge_cannot_exceed_the_hard_ceiling():
    w, h, scale = screen.compute_scale(3840, 2160, max_edge=9999)
    assert w == screen.MAX_EDGE


def test_custom_max_edge_larger_than_the_display_is_a_no_op():
    assert screen.compute_scale(800, 600, max_edge=1280) == (800, 600, 1.0)


class FakeScreen(screen.Screen):
    """Screen with a fixed geometry and no real display access."""

    def __init__(self, native_w, native_h):
        self._native_width = native_w
        self._native_height = native_h
        self._model_width, self._model_height, self._scale = screen.compute_scale(
            native_w, native_h
        )


def test_coordinates_round_trip_at_1080p():
    s = FakeScreen(1920, 1080)
    for point in [(0, 0), (960, 540), (1919, 1079)]:
        assert s.to_screen(*s.to_model(*point)) == point


def test_coordinates_round_trip_within_one_pixel_at_4k():
    s = FakeScreen(3840, 2160)
    for point in [(0, 0), (1920, 1080), (3839, 2159)]:
        rx, ry = s.to_screen(*s.to_model(*point))
        assert abs(rx - point[0]) <= 1
        assert abs(ry - point[1]) <= 1


def test_model_coordinates_map_to_screen_at_4k():
    s = FakeScreen(3840, 2160)
    assert s.to_screen(0, 0) == (0, 0)
    assert s.to_screen(1288, 724) == (1920, 1079)


def test_to_screen_clamps_inside_the_display():
    s = FakeScreen(1920, 1080)
    assert s.to_screen(99999, 99999) == (1919, 1079)
    assert s.to_screen(-50, -50) == (0, 0)


def test_annotate_returns_a_same_size_png():
    src = Image.new("RGB", (200, 120), (255, 255, 255))
    buf = io.BytesIO()
    src.save(buf, format="PNG")
    out = screen.annotate(buf.getvalue(), 100, 60)
    assert Image.open(io.BytesIO(out)).size == (200, 120)


def test_annotate_draws_the_accent_color_at_the_point():
    src = Image.new("RGB", (200, 120), (255, 255, 255))
    buf = io.BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(io.BytesIO(screen.annotate(buf.getvalue(), 100, 60))).convert("RGB")
    colors = {out.getpixel((100 + dx, 60)) for dx in range(-12, 13)}
    assert (217, 119, 87) in colors


def test_annotate_passes_through_when_no_point():
    src = Image.new("RGB", (40, 40), (0, 0, 0))
    buf = io.BytesIO()
    src.save(buf, format="PNG")
    data = buf.getvalue()
    assert screen.annotate(data, None, None) is data




# ----------------------------------------------------------- encoded payload


def test_jpeg_is_encoded_without_chroma_subsampling():
    """PIL defaults to 4:2:0 below q95, which throws away three quarters of the
    colour resolution. Coloured text on a coloured background is most of a
    desktop, so that default costs real legibility."""
    assert screen.JPEG_SUBSAMPLING == 0


def test_jpeg_quality_is_high_enough_to_be_lossless_on_text():
    assert screen.JPEG_QUALITY >= 95


# ------------------------------------------------------------ region capture


def test_region_inside_the_screen_is_left_alone():
    assert screen.clamp_region(100, 50, 400, 300, 1280, 800) == (100, 50, 400, 300)


def test_region_wider_than_the_screen_is_trimmed_to_the_edge():
    """A region that runs off the right must stop at the edge, not wrap or
    ask mss for pixels that do not exist."""
    assert screen.clamp_region(1000, 0, 900, 100, 1280, 800) == (1000, 0, 280, 100)


def test_region_starting_off_screen_is_pulled_back_inside():
    x, y, w, h = screen.clamp_region(-50, -80, 200, 200, 1280, 800)
    assert (x, y) == (0, 0)


def test_a_region_entirely_off_screen_collapses_rather_than_raising():
    """A crop is a speed optimisation; it must never be the reason an action
    fails, so a nonsense region degrades to one pixel at the edge."""
    x, y, w, h = screen.clamp_region(99999, 99999, 10, 10, 1280, 800)
    assert (x, y) == (1279, 799)
    assert w >= 1 and h >= 1


def test_zero_sized_region_still_yields_a_real_pixel():
    _, _, w, h = screen.clamp_region(10, 10, 0, 0, 1280, 800)
    assert (w, h) == (1, 1)


def test_full_capture_reports_no_origin_offset():
    frame = screen.Screen(max_edge=640).capture()
    assert (frame.origin_x, frame.origin_y) == (0, 0)


def test_region_capture_returns_the_requested_size_and_its_origin():
    """The offset is the whole safety story for regions: without it every
    coordinate read off the crop is wrong by the crop's position."""
    scr = screen.Screen(max_edge=640)
    frame = scr.capture(region=(10, 20, 200, 150))
    assert (frame.model_width, frame.model_height) == (200, 150)
    assert (frame.origin_x, frame.origin_y) == (10, 20)
    image = Image.open(io.BytesIO(frame.data))
    assert image.size == (200, 150)


def test_a_region_is_smaller_on_the_wire_than_the_whole_screen():
    """The point of regions is fewer bytes and fewer image tokens."""
    scr = screen.Screen(max_edge=640)
    whole = scr.capture()
    part = scr.capture(region=(0, 0, 120, 90))
    assert len(part.data) < len(whole.data)
