# Matting-Flash 质量契约与运行指南

本文说明源码职责、数据契约、质量档位和高分辨率分块机制。历史真实推理证据仍以
`docs/MODELS.md` 与 README 的 S4 记录为准。2026-11-29 本次真实基准在模型加载前
因 GPU 已有计算进程而失败，**真实质量、批量与显存结果均未验证**；fake 测试不得
当作真实质量结论。

## 1. 职责树与数据契约

```text
Matting-Flash/
├─ app/
│  ├─ config.py                  环境变量、权重/结果目录、上传与推理限制
│  ├─ adapter.py                 BiRefNet 单例懒加载、整图/tile 前向、FP16 上卡
│  ├─ tiling.py                  纯布局、行优先 tile 坐标、线性融合权重
│  ├─ queue.py                   上传校验、串行任务、重试/取消、结果渲染保存
│  ├─ postprocess.py             PostParams 与 float32 alpha 后处理
│  ├─ export_png.py              RGBA cutout 与可视化 mask 导出
│  ├─ main.py                    FastAPI HTTP 契约与线程池单图推理
│  └─ integrated_app/            产品 CLI：直调 service 或复用常驻 HTTP 服务
├─ desktop/                      Tauri 2 壳、动态端口、用户数据路径、后端进程管理
├─ weights/                      本地权重；开发态默认，可由 MATTING_WEIGHTS_DIR 覆盖
├─ results/                      用户产物；开发态默认，可由 MATTING_RESULTS_DIR 覆盖
├─ .server_port                  桌面常驻服务发现文件，不是结果数据
├─ scripts/                      构建、隔离测试与显式真实基准脚本
├─ static/                       Web 界面
└─ tests/                        fake 运行时与契约测试，不加载真实权重
```

### 权重

- 候选文件按 `model.safetensors`、`pytorch_model.bin`、`BiRefNet.pth` 顺序查找，
  文件必须存在且非空。
- 权重不入库、不随安装包分发；适配器只在首次真实推理时加载，同一进程后续请求复用。
- 缺权重或推理依赖时状态为 `NOT_READY`，提交返回 409 `MODEL_NOT_READY`，不伪造结果。

### 结果

- Web/CLI 的 cutout 命名为 `<stem>_cutout_<6位hex>.png`，mask 为
  `<stem>_mask_<6位hex>.png`；两者保持原图尺寸，cutout 为 RGBA，mask 为可视化 RGB。
- alpha 在推理与后处理阶段保持 float32 `[0,1]`，仅在 PNG 导出时量化到 8bit。
- CLI 任务台账为 `results/cli_jobs.json`；服务端任务状态保存在进程内，不把图片字节写入台账。
- `results/` 可能包含用户手工证据目录。测试必须使用隔离目录，禁止清理、移动或覆盖既有文件。

### `.server_port`

- 桌面壳预绑定 `127.0.0.1:0`，把动态端口传给 `scripts/desktop_launch.py`。
- 启动脚本以 ASCII 纯数字原子写入 `.server_port`；安装态可由 `MATTING_PORT_FILE` 改位置。
- CLI 服务发现优先级：显式 `--server` > `MATTING_CLI_SERVER` > `.server_port`；
  `--no-remote` 强制直调。不可达、陈旧或非法状态会回落直调。
- 正常退出只删除仍等于本次端口的文件；强杀留下的陈旧文件由发现探测识别。

## 2. 关键入口

| 入口 | 职责 |
|---|---|
| `app.adapter.BiRefNetAdapter.predict(image, tiled=None)` | 自动/强制整图或分块，返回原尺寸 float32 alpha |
| `app.queue.MattingService.submit_single` | 校验并完成单图推理、后处理与落盘 |
| `app.queue.MattingService.submit_batch` / `process_job` | 批量提交与串行处理；有效任务才进入推理 |
| `app.main:app` | HTTP API；单图推理在线程池，批量 worker 串行执行 |
| `python -m app.integrated_app.cli` | 人/AI agent 可调用的产品 CLI |
| `scripts/desktop_launch.py` | 桌面壳后端启动器，不打开浏览器、不安装依赖 |
| `scripts/test_isolated.py` | 临时空权重/结果目录中的跨平台 pytest 入口 |
| `scripts/real_tiling_benchmark.py` | 显式真实 whole/tiled 对比与批量边界基准 |

## 3. `PostParams` 参数范围

| 参数 | 范围/默认 | 行为 |
|---|---|---|
| `feather_radius` | float，默认 0，必须 `>=0` | 三次可分离盒模糊近似羽化 |
| `threshold` | `None` 或 `[0,1]`，默认 `None` | 低于阈值的 alpha 置 0 |
| `binarize` | bool，默认 `False` | 二值化；未给 threshold 时使用 0.5 |
| `erode` | int，默认 0，范围 `0..8` | 灰度最小值滤波腐蚀 |
| `dilate` | int，默认 0，范围 `0..8` | 灰度最大值滤波膨胀 |

顺序为膨胀 → 腐蚀 → 羽化 → 阈值/二值化，最后再次 clip 到 `[0,1]`。

