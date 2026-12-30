# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Unit tests for the pure-Python stdlib GOES Solar X-Ray Flux PNG chart renderer."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import math
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

from utils.xray_chart import (
    COLOR_BG,
    COLOR_LONG,
    COLOR_PLOT_BG,
    COLOR_SHORT,
    FLARE_THRESHOLDS,
    HEIGHT,
    PLOT_BOTTOM,
    PLOT_LEFT,
    PLOT_RIGHT,
    PLOT_TOP,
    WIDTH,
    render_xray_chart,
)

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
BOT_ROOT = Path(__file__).resolve().parents[2] / "penguin-overlord"


def _parse_png(raw: bytes) -> tuple[int, int, int, int, list[tuple[bytes, bytes]], bytearray]:
    """Parse and validate a PNG byte stream (signature, CRCs, IHDR, IDAT, IEND)."""
    assert raw.startswith(PNG_SIGNATURE), "Missing PNG signature"
    pos = len(PNG_SIGNATURE)
    chunks: list[tuple[bytes, bytes]] = []
    idat_parts: list[bytes] = []

    while pos < len(raw):
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        pos += 4
        chunk_type = raw[pos : pos + 4]
        pos += 4
        data = raw[pos : pos + length]
        pos += length
        crc_actual = struct.unpack(">I", raw[pos : pos + 4])[0]
        pos += 4

        crc_expected = zlib.crc32(data, zlib.crc32(chunk_type)) & 0xFFFFFFFF
        assert crc_actual == crc_expected, f"CRC mismatch in chunk {chunk_type!r}"
        chunks.append((chunk_type, data))
        if chunk_type == b"IDAT":
            idat_parts.append(data)

    assert pos == len(raw)
    assert chunks[0][0] == b"IHDR"
    assert chunks[-1][0] == b"IEND"
    assert chunks[-1][1] == b""

    width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", chunks[0][1])
    assert (comp, filt, interlace) == (0, 0, 0)

    decompressed = bytearray(zlib.decompress(b"".join(idat_parts)))
    expected_len = height * (1 + width * 3)
    assert len(decompressed) == expected_len
    return width, height, bit_depth, color_type, chunks, decompressed


def _pixel(pixels: bytearray, width: int, x: int, y: int) -> tuple[int, int, int]:
    stride = 1 + width * 3
    idx = y * stride + 1 + x * 3
    return (pixels[idx], pixels[idx + 1], pixels[idx + 2])


def _region_colors(pixels: bytearray, width: int, x0: int, y0: int, x1: int, y1: int) -> set[tuple[int, int, int]]:
    stride = 1 + width * 3
    found: set[tuple[int, int, int]] = set()
    for y in range(y0, y1 + 1):
        row_base = y * stride + 1
        for x in range(x0, x1 + 1):
            idx = row_base + x * 3
            found.add((pixels[idx], pixels[idx + 1], pixels[idx + 2]))
    return found


def _has_close_color(
    colors: set[tuple[int, int, int]],
    target: tuple[int, int, int],
    tolerance: int = 24,
) -> bool:
    tr, tg, tb = target
    return any(abs(r - tr) <= tolerance and abs(g - tg) <= tolerance and abs(b - tb) <= tolerance for r, g, b in colors)


