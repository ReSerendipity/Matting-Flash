# 架构 — Matting-Flash

> 台账：`delivery=tool`、`lifecycle=active`（`governance/desired-state.json`）。

## 1. 定位

本地通用图片抠图工作台：输入 PNG/JPEG/WebP，经 BiRefNet 得到 alpha，提供原图/蒙版/结果预览、轻量后处理、透明 PNG 导出和串行批量任务。它不生成闪卡、不做 3D/字体设计，也不是云端抠图 API；缺权重时不使用假图冒充推理结果。

## 2. 组件与依赖方向

```text
desktop/src-tauri → scripts/desktop_launch.py
  → app/main.py（FastAPI）或 app/integrated_app/cli.py
  → app/queue.py、adapter.py、tiling.py、postprocess.py、export_png.py
  → 本地 BiRefNet / torch / transformers 运行时
```

| 组件 | 目录/入口 | 职责 | 入库 |
|---|---|---|---|
| Web/API | `app/main.py`、`app/config.py` | 状态、上传、单图/批量、任务和结果路由 | 是 |
| 任务与推理 | `app/queue.py`、`app/adapter.py` | 串行队列、取消/重试、模型加载与 alpha 推理 | 是 |
| 图像算法 | `app/tiling.py`、`postprocess.py`、`export_png.py` | 高分辨率分块融合、阈值/羽化/腐蚀膨胀和 PNG 导出 | 是 |
| CLI | `app/integrated_app/` | Result 信封、退出码、批量台账与常驻服务复用 | 是 |
| Web UI | `static/index.html` | 上传、三联预览、参数、队列和下载 | 是 |
| 桌面与打包 | `desktop/`、`scripts/installer/`、`scripts/assemble_desktop_runtime.py` | Tauri 壳、runtime 组装、NSIS 与 PATH | 是 |
| 权重与结果 | `weights/`、`results/` | 用户下载的模型和输出/CLI 台账 | 否 |

API/CLI 只调用队列与算法层；`adapter.py` 封装重模型依赖，Web 层不直接操作 torch。`config.py` 定义环境覆盖，`results/` 是可写输出目录，`weights/` 只读。

## 3. 数据流

1. **输入**：`main.py` 接收图片并校验扩展名、大小和边长；CLI 也可直接提交本地文件。
2. **处理**：`queue.py` 串行执行任务，`adapter.py` 按需加载 BiRefNet；超过 `MATTING_TILING_THRESHOLD` 的大图由 `tiling.py` 分块并加权融合，随后 `postprocess.py` 按参数调整 alpha。
3. **输出/持久化**：`export_png.py` 写透明 PNG 与蒙版到 `MATTING_RESULTS_DIR`（默认 `results/`），Web 通过 `/results/<name>` 下载；CLI 另维护 `results/cli_jobs.json`。API 队列状态在进程内，跨进程 CLI 历史以台账和结果文件为准。

## 4. 外部依赖

| 依赖 | 用途 | 缺失或不可用时的行为 |
|---|---|---|
| FastAPI/Uvicorn、Pillow、NumPy | 轻量服务、图像和数组处理 | 缺失则服务无法启动；非法输入返回明确 4xx |
| torch/transformers/timm 等重依赖 | BiRefNet 加载与 GPU/CPU 推理 | 导入/运行失败转为任务错误；无权重时 `NOT_READY`，单图提交返回 409 `MODEL_NOT_READY`，CLI 退出码 3 |
| BiRefNet 权重 | 真实 alpha 预测 | 不自动随应用下载；用户显式运行 `scripts/download_models.py`，缺失不伪造结果 |
| Tauri/Rust/Node、NSIS、独立 7za | 桌面安装包 | 仅影响构建；7za 按 `-SevenZipStandalone` → `MATTING_7ZA` → 本仓 `scripts/installer/` → 系统安装查找，均无则清晰报错 |

## 5. 边界与非目标

- 不做云端推理、多用户并发、闪卡/卡面设计或通用图像编辑；服务端不承诺硬任务超时，批量为串行执行。
- 高分辨率分块、FP16 上卡顺序等已有测试只覆盖其声明范围，不能把未完成的真实质量/显存回归写成通过。
- 不把 `weights/`、`results/`、虚拟环境、缓存、构建产物或 `local/` 私有文件入库；模型权重不随安装包分发。
- 不依赖任何兄弟仓的 checkout 或 7za；与 Card-Studio 等浏览器工具没有共享运行时。

## 6. 变更影响面

| 改什么 | 必须同步 | 由谁校验 |
|---|---|---|
| 模型 id、权重布局/下载校验 | `app/config.py`、`scripts/download_models.py`、`docs/MODELS.md`、`docs/THIRD_PARTY_NOTICES` 与下载测试 | 维护者 |
| 推理尺寸、FP16、分块/融合 | `app/adapter.py`、`tiling.py`、`config.py`、`docs/QUALITY.md` 及对应测试 | 维护者；真实 GPU 回归单独记录 |
| 后处理或 PNG 元数据 | `postprocess.py`、`export_png.py`、API 下载契约与测试 | 维护者 |
| 队列、取消、重试或 CLI 台账 | `queue.py`、`app/integrated_app/`、API/CLI 测试 | 维护者 |
| 版本、runtime、安装器或 7za 解析 | `pyproject.toml`、`app/__init__.py`、桌面三件套、打包脚本、NSIS 和 installer/update 测试 | 维护者 |
