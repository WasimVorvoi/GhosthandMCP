"""Screen capture and the single source of truth for coordinate scaling.

Claude Opus 5 accepts images up to 2576 px on the long edge and returns
coordinates that map 1:1 to the pixels of the image it was given. Every
conversion between the model's coordinate space and real screen pixels happens
in Screen.to_screen and Screen.to_model. No other module does scale arithmetic.
"""

from __future__ import annotations

import ctypes
import dataclasses
import io

import mss
from PIL import Image, ImageDraw

MAX_EDGE = 2576
CROSSHAIR_RGB = (217, 119, 87)  # #D97757

DEFAULT_IMAGE_FORMAT = "jpeg"

#: JPEG costs a fraction of PNG to encode and travels at roughly half the size,
#: and at these settings the loss does not reach the text. Measured on real
#: screenshots, against the lossless encode of the identical resize, restricted
#: to high-gradient pixels because that is where glyphs and UI borders live:
#: q95 4:4:4 scores 36.9 dB, comfortably past the ~33.5 dB that the usual 40 dB
#: whole-frame "visually lossless" figure works out to on edges alone.
JPEG_QUALITY = 95

#: 4:4:4. PIL's default below q95 is 4:2:0, which throws away three quarters of
#: the colour resolution and costs a further 6.8 dB on edges -- coloured text on
#: a coloured background is most of a desktop, so this is not a saving worth
#: taking.
JPEG_SUBSAMPLING = 0

#: Only for the PNG path. Level 6 spends 27 ms to save 10 KB over level 1.
PNG_COMPRESS_LEVEL = 1


@dataclasses.dataclass
class Frame:
    data: bytes
    image_format: str
    model_width: int
    model_height: int
    scale: float
    native_width: int
    native_height: int
    #: Model-space top-left of what this frame actually shows. Non-zero only
    #: for a region capture, where the image no longer starts at the screen
    #: origin and every coordinate read off it is short by this much.
    origin_x: int = 0
    origin_y: int = 0

    @property
    def is_region(self) -> bool:
        return (self.origin_x, self.origin_y) != (0, 0) or (
            self.model_width,
            self.model_height,
        ) != (
            round(self.native_width / self.scale),
            round(self.native_height / self.scale),
        )


def enable_dpi_awareness() -> None:
    """Report physical pixels so mss capture and pyautogui coordinates agree.

    Without this, Windows hands back DPI-scaled logical coordinates and clicks
    land in the wrong place on any display with scaling above 100%.
    """
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


def compute_scale(
    native_w: int, native_h: int, max_edge: int = MAX_EDGE
) -> tuple[int, int, float]:
    """Return (model_width, model_height, scale) for a display of this size.

    scale is native_pixels_per_model_pixel, so it is 1.0 when no downscale is
    needed and greater than 1.0 otherwise. max_edge lets the caller send
    smaller images than the model's ceiling to cut token cost; it is clamped
    to MAX_EDGE because larger images are rejected.
    """
    limit = min(max_edge, MAX_EDGE)
    long_edge = max(native_w, native_h)
    if long_edge <= limit:
        return native_w, native_h, 1.0
    ratio = limit / long_edge
    return round(native_w * ratio), round(native_h * ratio), long_edge / limit


def clamp_region(
    x: int, y: int, w: int, h: int, model_w: int, model_h: int
) -> tuple[int, int, int, int]:
    """Trim a model-space region to the screen, keeping at least one pixel.

    Pure, so the arithmetic that decides what a region capture actually shows
    is testable without a display. A region that misses the screen entirely
    collapses to a 1x1 at the nearest edge rather than raising: a cropped view
    is a speed optimisation, and it must never be the thing that fails a click.
    """
    x = max(0, min(int(x), model_w - 1))
    y = max(0, min(int(y), model_h - 1))
    w = max(1, min(int(w), model_w - x))
    h = max(1, min(int(h), model_h - y))
    return x, y, w, h


