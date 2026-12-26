# MAT-06 BiRefNet 延迟基线（CPU）

- 状态：`MEASURED`
- 生成时间：`2026-12-05T16:52:46.014459+00:00`
- 设备：`cpu`；平台：`Windows-11-10.0.26300-SP0`
- 输入：`512x512 synthetic portrait`；warmup：`True`

| 指标 | 数值 |
|---|---:|
| 加载 + 预热 | 28914.4 ms |
| 首帧（加载后） | 577.49 ms |
| 稳态 p50 | 215.38 ms |
| 稳态 p95 | 222.66 ms |
| 最小 / 最大 | 191.86 / 222.66 ms |
| 样本数 | 6 |

## 说明

- CPU only: CUDA_VISIBLE_DEVICES 已置空，未触发 GPU 推理；
- 本基线用于验证 warmup/延迟窗口接线，不能外推 GPU 性能；
- 真实图片质量与耗时受分辨率、tiling、硬件影响。

复现：`$env:CUDA_VISIBLE_DEVICES=''; .\.venv-real\Scripts\python.exe scripts\mat06_latency_benchmark.py`
