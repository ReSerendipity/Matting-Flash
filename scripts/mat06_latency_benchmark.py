#!/usr/bin/env python3
"""MAT-06：真实 BiRefNet CPU 延迟基线（不触发 GPU）。

强制 ``CUDA_VISIBLE_DEVICES=""``，用本地权重在 CPU 上跑固定 512×512
合成图；记录模型加载、首帧、5 次稳态的 p50/p95，并与首次推理对比。
不下载权重、不伪造数据；权重缺失时退出码 3 并写 ``BLOCKED-MODEL``。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ.setdefault("MATTING_INFER_SIZE", "512")
os.environ.setdefault("MATTING_WARMUP", "1")

from PIL import Image, ImageDraw  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.adapter import BiRefNetAdapter, ModelState  # noqa: E402
from app.metrics import LATENCY  # noqa: E402


def _sample(size: int = 512) -> Image.Image:
    image = Image.new("RGB", (size, size), (205, 205, 205))
    draw = ImageDraw.Draw(image)
    draw.ellipse([size * 0.30, size * 0.14, size * 0.70, size * 0.52], fill=(70, 70, 70))
    draw.polygon(
        [(size * 0.18, size), (size * 0.22, size * 0.72),
         (size * 0.78, size * 0.72), (size * 0.82, size)],
        fill=(50, 50, 50),
    )
    return image


def _pct(values: list[float], p: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return round(ordered[index], 2)


def build_report(runs: int = 6) -> dict:
    adapter = BiRefNetAdapter()
    if adapter.state is not ModelState.READY:
        return {
            "schema": "mat06-latency/1",
            "status": "BLOCKED-MODEL",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "detail": adapter.detail,
            "device": "cpu",
            "runs": 0,
        }
    image = _sample()
    LATENCY._values.clear()  # noqa: SLF001 - 基准脚本需要干净窗口
    load_started = time.perf_counter()
    adapter._ensure_model()  # noqa: SLF001 - 单独计量加载/预热
    load_ms = round((time.perf_counter() - load_started) * 1000, 2)
    started = time.perf_counter()
    adapter.predict(image)
    first_ms = round((time.perf_counter() - started) * 1000, 2)
    steady = []
    for _ in range(max(1, runs)):
        started = time.perf_counter()
        adapter.predict(image)
        steady.append((time.perf_counter() - started) * 1000)
    return {
        "schema": "mat06-latency/1",
        "status": "MEASURED",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "device": "cpu",
        "platform": platform.platform(),
        "python": platform.python_version(),
        "input": "512x512 synthetic portrait",
        "warmup": os.environ.get("MATTING_WARMUP") == "1",
        "runs": len(steady),
        "load_and_warmup_ms": load_ms,
        "first_inference_ms": first_ms,
        "steady_p50_ms": _pct(steady, 0.50),
        "steady_p95_ms": _pct(steady, 0.95),
        "steady_min_ms": round(min(steady), 2),
        "steady_max_ms": round(max(steady), 2),
        "latency_window": LATENCY.snapshot(),
        "notes": [
            "CPU only: CUDA_VISIBLE_DEVICES 已置空，未触发 GPU 推理；",
            "本基线用于验证 warmup/延迟窗口接线，不能外推 GPU 性能；",
            "真实图片质量与耗时受分辨率、tiling、硬件影响。",
        ],
    }


def render_markdown(report: dict) -> str:
    lines = [
        "# MAT-06 BiRefNet 延迟基线（CPU）",
        "",
        f"- 状态：`{report['status']}`",
        f"- 生成时间：`{report.get('generated_at', '')}`",
        f"- 设备：`{report.get('device')}`；平台：`{report.get('platform', '-')}`",
        f"- 输入：`{report.get('input', '-')}`；warmup：`{report.get('warmup')}`",
        "",
    ]
    if report["status"] != "MEASURED":
        lines += [f"未测量：{report.get('detail', '')}", ""]
        return "\n".join(lines)
    lines += [
        "| 指标 | 数值 |",
        "|---|---:|",
        f"| 加载 + 预热 | {report['load_and_warmup_ms']} ms |",
        f"| 首帧（加载后） | {report['first_inference_ms']} ms |",
        f"| 稳态 p50 | {report['steady_p50_ms']} ms |",
        f"| 稳态 p95 | {report['steady_p95_ms']} ms |",
        f"| 最小 / 最大 | {report['steady_min_ms']} / {report['steady_max_ms']} ms |",
        f"| 样本数 | {report['runs']} |",
        "",
        "## 说明",
        "",
    ]
    lines += [f"- {note}" for note in report["notes"]]
    lines += [
        "",
        "复现：`$env:CUDA_VISIBLE_DEVICES=''; .\\.venv-real\\Scripts\\python.exe scripts\\mat06_latency_benchmark.py`",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MAT-06 CPU 延迟基线")
    parser.add_argument("--runs", type=int, default=6)
    parser.add_argument("--output-json", default=str(ROOT / "docs" / "MAT-06-LATENCY.json"))
    parser.add_argument("--output-md", default=str(ROOT / "docs" / "MAT-06-LATENCY.md"))
    args = parser.parse_args(argv)
    report = build_report(args.runs)
    json_path = Path(args.output_json)
    md_path = Path(args.output_md)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    print(f"状态: {report['status']}")
    if report["status"] == "MEASURED":
        print(f"p50={report['steady_p50_ms']}ms p95={report['steady_p95_ms']}ms")
    print(f"已生成: {json_path}")
    return 0 if report["status"] == "MEASURED" else 3


if __name__ == "__main__":
    raise SystemExit(main())
