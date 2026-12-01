"""高分辨率图像的确定性重叠分块与浮点融合权重。"""
from __future__ import annotations

from collections.abc import Iterator

import numpy as np


def _validate_layout(length: int, tile_size: int, overlap: int) -> None:
    if not isinstance(length, int) or isinstance(length, bool) or length < 0:
        raise ValueError("length 必须是非负整数")
    if not isinstance(tile_size, int) or isinstance(tile_size, bool) or tile_size < 32:
        raise ValueError("tile_size 必须是 >=32 的整数")
    if not isinstance(overlap, int) or isinstance(overlap, bool) or not 0 <= overlap < tile_size:
        raise ValueError("overlap 必须满足 0 <= overlap < tile_size")


def tile_layout(length: int, tile_size: int, overlap: int) -> list[tuple[int, int]]:
    """返回覆盖 ``[0, length)`` 的稳定起止区间，末块贴右边界。

    相邻块的重叠量为 ``overlap``；最后一块会向前平移以贴齐右边界，
    因此它与前一块的重叠可能大于配置值。``length == 0`` 时返回空列表。
    """
    _validate_layout(length, tile_size, overlap)
    if length == 0:
        return []
    if length <= tile_size:
        return [(0, length)]

    stride = tile_size - overlap
    last_start = length - tile_size
    boxes: list[tuple[int, int]] = []
    start = 0
    while True:
        boxes.append((start, min(length, start + tile_size)))
        if start == last_start:
            break
        start = min(start + stride, last_start)
    return boxes


def iter_tile_boxes(width: int, height: int, tile_size: int, overlap: int) -> Iterator[tuple[int, int, int, int]]:
    """按行优先顺序产出 ``(x0, y0, x1, y1)``。"""
    xs = tile_layout(width, tile_size, overlap)
    ys = tile_layout(height, tile_size, overlap)
    for y0, y1 in ys:
        for x0, x1 in xs:
            yield (x0, y0, x1, y1)


def blend_weights(
    width: int,
    height: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    image_width: int,
    image_height: int,
    overlap: int,
) -> np.ndarray:
    """生成块内 float32 权重，内部边缘线性淡入淡出，图像外边界恒为 1。

    横纵权重相乘得到二维权重。非图像边界的块边缘在 ``overlap`` 像素内
    从 0 渐变到 1（或反向）；纯区保持 1。``overlap == 0`` 时全为 1。
    """
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        raise ValueError("块宽高必须是正整数")
    if not isinstance(image_width, int) or not isinstance(image_height, int):
        raise ValueError("图像宽高必须是整数")
    if image_width <= 0 or image_height <= 0:
        raise ValueError("图像宽高必须是正整数")
    if not isinstance(overlap, int) or isinstance(overlap, bool) or overlap < 0:
        raise ValueError("overlap 必须是非负整数")
    if x1 - x0 != width or y1 - y0 != height:
        raise ValueError("块坐标跨度必须与块宽高一致")
    if not (0 <= x0 < x1 <= image_width and 0 <= y0 < y1 <= image_height):
        raise ValueError("全局块坐标必须位于图像范围内")

    wx = np.ones(width, dtype=np.float32)
    wy = np.ones(height, dtype=np.float32)

    ramp = min(overlap, width)
    if x0 > 0 and ramp:
        wx[:ramp] = np.linspace(0.0, 1.0, ramp, dtype=np.float32)
    if x1 < image_width and ramp:
        wx[-ramp:] = np.linspace(1.0, 0.0, ramp, dtype=np.float32)

    ramp = min(overlap, height)
    if y0 > 0 and ramp:
        wy[:ramp] = np.linspace(0.0, 1.0, ramp, dtype=np.float32)
    if y1 < image_height and ramp:
        wy[-ramp:] = np.linspace(1.0, 0.0, ramp, dtype=np.float32)

    weights = np.outer(wy, wx).astype(np.float32, copy=False)
    # 图像最外圈不参与淡出，避免角点/边界像素被内部 tile 边缘拉低。
    if y0 == 0:
        weights[0, :] = 1.0
    if y1 == image_height:
        weights[-1, :] = 1.0
    if x0 == 0:
        weights[:, 0] = 1.0
    if x1 == image_width:
        weights[:, -1] = 1.0
    return weights