class Screen:
    #: Defined on the class so subclasses that build a fixed geometry without
    #: calling __init__ still have one. The test suite does exactly that.
    _image_format = DEFAULT_IMAGE_FORMAT
    _native_left = 0
    _native_top = 0

    def __init__(self, max_edge: int = MAX_EDGE,
                 image_format: str = DEFAULT_IMAGE_FORMAT) -> None:
        enable_dpi_awareness()
        self._image_format = image_format.lower()
        with mss.MSS() as sct:
            monitor = sct.monitors[1]  # index 0 is the virtual union of all displays
            self._native_width = monitor["width"]
            self._native_height = monitor["height"]
            # The primary monitor is not guaranteed to start at (0, 0) once a
            # second display sits to its left, and a region grab is expressed
            # in virtual-desktop coordinates.
            self._native_left = monitor["left"]
            self._native_top = monitor["top"]
        self._model_width, self._model_height, self._scale = compute_scale(
            self._native_width, self._native_height, max_edge
        )

    @property
    def image_format(self) -> str:
        return self._image_format

    @property
    def model_width(self) -> int:
        return self._model_width

    @property
    def model_height(self) -> int:
        return self._model_height

    @property
    def native_width(self) -> int:
        return self._native_width

    @property
    def native_height(self) -> int:
        return self._native_height

    def capture(self, region: tuple[int, int, int, int] | None = None) -> Frame:
        """Grab the screen, or just a region of it, in model coordinates.

        A region is grabbed at its native rectangle rather than cropped out of
        a full-screen capture, so it is genuinely cheaper: less to copy, less
        to resize, and far less to encode. The saving is in tokens as much as
        milliseconds, which is the point -- a quarter-screen crop is roughly a
        quarter of the image tokens the model has to read before it can think.
        """
        if region is None:
            out_w, out_h = self._model_width, self._model_height
            origin_x = origin_y = 0
            box = {
                "left": self._native_left,
                "top": self._native_top,
                "width": self._native_width,
                "height": self._native_height,
            }
        else:
            origin_x, origin_y, out_w, out_h = clamp_region(
                *region, self._model_width, self._model_height
            )
            box = {
                "left": self._native_left + round(origin_x * self._scale),
                "top": self._native_top + round(origin_y * self._scale),
                "width": max(1, round(out_w * self._scale)),
                "height": max(1, round(out_h * self._scale)),
            }

        with mss.MSS() as sct:
            shot = sct.grab(box)
        image = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        if image.size != (out_w, out_h):
            image = image.resize((out_w, out_h), Image.LANCZOS)
        buf = io.BytesIO()
        if self._image_format == "jpeg":
            image.save(buf, format="JPEG", quality=JPEG_QUALITY,
                       subsampling=JPEG_SUBSAMPLING)
        else:
            image.save(buf, format="PNG", compress_level=PNG_COMPRESS_LEVEL)
        return Frame(
            data=buf.getvalue(),
            image_format=self._image_format,
            model_width=out_w,
            model_height=out_h,
            scale=self._scale,
            native_width=self._native_width,
            native_height=self._native_height,
            origin_x=origin_x,
            origin_y=origin_y,
        )

    def to_screen(self, x: int, y: int) -> tuple[int, int]:
        """Model coordinates -> real screen pixels, clamped to the display."""
        sx = round(x * self._scale)
        sy = round(y * self._scale)
        sx = max(0, min(sx, self._native_width - 1))
        sy = max(0, min(sy, self._native_height - 1))
        return sx, sy

    def to_model(self, x: int, y: int) -> tuple[int, int]:
        """Real screen pixels -> model coordinates."""
        return round(x / self._scale), round(y / self._scale)


def annotate(png: bytes, x: int | None, y: int | None) -> bytes:
    """Draw the accent crosshair for display only.

    The image sent to the API is never annotated.
    """
    if x is None or y is None:
        return png
    image = Image.open(io.BytesIO(png)).convert("RGB")
    draw = ImageDraw.Draw(image)
    arm, gap, radius = 18, 5, 13
    draw.line([(x - arm, y), (x - gap, y)], fill=CROSSHAIR_RGB, width=2)
    draw.line([(x + gap, y), (x + arm, y)], fill=CROSSHAIR_RGB, width=2)
    draw.line([(x, y - arm), (x, y - gap)], fill=CROSSHAIR_RGB, width=2)
    draw.line([(x, y + gap), (x, y + arm)], fill=CROSSHAIR_RGB, width=2)
    draw.ellipse(
        [(x - radius, y - radius), (x + radius, y + radius)],
        outline=CROSSHAIR_RGB,
        width=2,
    )
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()

