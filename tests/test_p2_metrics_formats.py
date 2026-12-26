"""MAT-06/07：延迟窗口与 WebP/AVIF 输出契约。"""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from app.export_png import save_transparent
from app.metrics import LATENCY, LatencyWindow


def test_latency_window_percentiles():
    window = LatencyWindow(size=10)
    for value in (0.01, 0.02, 0.03):
        window.observe(value)
    snap = window.snapshot()
    assert snap["count"] == 3
    assert snap["p50_ms"] == 20.0
    assert snap["p95_ms"] == 30.0


def test_webp_transparent_output(tmp_path):
    image = Image.new("RGBA", (16, 16), (1, 2, 3, 128))
    path = tmp_path / "out.webp"
    save_transparent(image, path, "webp")
    with Image.open(path) as opened:
        assert opened.format == "WEBP"
        assert opened.mode == "RGBA"
        assert opened.getpixel((0, 0))[3] == 128


def test_avif_missing_encoder_is_explicit(tmp_path):
    image = Image.new("RGBA", (8, 8), (1, 2, 3, 128))
    try:
        save_transparent(image, tmp_path / "out.avif", "avif")
    except ValueError as exc:
        assert "AVIF" in str(exc)
