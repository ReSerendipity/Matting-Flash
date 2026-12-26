"""BiRefNet 模型适配层。

原则：
- 权重不随项目分发。未检测到本地权重或缺少运行依赖时，状态为 NOT_READY。
- 绝不伪造推理结果：NOT_READY 时 predict() 抛 ModelNotReady。
- torch / transformers 为可选依赖：缺失时同样视为 NOT_READY（而不是崩溃）。
"""
from __future__ import annotations

import logging
import threading
from enum import Enum

import numpy as np
from PIL import Image

from . import config
from .metrics import timed
from .tiling import blend_weights, iter_tile_boxes

# 推理输入边长对齐：BiRefNet 编码器 32 倍下采样，非 32 倍数容易在侧向输出插值处失配
INFER_ALIGN = 32


class ModelState(str, Enum):
    NOT_READY = "NOT_READY"
    READY = "READY"
    LOADING = "LOADING"
    FAILED = "FAILED"


class ModelNotReady(RuntimeError):
    pass


def _load_runtime():
    """导入推理运行时，返回 (torch, torchvision.transforms)。

    依赖缺失时抛 ImportError，由调用方按 NOT_READY 处理。
    单测用 fake 运行时替换本函数，不加载真实权重、不碰 GPU。
    """
    import torch
    import torchvision.transforms as transforms
    import transformers  # noqa: F401

    return torch, transforms


def _build_model():
    """构造 BiRefNet；单测替换为 fake 模型。"""
    from transformers import AutoModelForImageSegmentation

    return AutoModelForImageSegmentation.from_pretrained(
        str(config.WEIGHTS_DIR), trust_remote_code=True
    )


def _align32(value: float) -> int:
    return max(INFER_ALIGN, int(round(value / INFER_ALIGN)) * INFER_ALIGN)


def infer_target_size(width: int, height: int, infer_size: int | None = None) -> tuple[int, int]:
    """推理输入尺寸 (w, h)，长边恰好等于 infer_size。

    - 长边 <= infer_size：沿用官方 handler 的正方形放大口径（正方形输入），
      保持已验证的 512x600 等小图路径不变。
    - 长边 > infer_size：等比缩小到长边 = infer_size，短边按 32 对齐，
      不把 4K 大图拉成正方形（避免纵横比失真与无谓的像素重采样）。
    """
    limit = infer_size or config.INFER_SIZE
    longest = max(width, height)
    if longest <= limit:
        return (limit, limit)
    scale = limit / float(longest)
    if width >= height:
        return (limit, _align32(height * scale))
    return (_align32(width * scale), limit)


def infer_tile_target_size(width: int, height: int, infer_size: int | None = None) -> tuple[int, int]:
    """单个 tile 的等比推理尺寸，长边不超过限制，宽高均按 32 向下对齐。

    与整图 handler 不同，tile 路径不会把短边 <=1024 的输入强行拉成正方形。
    极小短边仍保留模型所需的最小 32px。
    """
    limit = config.INFER_SIZE if infer_size is None else infer_size
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < INFER_ALIGN:
        raise ValueError("infer_size 必须是 >=32 的整数")
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        raise ValueError("tile 宽高必须是正整数")
    scale = min(1.0, limit / float(max(width, height)))
    tw = max(INFER_ALIGN, int(width * scale) // INFER_ALIGN * INFER_ALIGN)
    th = max(INFER_ALIGN, int(height * scale) // INFER_ALIGN * INFER_ALIGN)
    return (tw, th)


def _forward_tile(model, torch, transforms, tile: Image.Image, target_size: tuple[int, int]) -> np.ndarray:
    """对单块执行预处理、前向、sigmoid 与浮点 alpha 还原。"""
    tw, th = target_size
    to_tensor = transforms.Compose([
        transforms.Resize((th, tw)),
        transforms.ToTensor(),
        transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225]),
    ])
    x = to_tensor(tile).unsqueeze(0)
    param = next(model.parameters())
    x = x.to(device=param.device, dtype=param.dtype)
    with torch.no_grad():
        out = model(x)
    preds = out[-1] if isinstance(out, (list, tuple)) else out
    alpha = preds.squeeze().float().sigmoid().cpu().numpy()
    if alpha.ndim == 3:
        alpha = alpha[0]
    return restore_alpha(alpha, tile.size)