def _sample_series(count: int = 60, step_minutes: int = 6):
    start = datetime(2026, 12, 29, 18, 0, tzinfo=timezone.utc)
    ts = [start + timedelta(minutes=i * step_minutes) for i in range(count)]
    flux_long = [2e-6 * (1.0 + 4.0 * math.exp(-((i - count // 2) ** 2) / 30.0)) for i in range(count)]
    flux_short = [v * 0.15 for v in flux_long]
    return ts, flux_short, flux_long


def test_png_structure_and_dimensions():
    ts, flux_short, flux_long = _sample_series()
    buf = render_xray_chart(ts, flux_short, flux_long, "6-hour")

    assert isinstance(buf, io.BytesIO)
    assert buf.tell() == 0

    raw = buf.getvalue()
    width, height, bit_depth, color_type, chunks, pixels = _parse_png(raw)
    assert width == WIDTH == 1200
    assert height == HEIGHT == 600
    assert bit_depth == 8
    assert color_type == 2
    assert any(ctype == b"IDAT" for ctype, _ in chunks)

    # Every scanline uses PNG filter type 0 (None)
    stride = 1 + width * 3
    for y in range(height):
        assert pixels[y * stride] == 0

    # Background corner and plot interior colors
    assert _pixel(pixels, width, 2, 2) == COLOR_BG
    assert _pixel(pixels, width, PLOT_RIGHT - 5, PLOT_TOP + 5) == COLOR_PLOT_BG


def test_series_and_flare_class_colors_present():
    ts, flux_short, flux_long = _sample_series()
    raw = render_xray_chart(ts, flux_short, flux_long, "6-hour").getvalue()
    width, _height, *_rest, pixels = _parse_png(raw)

    # Check plot interior (excluding the top-left legend band) for both series colors
    data_colors = _region_colors(pixels, width, PLOT_LEFT + 50, PLOT_TOP + 60, PLOT_RIGHT - 10, PLOT_BOTTOM - 10)
    assert _has_close_color(data_colors, COLOR_LONG), "Long-wavelength series color missing"
    assert _has_close_color(data_colors, COLOR_SHORT), "Short-wavelength series color missing"

    # Check full plot interior for all four NOAA flare-class label colors (B, C, M, X)
    plot_colors = _region_colors(pixels, width, PLOT_LEFT + 1, PLOT_TOP + 1, PLOT_RIGHT - 1, PLOT_BOTTOM - 1)
    for _exp, flare_name, flare_color in FLARE_THRESHOLDS:
        assert flare_color in plot_colors, f"Flare class {flare_name} color {flare_color} missing"


def test_gap_breaking_on_none_non_positive_nan_and_inf():
    start = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    ts = [start + timedelta(minutes=i * 10) for i in range(13)]
    # Left segment (indices 0..3), wide invalid gap (indices 4..8), right segment (indices 9..12)
    flux_long = [
        3e-5,
        3e-5,
        3e-5,
        3e-5,
        None,
        0.0,
        -1e-5,
        float("nan"),
        float("inf"),
        3e-5,
        3e-5,
        3e-5,
        3e-5,
    ]
    flux_short = [
        3e-7,
        3e-7,
        3e-7,
        3e-7,
        float("-inf"),
        None,
        -5e-8,
        0.0,
        float("nan"),
        3e-7,
        3e-7,
        3e-7,
        3e-7,
    ]

    raw = render_xray_chart(ts, flux_short, flux_long, "6-hour").getvalue()
    width, _height, *_rest, pixels = _parse_png(raw)

    # Middle of the gap (index 6 of 12 -> x = midpoint of plot) must NOT contain series lines
    mid_x = (PLOT_LEFT + PLOT_RIGHT) // 2
    gap_strip = _region_colors(pixels, width, mid_x - 10, PLOT_TOP + 60, mid_x + 10, PLOT_BOTTOM - 10)
    assert not _has_close_color(gap_strip, COLOR_LONG, tolerance=30), "Long line bridged gap"
    assert not _has_close_color(gap_strip, COLOR_SHORT, tolerance=30), "Short line bridged gap"

    # Left and right segments must still be rendered
    left_x = PLOT_LEFT + (PLOT_RIGHT - PLOT_LEFT) // 6
    left_strip = _region_colors(pixels, width, left_x - 10, PLOT_TOP + 60, left_x + 10, PLOT_BOTTOM - 10)
    assert _has_close_color(left_strip, COLOR_LONG)
    assert _has_close_color(left_strip, COLOR_SHORT)


@pytest.mark.parametrize("period_file", ["6-hour", "1-day", "3-day", "7-day"])
def test_all_four_periods_render_cleanly(period_file: str):
    hours = {"6-hour": 6, "1-day": 24, "3-day": 72, "7-day": 168}[period_file]
    start = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
    count = 120
    step_sec = (hours * 3600) / (count - 1)
    ts = [start + timedelta(seconds=i * step_sec) for i in range(count)]
    flux_long = [1e-6 * (10.0 ** (2.5 * abs(math.sin(i / 15.0)))) for i in range(count)]
    flux_short = [v * 0.2 for v in flux_long]

    raw = render_xray_chart(ts, flux_short, flux_long, period_file).getvalue()
    width, height, *_ = _parse_png(raw)
    assert (width, height) == (1200, 600)


def test_edge_case_empty_and_all_none_inputs():
    for ts, fs, fl in [
        ([], [], []),
        ([datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc)], [None], [None]),
        (
            [
                datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc),
                datetime(2026, 12, 29, 1, 0, tzinfo=timezone.utc),
            ],
            [0.0, float("nan")],
            [-1.0, None],
        ),
    ]:
        raw = render_xray_chart(ts, fs, fl, "6-hour").getvalue()
        width, height, *_ = _parse_png(raw)
        assert (width, height) == (1200, 600)


def test_edge_case_single_point_and_identical_timestamps():
    t0 = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)

    # Single point should render a visible marker centered horizontally
    raw_single = render_xray_chart([t0], [2e-7], [5e-5], "6-hour").getvalue()
    width, height, *_rest, pixels = _parse_png(raw_single)
    assert (width, height) == (1200, 600)
    mid_x = (PLOT_LEFT + PLOT_RIGHT) // 2
    center_strip = _region_colors(pixels, width, mid_x - 8, PLOT_TOP + 60, mid_x + 8, PLOT_BOTTOM - 10)
    assert _has_close_color(center_strip, COLOR_LONG)
    assert _has_close_color(center_strip, COLOR_SHORT)

    # Identical timestamps must not divide by zero
    raw_ident = render_xray_chart([t0, t0, t0], [1e-7, 2e-7, 3e-7], [1e-5, 2e-5, 3e-5], "1-day").getvalue()
    w2, h2, *_ = _parse_png(raw_ident)
    assert (w2, h2) == (1200, 600)


def test_out_of_range_flux_clamping_and_weird_inputs():
    start = datetime(2026, 12, 29, 0, 0)  # Intentionally naive datetime
    ts = [start + timedelta(minutes=i * 30) for i in range(6)]
    # Values far below 1e-9 and far above 1e-2, plus mismatched list lengths and bool/str
    flux_long = [1e-15, 1e-12, 1e-1, 10.0, True, "bad"]
    flux_short = [1e-20, 1e5]

    raw = render_xray_chart(ts, flux_short, flux_long, "  \x006-hour\n\t" + "x" * 100).getvalue()
    width, height, *_rest, pixels = _parse_png(raw)
    assert (width, height) == (1200, 600)
    # Plot border remains intact and canvas outside plot stays untouched by clamped data
    assert _pixel(pixels, width, 2, 2) == COLOR_BG
    assert _pixel(pixels, width, PLOT_LEFT, PLOT_TOP) == (255, 255, 255)


def test_high_density_7day_preserves_flare_spike():
    start = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
    count = 10080
    ts = [start + timedelta(minutes=i) for i in range(count)]
    flux_long = [2e-6] * count
    flux_short = [3e-7] * count
    # Single sharp M5 spike in the middle of a 7-day dataset
    flux_long[5040] = 5e-4
    flux_short[5040] = 1e-4

    raw = render_xray_chart(ts, flux_short, flux_long, "7-day").getvalue()
    width, height, *_rest, pixels = _parse_png(raw)
    assert (width, height) == (1200, 600)

    # M5 (5e-4) sits between 1e-4 (y=190) and 1e-3 (y=127) at horizontal midpoint
    mid_x = (PLOT_LEFT + PLOT_RIGHT) // 2
    spike_region = _region_colors(pixels, width, mid_x - 8, 135, mid_x + 8, 185)
    assert _has_close_color(spike_region, COLOR_LONG), "Decimation lost narrow M-class spike"


def test_thread_safety_stateless_rendering():
    ts, flux_short, flux_long = _sample_series()
    expected = render_xray_chart(ts, flux_short, flux_long, "6-hour").getvalue()

    def _run(_idx: int) -> bytes:
        return render_xray_chart(ts, flux_short, flux_long, "6-hour").getvalue()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_run, range(8)))

    assert all(res == expected for res in results)


def test_solar_embed_imports_without_matplotlib():
    """Verify utils.solar_embed imports and renders cleanly with matplotlib blocked."""
    code = (
        "import sys\n"
        "from datetime import datetime, timezone\n"
        "class _BlockMatplotlib:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'matplotlib' or fullname.startswith('matplotlib.'):\n"
        "            raise ModuleNotFoundError('matplotlib intentionally blocked')\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockMatplotlib())\n"
        f"sys.path.insert(0, {str(BOT_ROOT)!r})\n"
        "import utils.solar_embed as se\n"
        "assert 'matplotlib' not in sys.modules\n"
        "assert not hasattr(se, '_plot_lock')\n"
        "buf = se.render_xray_chart([datetime(2026, 12, 29, tzinfo=timezone.utc)], [1e-7], [2e-6], '6-hour')\n"
        "assert buf.read(8) == b'\\x89PNG\\r\\n\\x1a\\n'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Import failed without matplotlib:\n{proc.stderr}"
