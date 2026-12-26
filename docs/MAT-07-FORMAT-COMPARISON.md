# MAT-07 输出格式体积/质量对比

- 生成时间：`2026-12-05T16:48:32.741431+00:00`
- Pillow：`13.0.0`；WebP=`True`；AVIF=`True`
- 参考：PNG RGBA；质量：RGB PSNR（越高越好）、alpha MAE（越低越好）

| 尺寸 | 格式 | 体积 | 相对 PNG | RGB PSNR | alpha MAE | alpha 无损 |
|---|---|---:|---:|---:|---:|---|
| 512×512 | png | 561.4 KiB | 基准 | inf dB | 0.0 | 是 |
| 512×512 | webp | 438.6 KiB | -21.9% | inf dB | 0.0 | 是 |
| 512×512 | avif | 82.0 KiB | -85.4% | 34.125 dB | 0.012 | 否 |
| 1024×1024 | png | 2241.3 KiB | 基准 | inf dB | 0.0 | 是 |
| 1024×1024 | webp | 1724.0 KiB | -23.1% | inf dB | 0.0 | 是 |
| 1024×1024 | avif | 315.2 KiB | -85.9% | 34.235 dB | 0.006 | 否 |
| 2048×2048 | png | 8961.4 KiB | 基准 | inf dB | 0.0 | 是 |
| 2048×2048 | webp | 6701.7 KiB | -25.2% | inf dB | 0.0 | 是 |
| 2048×2048 | avif | 1240.3 KiB | -86.2% | 34.281 dB | 0.003 | 否 |

## 说明

- WebP 使用有损 quality=90（Pillow 默认），alpha 单独记录；
- AVIF 使用 Pillow 默认编码参数；编码器缺失时 available=false；
- 样本为合成渐变/噪点/硬边/半透明图，不代表所有真实照片；
- 本报告不加载分割模型、不触发 GPU。

复现：`.\.venv\Scripts\python.exe scripts\mat07_format_benchmark.py`
