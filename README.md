# Matting-Flash

[![CI](https://github.com/ReSerendipity/Matting-Flash/actions/workflows/ci.yml/badge.svg)](https://github.com/ReSerendipity/Matting-Flash/actions/workflows/ci.yml) · [![License](https://img.shields.io/github/license/ReSerendipity/Matting-Flash)](LICENSE)

> 治理规范：[ReSerendipity/.github/governance](https://github.com/ReSerendipity/.github/tree/main/governance)
> 公开契约：[docs/agent-contract.md](docs/agent-contract.md) · 复核记录：[docs/REVIEW-2026-11-29.md](docs/REVIEW-2026-11-29.md)

本地通用图片抠图与透明背景导出工作台：支持单图与批量 PNG / JPEG / WebP 输入，输出 alpha matte 与透明 PNG；权重不随包分发，未就绪时页面显示 `NOT_READY`。

## 定位与边界

- 单图/批量 PNG、JPEG、WebP 输入；输出 alpha matte 与透明 PNG。
- 三联预览（原图 / 蒙版 / 结果）、缩放、背景切换。
- 轻量后处理：边缘羽化、阈值、二值化、腐蚀/膨胀；所有参数可一键复位。
- 单图提交后可见 `RUNNING` 进度条与计时，完成显示尺寸/耗时并可下载；批量队列：串行处理、失败重试（新建任务）、取消、结果下载。
- **不是**闪卡生成器；不做卡面、3D 查看或字体设计。与 Card-Studio（浏览器内 MODNet 闪卡工作流）无关，本项目不修改 Card-Studio。

**工作台实拍（2026-12-14，真实运行界面，示例输入为程序化合成图）**

![主界面：导入合成图后的工作台（原图预览、后处理参数、批量队列与三联预览区）](docs/assets/readme-matting-flash-01-home-20261214.png)

![批量任务串行处理中：队列两条均为 queued，附取消入口](docs/assets/readme-matting-flash-02-batch-queued-20261214.png)

![批量完成态：逐文件 done 状态、成功计数与下载入口](docs/assets/readme-matting-flash-03-batch-done-20261214.png)

![单图完成态：三联预览（原图/蒙版 alpha/结果）、完成计时与透明 PNG 下载入口](docs/assets/readme-matting-flash-04-single-result-20261214.png)

*图注：自上而下依次为——导入一张合成测试图后的工作台首屏；提交 2 张图后的批量队列（串行处理中，状态 `queued`）；批量结束后逐文件 `done` 与「完成 7 / 共 7」计数及下载入口；单图任务完成态——三联预览 + 「完成 · 800×600 · 2.7s」计时与「下载透明 PNG」按钮。画面不含本机路径等可识别元素。*

## 安装（需要 Python 3.10+）

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## 模型下载（可选；不自动执行）

无权重时 UI 显示 `NOT_READY`，不会伪造推理。默认从魔搭下载官方通用权重与模型代码（约 444MB）：

```powershell
python scripts/download_models.py          # 魔搭 ReSerendipity/Matting-Flash-BiRefNet → weights/
python scripts/download_models.py --check  # 只检查本地文件是否齐全
```

魔搭不可达时回退 HuggingFace：

```powershell
pip install "huggingface-hub>0.25"
python -c "from huggingface_hub import snapshot_download; snapshot_download('ZhengPeng7/BiRefNet', local_dir='weights')"
```

如需真实推理还需安装较重依赖（torch/transformers 等，见 requirements.txt 注释）。权重放在 `weights/` 即可被识别；可用环境变量 `MATTING_WEIGHTS_DIR` 改路径。

安装版在安装目录执行（权重默认放应用数据目录；首次用 GUI 打开一次会自动创建，也可先手动建目录）：

```powershell
& "$env:LOCALAPPDATA\Programs\Matting-Flash\app\runtime\python.exe" `
  "$env:LOCALAPPDATA\Programs\Matting-Flash\app\scripts\download_models.py" `
  --dest "$env:LOCALAPPDATA\Matting-Flash\weights"
```

## 最小使用

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8765
```

浏览器打开 http://127.0.0.1:8765 ，拖入图片即可（模型就绪时）。头部徽章实时显示 `NOT_READY`/`READY`。

## CLI（人 / AI agent 可直接调用）

无需 Web 页面即可抠图、查任务与下载结果；契约见 `docs/ADR-CLI.md`。职责树、质量档位、隔离测试与真实分块基准见 `docs/QUALITY.md`。

```powershell
# 源码环境
.\.venv\Scripts\python.exe -m app.integrated_app.cli --help
.\.venv\Scripts\python.exe -m app.integrated_app.cli single -i photo.jpg -o results --json
.\.venv\Scripts\python.exe -m app.integrated_app.cli batch --input-dir photos -o results
.\.venv\Scripts\python.exe -m app.integrated_app.cli jobs list --json
.\.venv\Scripts\python.exe -m app.integrated_app.cli results download <name> -o out/
```

- 输出：`Result` 信封（`success/data/error/code/command/warnings`）；`--json` 可放任意位置，stdout 只有一行严格 JSON。
- 退出码：`0` 成功 / `1` 业务错误 / `2` 用法错误 / `3` 未就绪（缺权重或运行时）。
- 安装桌面版后，安装目录已加入当前用户 PATH，任意目录可直接敲 `matting ...`；开始菜单也有 CLI 快捷方式。
- 批量任务台账落 `results/cli_jobs.json`，`jobs` 子命令跨进程可查；产物统一落 `results/`（安装态为用户数据目录）。
- 桌面壳常驻服务可被 `single` / `batch` 自动复用：显式 `--server` > 环境变量 `MATTING_CLI_SERVER` > 端口文件 `.server_port`；`--no-remote` 强制直调；服务不可用时自动回落，不退化。实测契约与 KPI 见 `docs/ADR-CLI.md` §4。

## 桌面版（Windows，Tauri 2 + NSIS 当前用户安装器）

- 安装包与数据分卷需同目录：`Matting-Flash-Setup-v<version>.exe` + `Matting-Flash-Data.7z.001..NNN`（SHA256 见 `SHA256SUMS`）。
- 安装落 `%LOCALAPPDATA%\Programs\Matting-Flash`；权重/结果/日志落 `%LOCALAPPDATA%\Matting-Flash\{weights,results,logs}`，卸载默认保留。
- 缺权重也可启动：加载页与页头显示 `NOT_READY`，提交返回 409 `MODEL_NOT_READY`；把 `model.safetensors` 放进权重目录即可（见 `docs/MODELS.md`）。
- 构建（target/分卷默认落 `<仓库根>\build\`，可用 `-BuildRoot` 覆盖；产物不入 git）：

```powershell
.\scripts\build_desktop_bundle.ps1 -ReuseRuntime
```

完整端口/健康/安装卸载契约见 `docs/RELEASE_PROFILE.md`。

更新：官网下载与客户端「检查更新」使用同一个完整安装包，下载后 SHA256 校验、`/S /RELAUNCH` 静默安装并自动重启（单一完整包路线，详见 `docs/ADR-CLI.md` §5）。权重不入包，结果/权重/日志保留在用户数据目录。

## 显存与许可

- 建议 8GB 起步；6GB 需 FP16 + 控制分辨率（官方实测 FP16 1024×1024 ≈ 3.45GB）。依据与口径见 `docs/MODELS.md`。
- 显存路径：权重先在半精度（宿主内存）转换，再整模型上卡，避免 FP32 全份权重先占卡造成双份峰值；峰值显存约 1.40–1.58GB（见 `docs/MODELS.md`）。
- 外壳代码 Apache-2.0；BiRefNet 代码与权重 MIT。权重不入库、不分发。详见 `LICENSE`、`NOTICE`、`THIRD_PARTY_NOTICES`、`docs/MODELS.md`。

## 已知限制

- 标准档对最长边 >2048 的图像自动做原图重叠分块（每块长边 <=1024、float32 加权融合），<=2048 仍走整图 1024；tile 上下文/接缝与真实显存、质量回归尚未完成。`MATTING_TILING_THRESHOLD=0` 可回到 whole 基线，详见 `docs/QUALITY.md` 与 `docs/MODELS.md`。
- 批量并发为串行执行；单任务超时保护依赖客户端，服务端不设硬超时。重试会新建一条任务记录（原失败记录保留对照）。
- 单图推理放在线程池执行，避免阻塞事件循环；进度为客户端计时 + 不确定进度条，服务端不回报百分比。

## English

Matting-Flash is a local image matting workbench that turns PNG/JPEG/WebP photos into transparent-background PNGs using BiRefNet. It provides a FastAPI web UI with original/mask/result preview, light post-processing (feather, threshold, binarize, erode/dilate), a serial batch queue with retry and cancel, and a stable JSON CLI (`python -m app.integrated_app.cli`). Real BiRefNet inference was verified on an RTX 5070 Ti Laptop (12 GB); without weights the service reports `NOT_READY` instead of faking output. Weights are downloaded on demand from the official `ZhengPeng7/BiRefNet` (with a ModelScope mirror) and are never committed or shipped.

![Batch queue finished: per-file done states, success counter and download links](docs/assets/readme-matting-flash-03-batch-done-20261214.png)

*Caption: the serial batch queue after completion — every file shows `done`, the header line reads "完成 7 / 共 7", and each row has a download link. Screenshot taken on 2026-12-14 from the real running local server with synthetic test images.*

## 架构

组件依赖、数据流、外部运行时与变更影响面见 [ARCHITECTURE.md](ARCHITECTURE.md)。
