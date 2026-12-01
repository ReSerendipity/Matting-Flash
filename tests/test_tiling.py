"""自动重叠分块契约：纯布局/权重、fake 前向与阈值分支。"""
from __future__ import annotations

import numpy as np
import pytest
from PIL import Image
from runtime_fakes import FakeModel, FakeTensor, FakeTorch, FakeTransforms

from app import config
from app.adapter import infer_tile_target_size
from app.tiling import blend_weights, iter_tile_boxes, tile_layout

SIZES = [
    (2219, 2600),
    (4096, 4096),
    (4096, 64),
    (64, 4096),
    (2048, 2048),
    (2049, 2049),
]


class RecordingModel(FakeModel):
    def __init__(self, *, constant: float | None = None) -> None:
        super().__init__()
        self.input_sizes: list[tuple[int, int]] = []
        self.constant = constant

    def __call__(self, x):
        self.input_sizes.append((x.shape[-1], x.shape[-2]))
        if self.constant is None:
            return super().__call__(x)
        th, tw = x.shape[-2:]
        logit = np.float32(np.log(self.constant / (1.0 - self.constant)))
        return [FakeTensor(np.full((1, 1, th, tw), logit, dtype=np.float32))]


@pytest.fixture
def fake_adapter(monkeypatch, tmp_path):
    import app.adapter as mod

    weights = tmp_path / "weights"
    weights.mkdir()
    (weights / "model.safetensors").write_bytes(b"fake-weights")
    monkeypatch.setattr(config, "WEIGHTS_DIR", weights)
    monkeypatch.setattr(config, "INFER_SIZE", 1024)
    monkeypatch.setattr(config, "TILING_THRESHOLD", 2048)
    monkeypatch.setattr(config, "TILE_SIZE", 1024)
    monkeypatch.setattr(config, "TILE_OVERLAP", 128)
    monkeypatch.setattr(mod, "_load_runtime", lambda: (FakeTorch(), FakeTransforms))
    builds: list[FakeModel] = []

    def build():
        model = RecordingModel()
        builds.append(model)
        return model

    monkeypatch.setattr(mod, "_build_model", build)
    return mod.BiRefNetAdapter(), builds


@pytest.mark.parametrize(
    "length,tile_size,overlap",
    [(100, 31, 0), (100, 32, -1), (100, 32, 32), (100, 32, 33), (-1, 32, 0)],
)
def test_tile_layout_rejects_invalid_values(length, tile_size, overlap):
    with pytest.raises(ValueError):
        tile_layout(length, tile_size, overlap)


def test_tile_layout_empty_and_small():
    assert tile_layout(0, 1024, 128) == []
    assert tile_layout(64, 1024, 128) == [(0, 64)]


@pytest.mark.parametrize("width,height", SIZES)
def test_layout_full_coverage_bounds_and_stable_row_major_order(width, height):
    boxes = list(iter_tile_boxes(width, height, 1024, 128))
    assert boxes == list(iter_tile_boxes(width, height, 1024, 128))
    assert boxes == [
        (x0, y0, x1, y1)
        for y0, y1 in tile_layout(height, 1024, 128)
        for x0, x1 in tile_layout(width, 1024, 128)
    ]

    cover_x = np.zeros(width, dtype=np.uint8)
    cover_y = np.zeros(height, dtype=np.uint8)
    for x0, y0, x1, y1 in boxes:
        assert 0 <= x0 < x1 <= width
        assert 0 <= y0 < y1 <= height
        assert x1 - x0 <= 1024 and y1 - y0 <= 1024
        cover_x[x0:x1] += 1
        cover_y[y0:y1] += 1
    assert np.all(cover_x > 0) and np.all(cover_y > 0)
    assert boxes[0][:2] == (0, 0)
    assert boxes[-1][2:] == (width, height)


def test_blend_weights_edges_pure_region_and_zero_overlap():
    edge = blend_weights(4, 4, 0, 0, 4, 4, 8, 8, 2)
    assert edge.dtype == np.float32
    assert np.all(edge[0, :] == 1.0) and np.all(edge[:, 0] == 1.0)
    assert np.all(edge[2, 2] == 1.0)
    assert np.allclose(edge[1, -2:], [1.0, 0.0])
    bottom_right = blend_weights(4, 4, 4, 4, 8, 8, 8, 8, 2)
    assert np.all(bottom_right[-1, :] == 1.0) and np.all(bottom_right[:, -1] == 1.0)

    inner = blend_weights(6, 6, 2, 2, 8, 8, 10, 10, 2)
    assert np.allclose(inner[2, :], [0.0, 1.0, 1.0, 1.0, 1.0, 0.0])
    assert np.allclose(inner[:, 2], [0.0, 1.0, 1.0, 1.0, 1.0, 0.0])
    assert np.allclose(inner[2, -2:], [1.0, 0.0])
    assert np.allclose(inner[-2:, 2], [1.0, 0.0])
    assert np.all(inner[2:4, 2:4] == 1.0)
    assert np.all(blend_weights(6, 6, 2, 2, 8, 8, 10, 10, 0) == 1.0)


