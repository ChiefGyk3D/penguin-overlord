#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Pure-Python standard-library PNG renderer for GOES Solar X-Ray Flux charts.

Renders a Discord dark-themed logarithmic chart directly to PNG bytes using
only the Python standard library (zlib, struct, math, io, datetime), avoiding
heavy native imaging dependencies. Completely stateless and thread-safe.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
import io
import math
import struct
import zlib

# Canvas geometry (1200x600 px)
WIDTH = 1200
HEIGHT = 600
ROW_STRIDE = 1 + WIDTH * 3  # Leading PNG filter byte (0x00) + RGB row

# Plot box bounds: height = 441 px = 7 decades * 63 px/decade (exact integers)
PLOT_LEFT = 115
PLOT_RIGHT = 1155
PLOT_TOP = 64
PLOT_BOTTOM = 505
PLOT_WIDTH = PLOT_RIGHT - PLOT_LEFT
PLOT_HEIGHT = PLOT_BOTTOM - PLOT_TOP

# Fixed log10 Y-axis range [1e-9, 1e-2] Watts/m^2
LOG_Y_MIN = -9.0
LOG_Y_MAX = -2.0
LOG_Y_SPAN = LOG_Y_MAX - LOG_Y_MIN

# Discord dark-theme palette (R, G, B)
COLOR_BG = (44, 47, 51)  # #2C2F33
COLOR_PLOT_BG = (35, 39, 42)  # #23272A
COLOR_WHITE = (255, 255, 255)  # #FFFFFF
COLOR_MUTED = (185, 187, 190)  # #B9BBBE
COLOR_GRID = (114, 137, 218)  # #7289DA
COLOR_LONG = (255, 107, 107)  # #FF6B6B (0.1-0.8 nm)
COLOR_SHORT = (78, 205, 196)  # #4ECDC4 (0.05-0.4 nm)

# NOAA GOES flare-class thresholds: (log10_flux, label, color)
FLARE_THRESHOLDS: tuple[tuple[int, str, tuple[int, int, int]], ...] = (
    (-6, "B", (107, 207, 127)),  # 1e-6 #6BCF7F
    (-5, "C", (255, 217, 61)),  # 1e-5 #FFD93D
    (-4, "M", (255, 140, 66)),  # 1e-4 #FF8C42
    (-3, "X", (255, 56, 56)),  # 1e-3 #FF3838
)

# Candidate nice UTC tick intervals in seconds
_NICE_TICK_STEPS: tuple[int, ...] = (
    60,
    300,
    600,
    900,
    1800,
    3600,
    7200,
    10800,
    14400,
    21600,
    28800,
    43200,
    86400,
    172800,
    259200,
    604800,
)

