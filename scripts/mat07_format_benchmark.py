#!/usr/bin/env python3
"""MAT-07：PNG / WebP / AVIF 透明输出体积与质量对比。

只使用 Pillow 合成图，不加载模型、不触发 GPU 推理。默认输出
``docs/MAT-07-FORMAT-COMPARISON.json`` 与同名 Markdown。质量以 PNG
为参考，计算 RGB PSNR 与 alpha MAE；AVIF 编码器缺失时明确记录
``unavailable``，不伪造体积或质量数字。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, features

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.export_png import save_transparent  # noqa: E402

FORMATS = ("png", "webp", "avif")


def _sample(width: int, height: int, seed: int) -> Image.Image:
    """构造带渐变、噪点、硬边和半透明的 RGBA 样本。"""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:height, 0:width]
    rgb = np.stack(
        (
            (xx / max(1, width - 1) * 255),
            (yy / max(1, height - 1) * 255),
            ((xx + yy) / max(1, width + height - 2) * 255),
        ),
        axis=-1,
    )
    rgb = np.clip(rgb + rng.normal(0, 6, rgb.shape), 0, 255).astype(np.uint8)
    alpha = np.full((height, width), 220, dtype=np.uint8)
    alpha[(xx - width // 2) ** 2 + (yy - height // 3) ** 2 < (min(width, height) // 4) ** 2] = 80
    image = Image.fromarray(np.dstack((rgb, alpha)), "RGBA")
    draw = ImageDraw.Draw(image)
    draw.rectangle(
        [width // 12, height // 2, width // 3, height * 5 // 6],
        fill=(30, 60, 90, 255),
    )
    draw.text((width // 20, height // 20), "MAT-07 alpha", fill=(255, 255, 255, 255))
    return image


def _psnr(reference: np.ndarray, candidate: np.ndarray) -> float:
    mse = float(np.mean((reference.astype(np.float64) - candidate.astype(np.float64)) ** 2))
    if mse <= 0:
        return float("inf")
    return 20.0 * math.log10(255.0 / math.sqrt(mse))


def _measure(image: Image.Image, fmt: str, directory: Path) -> dict:
    path = directory / f"sample.{fmt}"
    try:
        save_transparent(image, path, fmt)
    except (ValueError, OSError) as exc:
        return {"format": fmt, "available": False, "error": str(exc)}
    with Image.open(path) as opened:
        opened.load()
        candidate = np.asarray(opened.convert("RGBA"), dtype=np.uint8)
    reference = np.asarray(image.convert("RGBA"), dtype=np.uint8)
    if candidate.shape != reference.shape:
        return {"format": fmt, "available": False, "error": "decoded size mismatch"}
    return {
        "format": fmt,
        "available": True,
        "bytes": path.stat().st_size,
        "mode": opened.mode if not opened.fp else opened.mode,
        "psnr_rgb_db": round(_psnr(reference[..., :3], candidate[..., :3]), 3),
        "alpha_mae": round(float(np.mean(np.abs(
            reference[..., 3].astype(np.int16) - candidate[..., 3].astype(np.int16)
        ))), 3),
        "alpha_lossless": bool(np.array_equal(reference[..., 3], candidate[..., 3])),
    }


def build_report(sizes: list[tuple[int, int]]) -> dict:
    rows = []
    with tempfile.TemporaryDirectory(prefix="mat07-") as tmp:
        directory = Path(tmp)
        for width, height in sizes:
            image = _sample(width, height, seed=width * 1000 + height)
            formats = [_measure(image, fmt, directory) for fmt in FORMATS]
            png = next(item for item in formats if item["format"] == "png")
            for item in formats:
                if item["available"] and item["format"] != "png":
                    item["size_vs_png_pct"] = round(
                        (item["bytes"] / png["bytes"] - 1.0) * 100.0, 2
                    )
            rows.append(
                {
                    "width": width,
                    "height": height,
                    "formats": formats,
                }
            )
    return {
        "schema": "mat07-format-comparison/1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "encoder": {
            "pillow": Image.__version__,
            "webp": features.check("webp"),
            "avif": features.check("avif"),
        },
        "reference": "png rgba",
        "metric": "RGB PSNR / alpha MAE / size vs PNG",
        "sizes": rows,
        "notes": [
            "WebP 使用有损 quality=90（Pillow 默认），alpha 单独记录；",
            "AVIF 使用 Pillow 默认编码参数；编码器缺失时 available=false；",
            "样本为合成渐变/噪点/硬边/半透明图，不代表所有真实照片；",
            "本报告不加载分割模型、不触发 GPU。",
        ],
    }


def render_markdown(report: dict) -> str:
    lines = [
        "# MAT-07 输出格式体积/质量对比",
        "",
        f"- 生成时间：`{report['generated_at']}`",
        f"- Pillow：`{report['encoder']['pillow']}`；WebP=`{report['encoder']['webp']}`；AVIF=`{report['encoder']['avif']}`",
        "- 参考：PNG RGBA；质量：RGB PSNR（越高越好）、alpha MAE（越低越好）",
        "",
        "| 尺寸 | 格式 | 体积 | 相对 PNG | RGB PSNR | alpha MAE | alpha 无损 |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for row in report["sizes"]:
        for item in row["formats"]:
            if not item.get("available"):
                lines.append(
                    f"| {row['width']}×{row['height']} | {item['format']} | — | — | — | — | 不可用：{item.get('error', '')} |"
                )
                continue
            size = f"{item['bytes'] / 1024:.1f} KiB"
            delta = "基准" if item["format"] == "png" else f"{item['size_vs_png_pct']:+.1f}%"
            lines.append(
                f"| {row['width']}×{row['height']} | {item['format']} | {size} | {delta} | "
                f"{item['psnr_rgb_db']} dB | {item['alpha_mae']} | {'是' if item['alpha_lossless'] else '否'} |"
            )
    lines += ["", "## 说明", ""]
    lines += [f"- {note}" for note in report["notes"]]
    lines += [
        "",
        "复现：`.\\.venv\\Scripts\\python.exe scripts\\mat07_format_benchmark.py`",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MAT-07 透明格式体积/质量对比")
    parser.add_argument("--output-json", default=str(ROOT / "docs" / "MAT-07-FORMAT-COMPARISON.json"))
    parser.add_argument("--output-md", default=str(ROOT / "docs" / "MAT-07-FORMAT-COMPARISON.md"))
    parser.add_argument("--check", action="store_true", help="只校验已有报告可解析")
    args = parser.parse_args(argv)
    json_path = Path(args.output_json)
    md_path = Path(args.output_md)
    if args.check:
        report = json.loads(json_path.read_text(encoding="utf-8"))
        if report.get("schema") != "mat07-format-comparison/1":
            raise SystemExit("报告 schema 不匹配")
        print(f"OK: {json_path} ({len(report.get('sizes', []))} sizes)")
        return 0
    report = build_report([(512, 512), (1024, 1024), (2048, 2048)])
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    print(f"已生成: {json_path}")
    print(f"已生成: {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