@pytest.mark.parametrize("width,height", SIZES)
def test_blend_weight_sum_has_no_gaps(width, height):
    weight_sum = np.zeros((height, width), dtype=np.float32)
    for x0, y0, x1, y1 in iter_tile_boxes(width, height, 1024, 128):
        weights = blend_weights(x1 - x0, y1 - y0, x0, y0, x1, y1, width, height, 128)
        assert weights.dtype == np.float32
        assert np.all(np.isfinite(weights)) and np.all(weights >= 0.0)
        weight_sum[y0:y1, x0:x1] += weights
    assert np.all(weight_sum > 0.0)


@pytest.mark.parametrize(
    "width,height,expected",
    [
        (512, 600, (512, 576)),
        (600, 512, (576, 512)),
        (4096, 64, (1024, 32)),
        (64, 4096, (32, 1024)),
        (1000, 100, (992, 96)),
    ],
)
def test_tile_target_size_preserves_aspect_alignment_and_limit(width, height, expected):
    assert infer_tile_target_size(width, height) == expected
    tw, th = infer_tile_target_size(width, height, 1000)
    assert max(tw, th) <= 1000
    assert tw >= 32 and th >= 32 and tw % 32 == 0 and th % 32 == 0


@pytest.mark.parametrize("size", [(2219, 2600), (4096, 4096), (4096, 64), (64, 4096)])
def test_constant_alpha_survives_float_tile_fusion(monkeypatch, tmp_path, fake_adapter, size):
    adapter, builds = fake_adapter
    model = RecordingModel(constant=0.37)
    builds.clear()
    import app.adapter as mod

    monkeypatch.setattr(mod, "_build_model", lambda: model)
    alpha = adapter.predict(Image.new("RGB", size, (10, 20, 30)), tiled=True)
    expected_tiles = len(list(iter_tile_boxes(size[0], size[1], 1024, 128)))
    assert len(model.input_sizes) == expected_tiles
    assert all(max(tw, th) <= 1024 for tw, th in model.input_sizes)
    assert all(tw % 32 == 0 and th % 32 == 0 for tw, th in model.input_sizes)
    assert alpha.shape == (size[1], size[0])
    assert alpha.dtype == np.float32
    assert np.all(np.isfinite(alpha))
    assert float(alpha.min()) >= 0.0 and float(alpha.max()) <= 1.0
    assert np.allclose(alpha, 0.37, atol=1e-6)


def test_auto_threshold_forced_whole_and_single_model_load(fake_adapter):
    adapter, builds = fake_adapter

    small = adapter.predict(Image.new("RGB", (512, 600)))
    assert small.shape == (600, 512)
    assert builds[0].input_sizes == [(1024, 1024)]

    at_threshold = adapter.predict(Image.new("RGB", (2048, 2048)))
    assert at_threshold.shape == (2048, 2048)
    assert builds[0].input_sizes == [(1024, 1024), (1024, 1024)]

    above_threshold = adapter.predict(Image.new("RGB", (2049, 2049)))
    assert above_threshold.shape == (2049, 2049)
    tile_inputs = builds[0].input_sizes[2:]
    assert len(tile_inputs) == 9
    assert all(max(tw, th) <= 1024 for tw, th in tile_inputs)
    assert all(tw % 32 == 0 and th % 32 == 0 for tw, th in tile_inputs)

    forced_whole = adapter.predict(Image.new("RGB", (4096, 4096)), tiled=False)
    assert forced_whole.shape == (4096, 4096)
    assert builds[0].input_sizes[-1] == (1024, 1024)
    assert len(builds) == 1


def test_nonpositive_threshold_disables_auto_tiling(fake_adapter, monkeypatch):
    adapter, builds = fake_adapter
    monkeypatch.setattr(config, "TILING_THRESHOLD", 0)
    adapter.predict(Image.new("RGB", (2049, 2049)))
    assert len(builds[0].input_sizes) == 1
    assert builds[0].input_sizes[0] == (1024, 1024)