# Crisp 5x7 monochrome bitmap font (each row is a 5-bit mask, MSB on left)
_FONT_5X7: dict[str, tuple[int, ...]] = {
    " ": (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00),
    "!": (0x04, 0x04, 0x04, 0x04, 0x04, 0x00, 0x04),
    "%": (0x19, 0x19, 0x02, 0x04, 0x08, 0x13, 0x13),
    "(": (0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02),
    ")": (0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08),
    "+": (0x00, 0x04, 0x04, 0x1F, 0x04, 0x04, 0x00),
    ",": (0x00, 0x00, 0x00, 0x00, 0x00, 0x06, 0x04),
    "-": (0x00, 0x00, 0x00, 0x1F, 0x00, 0x00, 0x00),
    ".": (0x00, 0x00, 0x00, 0x00, 0x00, 0x0C, 0x0C),
    "/": (0x01, 0x01, 0x02, 0x04, 0x08, 0x10, 0x10),
    "0": (0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E),
    "1": (0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "2": (0x0E, 0x11, 0x01, 0x06, 0x08, 0x10, 0x1F),
    "3": (0x0E, 0x11, 0x01, 0x06, 0x01, 0x11, 0x0E),
    "4": (0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02),
    "5": (0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E),
    "6": (0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E),
    "7": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08),
    "8": (0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E),
    "9": (0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C),
    ":": (0x00, 0x00, 0x0C, 0x00, 0x00, 0x0C, 0x00),
    "^": (0x04, 0x0A, 0x11, 0x00, 0x00, 0x00, 0x00),
    "_": (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x1F),
    "A": (0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "B": (0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E),
    "C": (0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E),
    "D": (0x1E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x1E),
    "E": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F),
    "F": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10),
    "G": (0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F),
    "H": (0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "I": (0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "J": (0x07, 0x02, 0x02, 0x02, 0x02, 0x12, 0x0C),
    "K": (0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11),
    "L": (0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F),
    "M": (0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11),
    "N": (0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11),
    "O": (0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "P": (0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10),
    "Q": (0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D),
    "R": (0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11),
    "S": (0x0E, 0x11, 0x10, 0x0E, 0x01, 0x11, 0x0E),
    "T": (0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    "U": (0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "V": (0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04),
    "W": (0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11),
    "X": (0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11),
    "Y": (0x11, 0x11, 0x0A, 0x04, 0x04, 0x04, 0x04),
    "Z": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1F),
    "a": (0x00, 0x00, 0x0E, 0x01, 0x0F, 0x11, 0x0F),
    "b": (0x10, 0x10, 0x1E, 0x11, 0x11, 0x11, 0x1E),
    "c": (0x00, 0x00, 0x0E, 0x11, 0x10, 0x11, 0x0E),
    "d": (0x01, 0x01, 0x0F, 0x11, 0x11, 0x11, 0x0F),
    "e": (0x00, 0x00, 0x0E, 0x11, 0x1F, 0x10, 0x0E),
    "f": (0x06, 0x08, 0x1C, 0x08, 0x08, 0x08, 0x08),
    "g": (0x00, 0x00, 0x0F, 0x11, 0x0F, 0x01, 0x0E),
    "h": (0x10, 0x10, 0x1E, 0x11, 0x11, 0x11, 0x11),
    "i": (0x04, 0x00, 0x0C, 0x04, 0x04, 0x04, 0x0E),
    "j": (0x02, 0x00, 0x06, 0x02, 0x02, 0x12, 0x0C),
    "k": (0x10, 0x10, 0x12, 0x14, 0x18, 0x14, 0x12),
    "l": (0x0C, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "m": (0x00, 0x00, 0x1A, 0x15, 0x15, 0x15, 0x15),
    "n": (0x00, 0x00, 0x1E, 0x11, 0x11, 0x11, 0x11),
    "o": (0x00, 0x00, 0x0E, 0x11, 0x11, 0x11, 0x0E),
    "p": (0x00, 0x00, 0x1E, 0x11, 0x1E, 0x10, 0x10),
    "q": (0x00, 0x00, 0x0F, 0x11, 0x0F, 0x01, 0x01),
    "r": (0x00, 0x00, 0x16, 0x19, 0x10, 0x10, 0x10),
    "s": (0x00, 0x00, 0x0F, 0x10, 0x0E, 0x01, 0x1E),
    "t": (0x08, 0x08, 0x1E, 0x08, 0x08, 0x09, 0x06),
    "u": (0x00, 0x00, 0x11, 0x11, 0x11, 0x11, 0x0F),
    "v": (0x00, 0x00, 0x11, 0x11, 0x11, 0x0A, 0x04),
    "w": (0x00, 0x00, 0x11, 0x11, 0x15, 0x15, 0x0A),
    "x": (0x00, 0x00, 0x11, 0x0A, 0x04, 0x0A, 0x11),
    "y": (0x00, 0x00, 0x11, 0x11, 0x0F, 0x01, 0x0E),
    "z": (0x00, 0x00, 0x1F, 0x02, 0x04, 0x08, 0x1F),
    "?": (0x0E, 0x11, 0x01, 0x02, 0x04, 0x00, 0x04),
}


def _blend_rgb(bg: tuple[int, int, int], fg: tuple[int, int, int], alpha: float) -> tuple[int, int, int]:
    """Alpha-blend an RGB foreground over an RGB background."""
    inv = 1.0 - alpha
    return (
        int(bg[0] * inv + fg[0] * alpha + 0.5),
        int(bg[1] * inv + fg[1] * alpha + 0.5),
        int(bg[2] * inv + fg[2] * alpha + 0.5),
    )


class _Canvas:
    """In-memory RGB canvas stored directly with PNG row filter prefixes."""

    def __init__(self, width: int, height: int, bg: tuple[int, int, int]) -> None:
        self.width = width
        self.height = height
        self.row_stride = 1 + width * 3
        row = b"\x00" + bytes(bg) * width
        self.buf = bytearray(row * height)

    def set_pixel(self, x: int, y: int, color: tuple[int, int, int]) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            idx = y * self.row_stride + 1 + x * 3
            self.buf[idx] = color[0]
            self.buf[idx + 1] = color[1]
            self.buf[idx + 2] = color[2]

    def blend_pixel(self, x: int, y: int, color: tuple[int, int, int], alpha: float) -> None:
        if alpha <= 0.0:
            return
        if 0 <= x < self.width and 0 <= y < self.height:
            idx = y * self.row_stride + 1 + x * 3
            if alpha >= 1.0:
                self.buf[idx] = color[0]
                self.buf[idx + 1] = color[1]
                self.buf[idx + 2] = color[2]
            else:
                buf = self.buf
                inv = 1.0 - alpha
                buf[idx] = int(buf[idx] * inv + color[0] * alpha + 0.5)
                buf[idx + 1] = int(buf[idx + 1] * inv + color[1] * alpha + 0.5)
                buf[idx + 2] = int(buf[idx + 2] * inv + color[2] * alpha + 0.5)

    def fill_rect(
        self,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        color: tuple[int, int, int],
        alpha: float = 1.0,
    ) -> None:
        rx0 = max(0, x0)
        ry0 = max(0, y0)
        rx1 = min(self.width - 1, x1)
        ry1 = min(self.height - 1, y1)
        if rx0 > rx1 or ry0 > ry1:
            return

        if alpha >= 1.0:
            row_bytes = bytes(color) * (rx1 - rx0 + 1)
            row_len = len(row_bytes)
            stride = self.row_stride
            buf = self.buf
            for y in range(ry0, ry1 + 1):
                start = y * stride + 1 + rx0 * 3
                buf[start : start + row_len] = row_bytes
        else:
            r, g, b = color
            inv = 1.0 - alpha
            ra = r * alpha + 0.5
            ga = g * alpha + 0.5
            ba = b * alpha + 0.5
            stride = self.row_stride
            buf = self.buf
            for y in range(ry0, ry1 + 1):
                row_base = y * stride + 1
                for x in range(rx0, rx1 + 1):
                    idx = row_base + x * 3
                    buf[idx] = int(buf[idx] * inv + ra)
                    buf[idx + 1] = int(buf[idx + 1] * inv + ga)
                    buf[idx + 2] = int(buf[idx + 2] * inv + ba)

    def draw_rect_border(self, x0: int, y0: int, x1: int, y1: int, color: tuple[int, int, int]) -> None:
        self.fill_rect(x0, y0, x1, y0, color)
        self.fill_rect(x0, y1, x1, y1, color)
        self.fill_rect(x0, y0, x0, y1, color)
        self.fill_rect(x1, y0, x1, y1, color)

    def draw_hline_pattern(
        self,
        x0: int,
        x1: int,
        y: int,
        color: tuple[int, int, int],
        on_len: int,
        off_len: int,
        alpha: float = 1.0,
    ) -> None:
        if not (0 <= y < self.height):
            return
        period = on_len + off_len
        rx0 = max(0, x0)
        rx1 = min(self.width - 1, x1)
        for x in range(rx0, rx1 + 1):
            if ((x - x0) % period) < on_len:
                self.blend_pixel(x, y, color, alpha)

    def draw_vline_pattern(
        self,
        x: int,
        y0: int,
        y1: int,
        color: tuple[int, int, int],
        on_len: int,
        off_len: int,
        alpha: float = 1.0,
    ) -> None:
        if not (0 <= x < self.width):
            return
        period = on_len + off_len
        ry0 = max(0, y0)
        ry1 = min(self.height - 1, y1)
        for y in range(ry0, ry1 + 1):
            if ((y - y0) % period) < on_len:
                self.blend_pixel(x, y, color, alpha)

    def measure_text(self, text: str, scale: int = 2) -> tuple[int, int]:
        if not text:
            return (0, 7 * scale)
        char_w = 5 * scale
        gap = scale
        return (len(text) * (char_w + gap) - gap, 7 * scale)

    def draw_text(
        self,
        x: int,
        y: int,
        text: str,
        color: tuple[int, int, int],
        scale: int = 2,
    ) -> None:
        cursor_x = x
        advance = 6 * scale
        for ch in text:
            glyph = _FONT_5X7.get(ch, _FONT_5X7["?"])
            for row_idx, bits in enumerate(glyph):
                if not bits:
                    continue
                py0 = y + row_idx * scale
                for col_idx in range(5):
                    if bits & (0x10 >> col_idx):
                        px0 = cursor_x + col_idx * scale
                        self.fill_rect(px0, py0, px0 + scale - 1, py0 + scale - 1, color)
            cursor_x += advance

    def draw_text_rotated_ccw(
        self,
        x: int,
        y_bottom: int,
        text: str,
        color: tuple[int, int, int],
        scale: int = 2,
    ) -> None:
        """Draw text rotated 90 degrees counter-clockwise starting at (x, y_bottom)."""
        cursor_y = y_bottom
        advance = 6 * scale
        for ch in text:
            glyph = _FONT_5X7.get(ch, _FONT_5X7["?"])
            for row_idx, bits in enumerate(glyph):
                if not bits:
                    continue
                px0 = x + row_idx * scale
                for col_idx in range(5):
                    if bits & (0x10 >> col_idx):
                        py0 = cursor_y - (col_idx + 1) * scale
                        self.fill_rect(px0, py0, px0 + scale - 1, py0 + scale - 1, color)
            cursor_y -= advance

    def draw_aa_polyline(
        self,
        points: Sequence[tuple[float, float] | None],
        color: tuple[int, int, int],
        radius: float = 0.95,
        alpha: float = 0.92,
        clip_box: tuple[int, int, int, int] = (
            PLOT_LEFT + 1,
            PLOT_TOP + 1,
            PLOT_RIGHT - 1,
            PLOT_BOTTOM - 1,
        ),
    ) -> None:
        """Draw an anti-aliased polyline with gap breaks and seamless joins."""
        cx0, cy0, cx1, cy1 = clip_box
        cov_map: dict[int, float] = {}
        stride = self.row_stride
        edge_r = radius + 0.5
        pad = int(math.ceil(edge_r)) + 1

        def _stamp_dot(px: float, py: float, dot_r: float) -> None:
            er = dot_r + 0.5
            p = int(math.ceil(er))
            ix0 = max(cx0, int(math.floor(px)) - p)
            ix1 = min(cx1, int(math.ceil(px)) + p)
            iy0 = max(cy0, int(math.floor(py)) - p)
            iy1 = min(cy1, int(math.ceil(py)) + p)
            for iy in range(iy0, iy1 + 1):
                dy = iy - py
                row_base = iy * stride + 1
                for ix in range(ix0, ix1 + 1):
                    d = math.hypot(ix - px, dy)
                    cov = er - d
                    if cov > 0.0:
                        if cov > 1.0:
                            cov = 1.0
                        idx = row_base + ix * 3
                        prev = cov_map.get(idx, 0.0)
                        if cov > prev:
                            cov_map[idx] = cov

        def _stamp_segment(x0: float, y0: float, x1: float, y1: float) -> None:
            dx = x1 - x0
            dy = y1 - y0
            len_sq = dx * dx + dy * dy
            if len_sq < 1e-9:
                _stamp_dot(x0, y0, radius)
                return

            inv_len_sq = 1.0 / len_sq
            if abs(dx) >= abs(dy):
                if x0 > x1:
                    x0, y0, x1, y1 = x1, y1, x0, y0
                    dx = -dx
                    dy = -dy
                ix_start = max(cx0, int(math.floor(x0 - edge_r)))
                ix_end = min(cx1, int(math.ceil(x1 + edge_r)))
                slope = dy / dx
                for ix in range(ix_start, ix_end + 1):
                    yc = y0 + max(0.0, min(dx, ix - x0)) * slope
                    iy_start = max(cy0, int(math.floor(yc)) - pad)
                    iy_end = min(cy1, int(math.ceil(yc)) + pad)
                    px_dx = ix - x0
                    for iy in range(iy_start, iy_end + 1):
                        t = (px_dx * dx + (iy - y0) * dy) * inv_len_sq
                        if t < 0.0:
                            t = 0.0
                        elif t > 1.0:
                            t = 1.0
                        d = math.hypot(px_dx - t * dx, (iy - y0) - t * dy)
                        cov = edge_r - d
                        if cov > 0.0:
                            if cov > 1.0:
                                cov = 1.0
                            idx = iy * stride + 1 + ix * 3
                            prev = cov_map.get(idx, 0.0)
                            if cov > prev:
                                cov_map[idx] = cov
            else:
                if y0 > y1:
                    x0, y0, x1, y1 = x1, y1, x0, y0
                    dx = -dx
                    dy = -dy
                iy_start = max(cy0, int(math.floor(y0 - edge_r)))
                iy_end = min(cy1, int(math.ceil(y1 + edge_r)))
                inv_slope = dx / dy
                for iy in range(iy_start, iy_end + 1):
                    xc = x0 + max(0.0, min(dy, iy - y0)) * inv_slope
                    ix_start = max(cx0, int(math.floor(xc)) - pad)
                    ix_end = min(cx1, int(math.ceil(xc)) + pad)
                    py_dy = iy - y0
                    row_base = iy * stride + 1
                    for ix in range(ix_start, ix_end + 1):
                        t = ((ix - x0) * dx + py_dy * dy) * inv_len_sq
                        if t < 0.0:
                            t = 0.0
                        elif t > 1.0:
                            t = 1.0
                        d = math.hypot((ix - x0) - t * dx, py_dy - t * dy)
                        cov = edge_r - d
                        if cov > 0.0:
                            if cov > 1.0:
                                cov = 1.0
                            idx = row_base + ix * 3
                            prev = cov_map.get(idx, 0.0)
                            if cov > prev:
                                cov_map[idx] = cov

        n = len(points)
        for i, pt in enumerate(points):
            if pt is None:
                continue
            prev_pt = points[i - 1] if i > 0 else None
            next_pt = points[i + 1] if i + 1 < n else None
            if next_pt is not None:
                _stamp_segment(pt[0], pt[1], next_pt[0], next_pt[1])
            elif prev_pt is None:
                # Isolated valid sample: draw a crisp visible marker
                _stamp_dot(pt[0], pt[1], max(radius + 1.1, 2.0))

        # Apply blended coverage once per pixel for clean joins
        r, g, b = color
        buf = self.buf
        for idx, cov in cov_map.items():
            eff = cov * alpha
            if eff >= 1.0:
                buf[idx] = r
                buf[idx + 1] = g
                buf[idx + 2] = b
            else:
                inv = 1.0 - eff
                buf[idx] = int(buf[idx] * inv + r * eff + 0.5)
                buf[idx + 1] = int(buf[idx + 1] * inv + g * eff + 0.5)
                buf[idx + 2] = int(buf[idx + 2] * inv + b * eff + 0.5)

    def to_png_bytes(self) -> bytes:
        """Encode the canvas as a valid 8-bit RGB PNG byte string."""

        def _chunk(chunk_type: bytes, data: bytes) -> bytes:
            crc = zlib.crc32(chunk_type)
            crc = zlib.crc32(data, crc) & 0xFFFFFFFF
            return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

        ihdr = struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0)
        idat = zlib.compress(self.buf, level=6)
        return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _to_utc(dt: datetime) -> datetime:
    """Normalize a datetime object to timezone-aware UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _sanitize_period(period_file: object) -> str:
    """Sanitize period_file into a safe, bounded printable ASCII label."""
    if period_file is None:
        return "unknown"
    text = "".join(ch for ch in str(period_file) if 32 <= ord(ch) <= 126).strip()
    if not text:
        return "unknown"
    return text[:32]


# Safe UTC epoch bounds supported by datetime.fromtimestamp
_MIN_EPOCH = datetime(1, 1, 1, tzinfo=timezone.utc).timestamp()
_MAX_EPOCH = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc).timestamp()


def _flux_to_y(flux: object) -> float | None:
    """Map a positive finite flux value to plot Y coordinate, or None on invalid."""
    if flux is None or isinstance(flux, bool):
        return None
    try:
        val = float(flux)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    log_v = math.log10(val)
    if log_v < LOG_Y_MIN:
        log_v = LOG_Y_MIN
    elif log_v > LOG_Y_MAX:
        log_v = LOG_Y_MAX
    frac = (log_v - LOG_Y_MIN) / LOG_Y_SPAN
    return PLOT_BOTTOM - frac * PLOT_HEIGHT


def _log_decade_to_y(exponent: int) -> int:
    """Exact integer Y coordinate for a power-of-10 decade line."""
    frac = (exponent - LOG_Y_MIN) / LOG_Y_SPAN
    return int(round(PLOT_BOTTOM - frac * PLOT_HEIGHT))


def _compute_x_ticks(t_min: float, t_max: float) -> list[float]:
    """Choose 5 to 6 clean UTC tick positions across [t_min, t_max] in O(1) time."""
    span = t_max - t_min
    if span <= 0.0:
        return [t_min]

    for step in _NICE_TICK_STEPS:
        first = math.ceil(t_min / step) * step
        if first > t_max + 1e-6:
            continue
        count = int((t_max + 1e-6 - first) // step) + 1
        if 5 <= count <= 6:
            return [first + i * step for i in range(count)]

    # Second pass: accept 4 or 7 nice ticks if spacing stays wide (>= 110 px)
    for step in _NICE_TICK_STEPS:
        first = math.ceil(t_min / step) * step
        if first > t_max + 1e-6:
            continue
        count = int((t_max + 1e-6 - first) // step) + 1
        if 4 <= count <= 7:
            min_px = (step / span) * PLOT_WIDTH
            if min_px >= 110.0:
                return [first + i * step for i in range(count)]

    # Fallback: 5 evenly spaced ticks
    return [t_min + span * (i / 4.0) for i in range(5)]


def _decimate_series(
    points: list[tuple[float, float] | None],
) -> list[tuple[float, float] | None]:
    """Preserve peaks, troughs, endpoints, and gaps while capping sub-pixel density."""
    if len(points) <= PLOT_WIDTH * 2:
        return points

    out: list[tuple[float, float] | None] = []
    bucket_col: int | None = None
    bucket_pts: list[tuple[float, float]] = []

    def _flush_bucket() -> None:
        if not bucket_pts:
            return
        if len(bucket_pts) <= 4:
            out.extend(bucket_pts)
            return
        min_idx = min(range(len(bucket_pts)), key=lambda idx: bucket_pts[idx][1])
        max_idx = max(range(len(bucket_pts)), key=lambda idx: bucket_pts[idx][1])
        # Emit first, then min/max in chronological order, then last
        ordered_indices = sorted({0, min_idx, max_idx, len(bucket_pts) - 1})
        for idx in ordered_indices:
            out.append(bucket_pts[idx])

    for pt in points:
        if pt is None:
            _flush_bucket()
            bucket_pts = []
            bucket_col = None
            if not out or out[-1] is not None:
                out.append(None)
            continue
        col = int(pt[0] * 2.0)  # Half-pixel buckets
        if bucket_col is None or col != bucket_col:
            _flush_bucket()
            bucket_pts = [pt]
            bucket_col = col
        else:
            bucket_pts.append(pt)

    _flush_bucket()
    return out


def render_xray_chart(
    timestamps: Sequence[datetime],
    flux_short: Sequence[float | None],
    flux_long: Sequence[float | None],
    period_file: str,
) -> io.BytesIO:
    """Render a GOES Solar X-Ray Flux chart to PNG bytes in an io.BytesIO buffer.

    Args:
        timestamps: Sequence of datetime objects (UTC or timezone-aware).
        flux_short: Sequence of short-wavelength (0.05-0.4 nm) flux values or None.
        flux_long: Sequence of long-wavelength (0.1-0.8 nm) flux values or None.
        period_file: Period label displayed in the chart title (e.g. '6-hour').

    Returns:
        io.BytesIO positioned at byte 0 containing the encoded PNG image.
    """
    canvas = _Canvas(WIDTH, HEIGHT, COLOR_BG)
    period_label = _sanitize_period(period_file)

    # Normalize and sort valid timestamp records
    ts_list = list(timestamps) if timestamps is not None else []
    short_list = list(flux_short) if flux_short is not None else []
    long_list = list(flux_long) if flux_long is not None else []

    records: list[tuple[float, float | None, float | None]] = []
    for idx, dt in enumerate(ts_list):
        if not isinstance(dt, datetime):
            continue
        epoch = _to_utc(dt).timestamp()
        if not math.isfinite(epoch):
            continue
        s_val = short_list[idx] if idx < len(short_list) else None
        l_val = long_list[idx] if idx < len(long_list) else None
        records.append((epoch, _flux_to_y(s_val), _flux_to_y(l_val)))

    records.sort(key=lambda item: item[0])

    # Determine X-axis time span (gracefully handle empty or zero-span inputs)
    if records:
        t_min = records[0][0]
        t_max = records[-1][0]
        if t_max <= t_min:
            # Single timestamp or identical timestamps: center in a 1-hour window
            # clamped to valid UTC datetime bounds.
            t_min = max(_MIN_EPOCH, t_min - 1800.0)
            t_max = min(_MAX_EPOCH, t_max + 1800.0)
            if t_max <= t_min:
                if t_min <= _MIN_EPOCH:
                    t_max = min(_MAX_EPOCH, t_min + 3600.0)
                else:
                    t_min = max(_MIN_EPOCH, t_max - 3600.0)
    else:
        now_utc = datetime.now(timezone.utc)
        t_max = now_utc.timestamp()
        t_min = (now_utc - timedelta(hours=6)).timestamp()

    t_span = t_max - t_min

    # Fill plot area
    canvas.fill_rect(PLOT_LEFT, PLOT_TOP, PLOT_RIGHT, PLOT_BOTTOM, COLOR_PLOT_BG)

    # Subtle dotted horizontal and vertical grid (#7289DA at 20% alpha)
    grid_color = _blend_rgb(COLOR_PLOT_BG, COLOR_GRID, 0.20)
    for exp in range(int(LOG_Y_MIN) + 1, int(LOG_Y_MAX)):
        gy = _log_decade_to_y(exp)
        canvas.draw_hline_pattern(PLOT_LEFT + 1, PLOT_RIGHT - 1, gy, grid_color, on_len=2, off_len=4)

    x_ticks = _compute_x_ticks(t_min, t_max)
    tick_xs: list[tuple[int, float]] = []
    for tick_ts in x_ticks:
        frac = (tick_ts - t_min) / t_span
        tx = int(round(PLOT_LEFT + frac * PLOT_WIDTH))
        if PLOT_LEFT <= tx <= PLOT_RIGHT:
            tick_xs.append((tx, tick_ts))
            if PLOT_LEFT < tx < PLOT_RIGHT:
                canvas.draw_vline_pattern(tx, PLOT_TOP + 1, PLOT_BOTTOM - 1, grid_color, on_len=2, off_len=4)

    # Dashed horizontal NOAA flare-class threshold lines
    for exp, flare_char, flare_color in FLARE_THRESHOLDS:
        fy = _log_decade_to_y(exp)
        line_color = _blend_rgb(COLOR_PLOT_BG, flare_color, 0.60)
        canvas.draw_hline_pattern(PLOT_LEFT + 1, PLOT_RIGHT - 1, fy, line_color, on_len=8, off_len=6)

    # Map series to screen coordinates and draw anti-aliased polylines
    long_pts: list[tuple[float, float] | None] = []
    short_pts: list[tuple[float, float] | None] = []
    has_any_valid_point = False

    for epoch, sy, ly in records:
        x_coord = PLOT_LEFT + ((epoch - t_min) / t_span) * PLOT_WIDTH
        if ly is not None:
            long_pts.append((x_coord, ly))
            has_any_valid_point = True
        else:
            long_pts.append(None)

        if sy is not None:
            short_pts.append((x_coord, sy))
            has_any_valid_point = True
        else:
            short_pts.append(None)

    if long_pts:
        canvas.draw_aa_polyline(_decimate_series(long_pts), COLOR_LONG, radius=0.95, alpha=0.92)
    if short_pts:
        canvas.draw_aa_polyline(_decimate_series(short_pts), COLOR_SHORT, radius=0.95, alpha=0.92)

    # Crisp colored flare-class labels inside left edge (drawn above data lines)
    for exp, flare_char, flare_color in FLARE_THRESHOLDS:
        fy = _log_decade_to_y(exp)
        lx = PLOT_LEFT + 12
        ly = fy - 18
        canvas.fill_rect(lx - 3, ly - 2, lx + 12, ly + 15, COLOR_PLOT_BG, alpha=0.75)
        canvas.draw_text(lx, ly, flare_char, flare_color, scale=2)

    if not has_any_valid_point:
        empty_msg = "No valid X-ray flux data"
        msg_w, msg_h = canvas.measure_text(empty_msg, scale=2)
        mx = PLOT_LEFT + (PLOT_WIDTH - msg_w) // 2
        my = PLOT_TOP + (PLOT_HEIGHT - msg_h) // 2
        canvas.draw_text(mx, my, empty_msg, COLOR_MUTED, scale=2)

    # Crisp top-left legend box (#23272A fill, #7289DA border) positioned above 1e-3
    legend_x0 = PLOT_LEFT + 12
    legend_y0 = PLOT_TOP + 10
    swatch_w = 24
    pad_x = 10
    pad_y = 8
    text_long = "0.1-0.8 nm"
    text_short = "0.05-0.4 nm"
    tw_long, th = canvas.measure_text(text_long, scale=2)
    tw_short, _ = canvas.measure_text(text_short, scale=2)
    legend_w = pad_x + swatch_w + 8 + tw_long + 22 + swatch_w + 8 + tw_short + pad_x
    legend_h = pad_y * 2 + th
    legend_x1 = legend_x0 + legend_w
    legend_y1 = legend_y0 + legend_h

    canvas.fill_rect(legend_x0, legend_y0, legend_x1, legend_y1, COLOR_PLOT_BG, alpha=0.88)
    canvas.draw_rect_border(legend_x0, legend_y0, legend_x1, legend_y1, COLOR_GRID)

    cy = legend_y0 + legend_h // 2
    sx1 = legend_x0 + pad_x
    canvas.fill_rect(sx1, cy - 1, sx1 + swatch_w - 1, cy + 1, COLOR_LONG)
    canvas.draw_text(sx1 + swatch_w + 8, legend_y0 + pad_y, text_long, COLOR_WHITE, scale=2)

    sx2 = sx1 + swatch_w + 8 + tw_long + 22
    canvas.fill_rect(sx2, cy - 1, sx2 + swatch_w - 1, cy + 1, COLOR_SHORT)
    canvas.draw_text(sx2 + swatch_w + 8, legend_y0 + pad_y, text_short, COLOR_WHITE, scale=2)

    # Crisp plot border (#FFFFFF)
    canvas.draw_rect_border(PLOT_LEFT, PLOT_TOP, PLOT_RIGHT, PLOT_BOTTOM, COLOR_WHITE)

    # Y-axis decade ticks and labels (1e-9 .. 1e-2)
    for exp in range(int(LOG_Y_MIN), int(LOG_Y_MAX) + 1):
        ty = _log_decade_to_y(exp)
        canvas.fill_rect(PLOT_LEFT - 6, ty, PLOT_LEFT - 1, ty, COLOR_WHITE)
        label = f"1e{exp}"
        lw, lh = canvas.measure_text(label, scale=2)
        canvas.draw_text(PLOT_LEFT - 11 - lw, ty - lh // 2, label, COLOR_WHITE, scale=2)

    # Rotated Y-axis title ("Watts/m^2") centered vertically on left margin
    y_title = "Watts/m^2"
    yt_w, yt_h = canvas.measure_text(y_title, scale=2)
    y_title_x = 20
    y_title_y_bottom = PLOT_TOP + (PLOT_HEIGHT + yt_w) // 2
    canvas.draw_text_rotated_ccw(y_title_x, y_title_y_bottom, y_title, COLOR_WHITE, scale=2)

    # X-axis ticks and two-line UTC labels (%m/%d above %H:%M)
    for tx, tick_ts in tick_xs:
        try:
            dt_utc = datetime.fromtimestamp(tick_ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            continue
        canvas.fill_rect(tx, PLOT_BOTTOM + 1, tx, PLOT_BOTTOM + 6, COLOR_WHITE)
        line1 = dt_utc.strftime("%m/%d")
        line2 = dt_utc.strftime("%H:%M")
        w1, h1 = canvas.measure_text(line1, scale=2)
        w2, _ = canvas.measure_text(line2, scale=2)
        x1 = max(2, min(WIDTH - w1 - 2, tx - w1 // 2))
        x2 = max(2, min(WIDTH - w2 - 2, tx - w2 // 2))
        canvas.draw_text(x1, PLOT_BOTTOM + 12, line1, COLOR_WHITE, scale=2)
        canvas.draw_text(x2, PLOT_BOTTOM + 12 + h1 + 5, line2, COLOR_WHITE, scale=2)

    # X-axis title ("Time (UTC)")
    x_title = "Time (UTC)"
    xt_w, _ = canvas.measure_text(x_title, scale=2)
    canvas.draw_text(
        PLOT_LEFT + (PLOT_WIDTH - xt_w) // 2,
        PLOT_BOTTOM + 58,
        x_title,
        COLOR_WHITE,
        scale=2,
    )

    # Top title (scale 3 for crisp headline; fallback to scale 2 if unusually long)
    title = f"GOES Solar X-Ray Flux ({period_label})"
    title_scale = 3
    title_w, title_h = canvas.measure_text(title, scale=title_scale)
    if title_w > WIDTH - 40:
        title_scale = 2
        title_w, title_h = canvas.measure_text(title, scale=title_scale)
    title_x = (WIDTH - title_w) // 2
    title_y = (PLOT_TOP - title_h) // 2
    canvas.draw_text(title_x, title_y, title, COLOR_WHITE, scale=title_scale)

    buf = io.BytesIO(canvas.to_png_bytes())
    buf.seek(0)
    return buf
