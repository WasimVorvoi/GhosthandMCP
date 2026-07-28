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


@dataclasses.dataclass
class Frame:
    png: bytes
    model_width: int
    model_height: int
    scale: float
    native_width: int
    native_height: int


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


class Screen:
    def __init__(self, max_edge: int = MAX_EDGE) -> None:
        enable_dpi_awareness()
        with mss.MSS() as sct:
            monitor = sct.monitors[1]  # index 0 is the virtual union of all displays
            self._native_width = monitor["width"]
            self._native_height = monitor["height"]
        self._model_width, self._model_height, self._scale = compute_scale(
            self._native_width, self._native_height, max_edge
        )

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

    def capture(self) -> Frame:
        with mss.MSS() as sct:
            shot = sct.grab(sct.monitors[1])
        image = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        if self._scale != 1.0:
            image = image.resize(
                (self._model_width, self._model_height), Image.LANCZOS
            )
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return Frame(
            png=buf.getvalue(),
            model_width=self._model_width,
            model_height=self._model_height,
            scale=self._scale,
            native_width=self._native_width,
            native_height=self._native_height,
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