## 4. 质量档位

| 档位 | 配置 | 口径 |
|---|---|---|
| 标准自动 | `MATTING_TILING_THRESHOLD=2048` | 最长边 `<=2048` 走整图、推理长边 1024；原图长边 `<=1024` 时沿用正方形，`1024<长边<=2048` 时等比矩形；`>2048` 从原图切 tile，每块长边 `<=1024` |
| whole 基线 | `MATTING_TILING_THRESHOLD=0` | 关闭自动分块，所有尺寸走既有整图路径，用于对照真实 MAE/显存/耗时 |
| 实验档 | 提高 `MATTING_INFER_SIZE` | 不自动视为质量升级；显存、耗时与 API 包体回归由操作者自行验证 |

`MATTING_INFER_SIZE` 默认 1024。整图路径保持既有口径：长边不超过该值时使用正方形；
长边超过该值时等比缩小并按 32 对齐。tile 路径不复用正方形放大口径。

## 5. 自动重叠分块参数

| 环境变量 | 默认 | 约束 |
|---|---|---|
| `MATTING_TILING_THRESHOLD` | `2048` | `<=0` 关闭自动分块；自动判断用 `max(width,height)`，精确 2048 仍整图 |
| `MATTING_TILE_SIZE` | `MATTING_INFER_SIZE` | 整数 `>=32` |
| `MATTING_TILE_OVERLAP` | `128` | 整数 `0 <= overlap < tile_size` |

- 布局覆盖 `[0,length)`，首块从 0 开始，末块贴右边界；二维按行优先稳定输出。
- 从原图直接裁剪，不先缩小整图。每块单独保持纵横比缩放到长边不超过
  `MATTING_INFER_SIZE`，宽高按 32 向下对齐且最小 32。
- 内部 tile 边缘在重叠区线性淡入/淡出，图像外边界权重恒为 1，纯区为 1。
- float32 canvas 与 weight_sum 加权融合；覆盖不完整时硬失败，不静默输出；
  不做 8bit 中间量化。模型只加载一次，不引入并发信号量。
- Python 可直接用 `predict(image, tiled=False/True)` 强制 whole/tiled；HTTP/API 的自动档位
  仍只由环境变量决定，本任务没有新增 API 参数或结果命名。

## 6. 构建、运行、隔离测试与真实基准

以下命令均在仓库根目录执行；不要下载依赖或权重来“修复”测试环境。

```powershell
# 构建桌面壳/安装资产（本次分块任务未验证）
.\scripts\build_desktop_bundle.ps1 -ReuseRuntime

# 源码运行（仅本机回环）
python -m uvicorn app.main:app --host 127.0.0.1 --port 8765

# 隔离测试：临时空 weights/results，禁用 pytest 缓存与 .pyc
python scripts/test_isolated.py

# 只跑分块测试，额外参数原样透传给 pytest
python scripts/test_isolated.py tests/test_tiling.py -q

# 本次改动文件 Ruff 禁缓存；全仓既有无关 I001 未在本次范围处理
python -m ruff check --no-cache app/tiling.py app/adapter.py app/config.py scripts/test_isolated.py scripts/real_tiling_benchmark.py tests/test_tiling.py tests/test_large_image.py
```

真实基准会加载本地权重并占用 GPU，**不是隔离测试的一部分**。输出目录必须不存在或为空；
脚本在模型加载前硬检查权重、`nvidia-smi`、compute-apps 空输出和 CUDA 空闲显存至少 5GiB。
任何失败写失败 `metrics.json` 并非零退出，不静默降级为 CPU 或 whole。

```powershell
# 2026-11-29 已执行一次前置检查，因 GPU 占用失败；空闲时用以下命令复验
.\.venv-real\Scripts\python.exe scripts\real_tiling_benchmark.py --input path\to\real.png --outdir path\to\new-or-empty-benchmark
```

基准输出 `metrics.json` 与 `summary.log`，包含同一真实输入的 whole/tiled 耗时、CUDA
allocated 峰值、alpha 统计、MAE 与 `|diff|>0.1` 占比；另有明确命名的 4096×4096 合成图、
真值 mask、IoU@0.5、真值边界 ±3px MAE，以及 8 个有效尺寸 + 4097×1 非法任务的串行结果。

## 7. 已知限制

- **tile 上下文与接缝**：分块牺牲跨块全局上下文；融合权重不能保证消除所有接缝，
  细线、发丝、纹理与高对比边缘仍需真实样本的人眼评估。本次真实基准未进入推理阶段。
- **取消粒度**：现有取消检查位于任务开始与整次推理返回后；tile 序列内部没有取消点。
- **并发单图未修**：单图在线程池中执行，模型与适配器没有新增并发信号量；本任务不处理
  多请求同时前向的显存/线程安全回归。
- **桌面打包未验证**：本次没有构建 Tauri/NSIS、启动桌面自动化或验证安装态 runtime。
- **实验分辨率风险**：提高 `MATTING_INFER_SIZE` 会增加显存与耗时，并可能改变服务响应包体；
  必须重新执行真实基准，不能沿用 1024 档位的历史证据。