def restore_alpha(alpha: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """把推理输出 alpha 还原到原图尺寸 (w, h)，返回 float32 [h,w]。

    用 PIL "F" 模式双线性缩放（保留浮点精度），不经过 8bit 量化。
    """
    a = np.asarray(alpha, dtype=np.float32)
    if a.ndim != 2:
        raise ValueError("alpha 必须是二维数组")
    w, h = size
    a = np.clip(a, 0.0, 1.0)
    if a.shape != (h, w):
        a = np.asarray(Image.fromarray(a, mode="F").resize((w, h), Image.BILINEAR), dtype=np.float32)
    return np.clip(a, 0.0, 1.0).astype(np.float32)


class BiRefNetAdapter:
    """按需加载的 BiRefNet 适配层（模块级单例 adapter）。"""

    def __init__(self) -> None:
        self._model = None
        self._lock = threading.Lock()
        self._state = ModelState.NOT_READY
        self._detail = ""
        self._refresh_state()

    # ---- 状态 ----
    def _refresh_state(self) -> None:
        weight = config.find_weight_file()
        if weight is None:
            self._state = ModelState.NOT_READY
            self._detail = f"未找到本地权重（{config.WEIGHTS_DIR}），请按 README 下载"
            return
        try:
            _load_runtime()
        except Exception as exc:  # pragma: no cover - 依赖缺失路径
            self._state = ModelState.NOT_READY
            self._detail = f"权重存在但缺少推理依赖：{exc}"
            return
        self._state = ModelState.READY
        self._detail = f"权重就绪：{weight}"

    @property
    def state(self) -> ModelState:
        return self._state

    @property
    def detail(self) -> str:
        return self._detail

    def status_dict(self) -> dict:
        return {
            "model_id": config.MODEL_ID,
            "state": self._state.value,
            "detail": self._detail,
            "weights_dir": str(config.WEIGHTS_DIR),
            "infer_max_edge": config.INFER_SIZE,
        }

    # ---- 加载与推理 ----
    def _ensure_model(self):
        with self._lock:
            if self._model is not None:
                return self._model
            weight = config.find_weight_file()
            if weight is None:
                raise ModelNotReady(self._detail)
            # S3 KPI 锚点：每次真实模型加载都记一行；复用常驻服务时该计数必须为 0。
            logging.getLogger("matting.adapter").info("自动加载模型: %s", weight)
            self._state = ModelState.LOADING
            try:
                torch, _ = _load_runtime()
                model = _build_model()
                model.eval()
                if torch.cuda.is_available():
                    # 先在半精度（宿主内存）转换，再整模型上卡：
                    # 避免 FP32 全量权重先占用 GPU 再就地转 FP16 的双份峰值。
                    model.half()
                    model.to("cuda")
                else:
                    model.to("cpu")
                if config.CHANNELS_LAST and torch.cuda.is_available():
                    model.to(memory_format=torch.channels_last)
                if config.TORCH_COMPILE:
                    model = torch.compile(model)
                self._model = model
                self._state = ModelState.READY
                if config.WARMUP:
                    try:
                        _, transforms = _load_runtime()
                        _forward_tile(
                            model, torch, transforms,
                            Image.new("RGB", (64, 64), (128, 128, 128)),
                            (64, 64),
                        )
                    except Exception:  # noqa: BLE001 - warmup 失败不阻断真实推理
                        logging.getLogger("matting.adapter").warning("warmup 失败", exc_info=True)
                return model
            except Exception as exc:
                self._state = ModelState.FAILED
                self._detail = f"加载失败：{exc}"
                raise

    def predict(self, image: Image.Image, *, tiled: bool | None = None) -> np.ndarray:
        """MAT-06：记录 p50/p95 延迟后执行真实推理。"""
        with timed():
            return self._predict_impl(image, tiled=tiled)

    def _predict_impl(self, image: Image.Image, *, tiled: bool | None = None) -> np.ndarray:
        """真实 BiRefNet 推理，返回 [H,W] float32 alpha（尺寸=原图）。

        ``tiled=None`` 时按配置自动分块；False 强制整图，True 强制分块。
        整图路径保留既有正方形 handler 口径，tile 路径从原图裁剪并逐块等比
        缩放。模型只加载一次，alpha 全程使用 float32，仅在最终导出时量化。
        """
        model = self._ensure_model()  # 未就绪时抛 ModelNotReady
        torch, transforms = _load_runtime()

        img = image.convert("RGB")
        w, h = img.size
        if tiled is None:
            use_tiles = config.TILING_THRESHOLD > 0 and max(w, h) > config.TILING_THRESHOLD
        else:
            use_tiles = tiled

        if not use_tiles:
            return _forward_tile(model, torch, transforms, img, infer_target_size(w, h))

        canvas = np.zeros((h, w), dtype=np.float32)
        weight_sum = np.zeros((h, w), dtype=np.float32)
        for x0, y0, x1, y1 in iter_tile_boxes(w, h, config.TILE_SIZE, config.TILE_OVERLAP):
            tile = img.crop((x0, y0, x1, y1))
            target_size = infer_tile_target_size(tile.width, tile.height)
            alpha = _forward_tile(model, torch, transforms, tile, target_size)
            weights = blend_weights(
                tile.width,
                tile.height,
                x0,
                y0,
                x1,
                y1,
                w,
                h,
                config.TILE_OVERLAP,
            )
            region = (slice(y0, y1), slice(x0, x1))
            canvas[region] += alpha * weights
            weight_sum[region] += weights

        if np.any(weight_sum <= 0):
            raise RuntimeError("分块权重覆盖不完整，无法安全融合 alpha")
        canvas /= weight_sum
        return np.clip(canvas, 0.0, 1.0).astype(np.float32, copy=False)


adapter = BiRefNetAdapter()
