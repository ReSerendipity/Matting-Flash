"""真实 BiRefNet 整图 vs 自动分块基准（显式执行，绝不自动下载或降级）。

输出目录必须不存在或为空。加载模型前会检查本地权重、nvidia-smi、
compute-apps 无进程以及 CUDA 空闲显存 >=5GiB；任何失败都写失败 metrics
并以非零退出码结束。本脚本不在隔离测试中运行。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MIN_FREE_GPU_BYTES = 5 * 1024**3
BATCH_SIZES = [
    (512, 600),
    (1024, 768),
    (2048, 2048),
    (2049, 2049),
    (4096, 4096),
    (4096, 64),
    (64, 4096),
    (2219, 2600),
]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _prepare_outdir(outdir: Path) -> None:
    if outdir.exists():
        if not outdir.is_dir():
            raise ValueError(f"输出路径不是目录：{outdir}")
        if any(outdir.iterdir()):
            raise ValueError(f"输出目录非空，拒绝覆盖：{outdir}")
    else:
        outdir.mkdir(parents=True, exist_ok=False)


def _preflight() -> tuple[object, object, dict]:
    """模型导入/加载前的硬检查；不下载权重，不启动推理。"""
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    from app import config

    weight = config.find_weight_file()
    if weight is None:
        raise RuntimeError(f"未找到本地权重：{config.WEIGHTS_DIR}")

    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi is None:
        raise RuntimeError("nvidia-smi 不可用")
    apps = subprocess.run(
        [
            nvidia_smi,
            "--query-compute-apps=pid,process_name,used_memory",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if apps.returncode != 0:
        raise RuntimeError(f"nvidia-smi compute-apps 检查失败：{apps.stderr.strip()}")
    if apps.stdout.strip():
        raise RuntimeError(f"检测到 GPU 计算进程，拒绝加载模型：{apps.stdout.strip()}")

    import torch

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA 不可用")
    free_bytes, total_bytes = torch.cuda.mem_get_info()
    if free_bytes < MIN_FREE_GPU_BYTES:
        raise RuntimeError(
            f"加载前空闲显存 {free_bytes / 1024**3:.2f}GiB < 5GiB，拒绝加载模型"
        )
    info = {
        "weight_path": str(weight),
        "weight_bytes": weight.stat().st_size,
        "weight_sha256": _sha256(weight),
        "gpu_name": torch.cuda.get_device_name(0),
        "free_gpu_bytes_before_load": int(free_bytes),
        "total_gpu_bytes": int(total_bytes),
        "compute_apps_stdout": apps.stdout,
    }
    return config, torch, info


def _alpha_stats(alpha: np.ndarray) -> dict:
    return {
        "mean": float(np.mean(alpha, dtype=np.float64)),
        "nontransparent_fraction": float(np.mean(alpha > 0.5)),
        "partial_count": int(np.count_nonzero((alpha > 0.0) & (alpha < 1.0))),
        "min": float(alpha.min()),
        "max": float(alpha.max()),
    }


def _save_alpha_outputs(image: Image.Image, alpha: np.ndarray, stem: str, outdir: Path):
    from app.export_png import alpha_to_image, composite_rgba, save_transparent_png

    cutout = save_transparent_png(composite_rgba(image, alpha), outdir / f"{stem}_cutout.png")
    mask = outdir / f"{stem}_mask.png"
    alpha_to_image(alpha).save(mask, format="PNG")
    return {"cutout": cutout.name, "mask": mask.name}


def _timed_predict(adapter, torch, image: Image.Image, tiled: bool, stem: str, outdir: Path) -> tuple[np.ndarray, dict]:
    torch.cuda.reset_peak_memory_stats()
    torch.cuda.synchronize()
    started = time.perf_counter()
    alpha = adapter.predict(image, tiled=tiled)
    torch.cuda.synchronize()
    wall_seconds = time.perf_counter() - started
    peak_bytes = int(torch.cuda.max_memory_allocated())
    if alpha.shape != (image.height, image.width):
        raise RuntimeError(f"{stem} alpha 尺寸 {alpha.shape} 与原图 {image.size} 不一致")
    if alpha.dtype != np.float32 or not np.all(np.isfinite(alpha)):
        raise RuntimeError(f"{stem} alpha 不是有限 float32")
    alpha_min = float(alpha.min())
    alpha_max = float(alpha.max())
    if alpha_min < 0.0 or alpha_max > 1.0:
        raise RuntimeError(f"{stem} alpha 超出 [0,1]")
    if alpha_min >= 0.5 or alpha_max <= 0.5:
        raise RuntimeError(
            f"{stem} alpha 动态范围异常：min={alpha_min} max={alpha_max}，"
            "要求 min<0.5 且 max>0.5"
        )
    metrics = {
        "wall_seconds": wall_seconds,
        "torch_cuda_max_memory_allocated_bytes": peak_bytes,
        "torch_cuda_max_memory_allocated_gib": peak_bytes / 1024**3,
        "alpha": _alpha_stats(alpha),
        "outputs": _save_alpha_outputs(image, alpha, stem, outdir),
    }
    return alpha, metrics


def _compare_alpha(whole: np.ndarray, tiled: np.ndarray) -> dict:
    if whole.shape != tiled.shape:
        raise RuntimeError("whole/tiled alpha 尺寸不一致")
    diff = np.abs(whole - tiled)
    return {
        "mae": float(np.mean(diff, dtype=np.float64)),
        "fraction_abs_diff_gt_0_1": float(np.mean(diff > 0.1)),
    }


def _make_synthetic() -> tuple[Image.Image, Image.Image]:
    """明确标注的 4096x4096 合成图：背景、前景形状与细线，非照片/UI。"""
    size = 4096
    x = np.arange(size, dtype=np.float32)
    background = np.empty((size, size, 3), dtype=np.uint8)
    background[:, :, 0] = np.clip(224 + x * 0.004, 0, 255).astype(np.uint8)[None, :]
    background[:, :, 1] = 232
    background[:, :, 2] = 240
    image = Image.fromarray(background, mode="RGB")
    truth = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(image)
    mask = ImageDraw.Draw(truth)

    # 背景纹理不属于前景。
    draw.ellipse(80, 80, 520, 360, fill=(208, 220, 226))
    draw.rectangle(3450, 300, 3980, 760, fill=(214, 224, 230))

    shapes = [
        ("ellipse", (620, 460, 3480, 3660), (176, 58, 44)),
        ("rectangle", (1180, 980, 2920, 3140), (38, 104, 156)),
        ("polygon", ([(700, 3300), (1900, 2100), (3380, 3420), (2600, 3820)]), (54, 128, 86)),
    ]
    for kind, coords, color in shapes:
        if kind == "ellipse":
            draw.ellipse(coords, fill=color)
            mask.ellipse(coords, fill=255)
        elif kind == "rectangle":
            draw.rectangle(coords, fill=color)
            mask.rectangle(coords, fill=255)
        else:
            draw.polygon(coords, fill=color)
            mask.polygon(coords, fill=255)

    lines = [
        ([(120, 3840), (3960, 240)], 3),
        ([(420, 700), (3700, 3880)], 2),
        ([(280, 2200), (3820, 1700)], 4),
    ]
    for points, width in lines:
        draw.line(points, fill=(242, 198, 48), width=width)
        mask.line(points, fill=255, width=width)
    return image, truth


def _synthetic_metrics(alpha: np.ndarray, truth: Image.Image) -> dict:
    truth_array = np.asarray(truth, dtype=np.float32) / 255.0
    predicted = alpha >= 0.5
    expected = truth_array >= 0.5
    union = np.count_nonzero(predicted | expected)
    iou = float(np.count_nonzero(predicted & expected) / union) if union else 0.0

    # 真值边界向内外各扩张 3px，band = dilation - erosion。
    dilated = np.asarray(truth.filter(ImageFilter.MaxFilter(7))) >= 128
    eroded = np.asarray(truth.filter(ImageFilter.MinFilter(7))) >= 128
    boundary_band = dilated & ~eroded
    if not np.any(boundary_band):
        raise RuntimeError("合成真值没有可评估的边界")
    boundary_mae = float(np.mean(np.abs(alpha - truth_array)[boundary_band]))
    return {
        "iou_at_0_5": iou,
        "truth_boundary_plus_minus_3px_mae": boundary_mae,
        "truth_boundary_band_pixels": int(np.count_nonzero(boundary_band)),
    }


def _batch_image(width: int, height: int, index: int) -> Image.Image:
    image = Image.new("RGB", (width, height), (30 + index * 8, 90 + index * 5, 150 - index * 4))
    draw = ImageDraw.Draw(image)
    left = width // 8
    top = height // 8
    right = max(left + 1, width * 7 // 8)
    bottom = max(top + 1, height * 7 // 8)
    draw.rectangle((left, top, right, bottom), outline=(230, 220, 180), width=max(1, min(width, height) // 32))
    draw.line((0, height - 1, width - 1, 0), fill=(240, 240, 240), width=max(1, min(width, height) // 64))
    return image


def _png_bytes(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _run_batch(config, adapter, torch, outdir: Path, log) -> dict:
    from app.postprocess import PostParams
    from app.queue import JobState, MattingService

    config.RESULTS_DIR = outdir / "batch_results"
    config.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    # 固定本基准的非法边界定义，避免宿主环境覆盖 MAX_IMAGE_EDGE。
    config.MAX_IMAGE_EDGE = 4096
    service = MattingService(adapter_instance=adapter, autostart=False)
    payloads = [
        (f"batch_{index}_{width}x{height}.png", _png_bytes(_batch_image(width, height, index)))
        for index, (width, height) in enumerate(BATCH_SIZES)
    ]
    invalid = _batch_image(4097, 1, len(BATCH_SIZES))
    payloads.append(("batch_invalid_4097x1.png", _png_bytes(invalid)))
    jobs = service.submit_batch(payloads, PostParams())
    if len(jobs) != 9:
        raise RuntimeError(f"批量任务数量异常：{len(jobs)}")

    torch.cuda.reset_peak_memory_stats()
    records = []
    for index, job in enumerate(jobs):
        started = time.perf_counter()
        # INVALID 与 worker 一样不进入推理；只顺序处理有效任务。
        if job.state != JobState.INVALID:
            service.process_job(job)
        elapsed = time.perf_counter() - started
        record = {
            "filename": job.filename,
            "state": job.state.value,
            "attempts": job.attempts,
            "wall_seconds": elapsed,
            "result_name": job.result_name,
            "error": job.error,
        }
        if index < len(BATCH_SIZES):
            if job.state != JobState.DONE:
                raise RuntimeError(f"有效任务未 DONE：{job.filename} / {job.state.value} / {job.error}")
            width, height = BATCH_SIZES[index]
            cutout_path = config.RESULTS_DIR / job.result_name
            with Image.open(cutout_path) as cutout:
                if cutout.mode != "RGBA" or cutout.size != (width, height):
                    raise RuntimeError(f"cutout 模式/尺寸异常：{job.filename}")
                alpha = np.asarray(cutout.getchannel("A"))
                alpha_min = int(alpha.min())
                alpha_max = int(alpha.max())
                if alpha_min >= 128 or alpha_max <= 128:
                    raise RuntimeError(
                        f"cutout alpha 动态范围异常：{job.filename}，"
                        f"min={alpha_min} max={alpha_max}，要求 min<128 且 max>128"
                    )
            record["cutout_validated"] = True
        else:
            if job.state != JobState.INVALID:
                raise RuntimeError(f"非法任务未 INVALID：{job.filename} / {job.state.value}")
            record["cutout_validated"] = False
        records.append(record)
        log(
            f"[batch] {job.filename} state={job.state.value} attempts={job.attempts} "
            f"wall={elapsed:.3f}s result={job.result_name or '-'}"
        )

    peak_bytes = int(torch.cuda.max_memory_allocated())
    return {
        "results_dir": str(config.RESULTS_DIR),
        "jobs": records,
        "batch_torch_cuda_max_memory_allocated_bytes": peak_bytes,
        "batch_torch_cuda_max_memory_allocated_gib": peak_bytes / 1024**3,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="真实 BiRefNet 整图 vs 分块质量与显存基准")
    parser.add_argument("--input", required=True, help="真实输入图片路径")
    parser.add_argument("--outdir", required=True, help="不存在或为空的输出目录")
    args = parser.parse_args(argv)
    outdir = Path(args.outdir).resolve()
    try:
        _prepare_outdir(outdir)
    except (OSError, ValueError) as exc:
        print(f"[error] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    metrics: dict = {
        "status": "RUNNING",
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "input_path": str(Path(args.input).resolve()),
        "outdir": str(outdir),
    }
    log_lines: list[str] = []

    def log(message: str) -> None:
        print(message, flush=True)
        log_lines.append(message)

    exit_code = 0
    try:
        log("[preflight] 检查本地权重、GPU 计算进程与空闲显存")
        config, torch, preflight = _preflight()
        metrics["preflight"] = preflight
        log(
            f"[preflight] gpu={preflight['gpu_name']} "
            f"free={preflight['free_gpu_bytes_before_load'] / 1024**3:.2f}GiB"
        )

        from app.adapter import adapter

        input_path = Path(args.input).resolve()
        if not input_path.is_file():
            raise RuntimeError(f"输入图片不存在：{input_path}")
        with Image.open(input_path) as source:
            real_image = source.convert("RGB")
        metrics["input_sha256"] = _sha256(input_path)
        metrics["source_size"] = list(real_image.size)
        real_image.save(outdir / "real_input.png", format="PNG")

        load_started = time.perf_counter()
        model = adapter._ensure_model()
        torch.cuda.synchronize()
        metrics["model_load_seconds"] = time.perf_counter() - load_started
        param = next(model.parameters())
        metrics["model"] = {
            "id": config.MODEL_ID,
            "device": str(param.device),
            "dtype": str(param.dtype),
            "infer_size": config.INFER_SIZE,
            "tiling_threshold": config.TILING_THRESHOLD,
            "tile_size": config.TILE_SIZE,
            "tile_overlap": config.TILE_OVERLAP,
        }
        log(f"[model] loaded in {metrics['model_load_seconds']:.3f}s device={param.device}")

        log("[real] whole baseline")
        real_whole, whole_metrics = _timed_predict(
            adapter, torch, real_image, False, "real_whole", outdir
        )
        log("[real] tiled")
        real_tiled, tiled_metrics = _timed_predict(
            adapter, torch, real_image, True, "real_tiled", outdir
        )
        metrics["real"] = {
            "whole": whole_metrics,
            "tiled": tiled_metrics,
            "comparison": _compare_alpha(real_whole, real_tiled),
        }

        log("[synthetic] 生成明确命名的 4096x4096 合成图与真值")
        synthetic, truth = _make_synthetic()
        synthetic.save(outdir / "synthetic_4096x4096_input.png", format="PNG")
        truth.save(outdir / "synthetic_4096x4096_truth_mask.png", format="PNG")
        synthetic_whole, synthetic_whole_metrics = _timed_predict(
            adapter, torch, synthetic, False, "synthetic_4096x4096_whole", outdir
        )
        synthetic_tiled, synthetic_tiled_metrics = _timed_predict(
            adapter, torch, synthetic, True, "synthetic_4096x4096_tiled", outdir
        )
        synthetic_whole_metrics.update(_synthetic_metrics(synthetic_whole, truth))
        synthetic_tiled_metrics.update(_synthetic_metrics(synthetic_tiled, truth))
        metrics["synthetic"] = {
            "kind": "synthetic_background_shapes_and_thin_lines_not_photo_or_ui",
            "size": [4096, 4096],
            "input": "synthetic_4096x4096_input.png",
            "truth_mask": "synthetic_4096x4096_truth_mask.png",
            "whole": synthetic_whole_metrics,
            "tiled": synthetic_tiled_metrics,
            "comparison": _compare_alpha(synthetic_whole, synthetic_tiled),
        }

        log("[batch] 同一进程顺序处理 8 个有效任务与 1 个非法任务")
        metrics["batch"] = _run_batch(config, adapter, torch, outdir, log)
        metrics["status"] = "PASSED"
        log("[done] 真实分块基准全部通过")
    except Exception as exc:  # noqa: BLE001 - 失败必须落 metrics 并非零退出
        exit_code = 1
        metrics["status"] = "FAILED"
        metrics["error"] = f"{type(exc).__name__}: {exc}"
        log(traceback.format_exc().rstrip())
        log(f"[error] {type(exc).__name__}: {exc}")
    finally:
        metrics["exit_code"] = exit_code
        metrics["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        try:
            (outdir / "summary.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
            (outdir / "metrics.json").write_text(
                json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError as exc:
            exit_code = 1
            print(f"[error] 无法写入基准报告：{exc}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
