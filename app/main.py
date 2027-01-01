"""Matting-Flash 本地 Web 工作台（默认仅监听 127.0.0.1）。"""
from __future__ import annotations

import json
import mimetypes
import os
import shutil
import uuid
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from . import __version__, config
from .adapter import ModelNotReady, adapter
from .family_health import install_healthz
from .family_media import ranged_file_response
from .family_security import install_local_security
from .metrics import LATENCY
from .postprocess import PostParams, reset_params
from .queue import InvalidFile, MattingService

app = FastAPI(title="Matting-Flash", version=__version__)
install_local_security(app)
install_healthz(app, "Matting-Flash", __version__, model_state="see /api/status")
service = MattingService(restore=True)


def _parse_params(raw: str | None) -> PostParams:
    data = json.loads(raw) if raw else {}
    p = PostParams(
        feather_radius=float(data.get("feather_radius", 0.0)),
        threshold=data.get("threshold"),
        binarize=bool(data.get("binarize", False)),
        erode=int(data.get("erode", 0)),
        dilate=int(data.get("dilate", 0)),
        output_format=str(data.get("output_format", "png")),
    )
    p.validate()
    return p


def _too_large(message: str) -> HTTPException:
    return HTTPException(status_code=413, detail={"code": "PAYLOAD_TOO_LARGE", "message": message})


async def _stage_upload(upload: UploadFile, path: Path, batch_used: int) -> tuple[int, int]:
    """流式写盘；返回 (本文件字节, 批量累计字节)。超限抛 413。"""
    file_bytes = 0
    total = batch_used
    per_file = config.MAX_UPLOAD_MB * 1024 * 1024
    batch_cap = config.MAX_BATCH_MB * 1024 * 1024
    with path.open("wb") as out:
        while True:
            chunk = await upload.read(config.UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            file_bytes += len(chunk)
            total += len(chunk)
            if file_bytes > per_file:
                raise _too_large(f"单个文件超过 {config.MAX_UPLOAD_MB}MB")
            if total > batch_cap:
                raise _too_large(f"批量总大小超过 {config.MAX_BATCH_MB}MB")
            out.write(chunk)
    if file_bytes == 0:
        raise HTTPException(status_code=400, detail={"code": "EMPTY_FILE", "message": "上传文件为空"})
    return file_bytes, total


@app.get("/api/status")
def status() -> dict:
    out = adapter.status_dict()
    ready = out.get("state") == "READY"
    # 桌面壳契约字段：ready/missing_weights 与 weights_dir/results_dir/version 一一对应，
    # 缺权重时 ready=false 且明确列出候选权重文件名，绝不伪造就绪或推理。
    out["ready"] = ready
    out["missing_weights"] = [] if ready else [
        name for name in config.WEIGHT_FILES if not (config.WEIGHTS_DIR / name).is_file()
    ]
    out["version"] = __version__
    out["results_dir"] = str(config.RESULTS_DIR)
    out["defaults"] = reset_params()
    out["max_upload_mb"] = config.MAX_UPLOAD_MB
    out["max_batch_files"] = config.MAX_BATCH_FILES
    out["max_batch_mb"] = config.MAX_BATCH_MB
    out["allowed_extensions"] = sorted(config.ALLOWED_EXTENSIONS)
    return out


@app.get("/api/metrics")
def metrics() -> dict:
    """MAT-06：推理延迟窗口与实验开关；不触发推理。"""
    return {
        "latency": LATENCY.snapshot(),
        "optimizations": {
            "warmup": config.WARMUP,
            "channels_last": config.CHANNELS_LAST,
            "torch_compile": config.TORCH_COMPILE,
        },
    }


@app.post("/api/matting/single")
async def matting_single(
    file: UploadFile = File(...),  # noqa: B008 - FastAPI 依赖注入要求默认值
    params: str | None = Form(None),  # noqa: B008
) -> JSONResponse:
    p = _parse_params(params)
    limit = config.MAX_UPLOAD_MB * 1024 * 1024 + 1
    data = await file.read(limit)
    if len(data) >= limit:
        raise _too_large(f"文件超过 {config.MAX_UPLOAD_MB}MB")
    try:
        # 推理是阻塞调用：放线程池，避免占住事件循环导致页面轮询/状态端点假死
        info = await run_in_threadpool(
            service.submit_single, file.filename or "upload.png", data, p
        )
    except ModelNotReady as exc:
        raise HTTPException(status_code=409, detail={"code": "MODEL_NOT_READY", "message": str(exc)}) from exc
    except InvalidFile as exc:
        raise HTTPException(status_code=400, detail={"code": "INVALID_FILE", "message": str(exc)}) from exc
    # MAT-02：JSON 只返回尺寸/耗时/URL，不再内嵌三份 base64
    return JSONResponse(
        {
            "state": "DONE",
            "job_id": info["job_id"],
            "width": info["width"],
            "height": info["height"],
            "cutout_name": info["cutout_name"],
            "mask_name": info["mask_name"],
            "preview": info["preview"],
            "download_url": info["download_url"],
        }
    )


@app.post("/api/batch")
async def batch_submit(
    files: list[UploadFile] = File(...),  # noqa: B008 - FastAPI 依赖注入要求默认值
    params: str | None = Form(None),  # noqa: B008
) -> JSONResponse:
    p = _parse_params(params)
    if len(files) > config.MAX_BATCH_FILES:
        raise _too_large(f"单次最多 {config.MAX_BATCH_FILES} 个文件")
    batch_dir = config.spool_dir() / f"upload-{uuid.uuid4().hex[:12]}"
    batch_dir.mkdir(parents=True, exist_ok=True)
    staged: list[tuple[str, Path]] = []
    total = 0
    try:
        for index, upload in enumerate(files):
            filename = upload.filename or f"upload-{index}.png"
            suffix = Path(filename).suffix.lower()
            if suffix not in config.ALLOWED_EXTENSIONS:
                suffix = ".bin"
            path = batch_dir / f"{index:03d}{suffix}"
            _, total = await _stage_upload(upload, path, total)
            staged.append((filename, path))
    except HTTPException:
        shutil.rmtree(batch_dir, ignore_errors=True)
        raise
    except OSError as exc:
        shutil.rmtree(batch_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail={"code": "SPOOL_FAILED", "message": f"上传暂存失败: {exc}"}) from exc
    jobs = service.submit_batch_paths(staged, p)
    return JSONResponse(
        {
            "jobs": [j.to_dict() for j in jobs],
            "total": len(jobs),
            "max_files": config.MAX_BATCH_FILES,
            "max_batch_mb": config.MAX_BATCH_MB,
        }
    )


@app.get("/api/jobs")
def jobs_list(offset: int = 0, limit: int = 50) -> JSONResponse:
    if offset < 0 or limit < 1 or limit > 200:
        raise HTTPException(status_code=400, detail={"code": "INVALID_PAGING"})
    return JSONResponse(service.list_jobs_page(offset, limit))


@app.get("/api/tasks")
def tasks_list(offset: int = 0, limit: int = 50, status: str | None = None, q: str | None = None) -> JSONResponse:
    """FAM-02：统一任务列表，分页/状态/关键词筛选。"""
    if offset < 0 or limit < 1 or limit > 200:
        raise HTTPException(status_code=400, detail={"code": "INVALID_PAGING"})
    return JSONResponse(service.list_page(offset, limit, status=status, query=q))


@app.get("/api/jobs/{job_id}")
def job_get(job_id: str) -> JSONResponse:
    job = service.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    return JSONResponse(job.to_dict())


@app.post("/api/jobs/{job_id}/cancel")
def job_cancel(job_id: str) -> JSONResponse:
    if not service.cancel(job_id):
        raise HTTPException(status_code=409, detail={"code": "CANNOT_CANCEL"})
    return JSONResponse({"ok": True})


@app.post("/api/jobs/{job_id}/mask/edit")
async def mask_edit(job_id: str, request: Request) -> JSONResponse:
    """MAT-05：圆形蒙版笔刷；erase/restore 均写入 alpha。"""
    body = await request.json()
    strokes = body.get("strokes") if isinstance(body, dict) else None
    if not isinstance(strokes, list) or not strokes:
        raise HTTPException(status_code=400, detail={"code": "INVALID_STROKES", "message": "strokes 不能为空"})
    job = service.edit_mask(job_id, strokes)
    if job is None:
        raise HTTPException(status_code=409, detail={"code": "NOT_EDITABLE", "message": "任务未完成或结果已清理"})
    return JSONResponse(job)


@app.post("/api/jobs/{job_id}/mask/undo")
def mask_undo(job_id: str) -> JSONResponse:
    job = service.undo_mask(job_id)
    if job is None:
        raise HTTPException(status_code=409, detail={"code": "NOTHING_TO_UNDO"})
    return JSONResponse(job)


@app.get("/api/batch/zip")
def jobs_zip(ids: str = "") -> Response:
    """MAT-05：批量 ZIP 先落临时文件再分块发送，不在内存拼整包。"""
    import os as _os
    import tempfile
    import zipfile

    from starlette.background import BackgroundTask

    wanted = [item.strip() for item in ids.split(",") if item.strip()]
    if not wanted:
        raise HTTPException(status_code=400, detail={"code": "NO_JOBS"})
    descriptor, raw_tmp = tempfile.mkstemp(prefix="matting-batch-", suffix=".zip")
    _os.close(descriptor)
    tmp = Path(raw_tmp)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
            for job_id in wanted:
                job = service.get_job(job_id)
                if job is None or job.state.value != "done" or not job.result_name:
                    continue
                path = config.RESULTS_DIR / job.result_name
                if path.is_file():
                    archive.write(path, arcname=path.name)
        return FileResponse(
            tmp,
            media_type="application/zip",
            filename="matting-batch.zip",
            background=BackgroundTask(lambda: tmp.unlink(missing_ok=True)),
        )
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


@app.post("/api/jobs/{job_id}/retry")
def job_retry(job_id: str) -> JSONResponse:
    job = service.retry(job_id)
    if job is None:
        raise HTTPException(status_code=409, detail={"code": "CANNOT_RETRY"})
    # 重试是新建一条任务记录：原失败记录保留，新 job 进入队列
    return JSONResponse({"ok": True, "job": job.to_dict()})


def _preview_path(job_id: str, kind: str) -> tuple[Path, str]:
    job = service.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    if kind == "original":
        path = job.input_path
        if path is None or not Path(path).is_file():
            raise HTTPException(status_code=404, detail={"code": "ORIGINAL_GONE"})
        media_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    elif kind == "mask":
        path = config.RESULTS_DIR / job.mask_name if job.mask_name else None
        media_type = "image/png"
    elif kind == "result":
        path = config.RESULTS_DIR / job.result_name if job.result_name else None
        media_type = mimetypes.guess_type(str(path))[0] if path else "image/png"
    else:
        raise HTTPException(status_code=404, detail={"code": "UNKNOWN_PREVIEW"})
    if path is None or not Path(path).is_file():
        raise HTTPException(status_code=404, detail={"code": "PREVIEW_GONE"})
    resolved = Path(path).resolve()
    results = config.RESULTS_DIR.resolve()
    if kind != "original" and results not in resolved.parents:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    return resolved, media_type


@app.get("/api/preview/{job_id}/{kind}")
def preview_api(request: Request, job_id: str, kind: str) -> Response:
    path, media_type = _preview_path(job_id, kind)
    return ranged_file_response(request, path, media_type=media_type)


@app.get("/preview/{job_id}/{kind}")
def preview_short(request: Request, job_id: str, kind: str) -> Response:
    """与工单文字一致的无 /api 前缀别名。"""
    path, media_type = _preview_path(job_id, kind)
    return ranged_file_response(request, path, media_type=media_type)


@app.get("/results/{name}")
def result_file(name: str) -> FileResponse:
    # 规范化后校验必须落在 RESULTS_DIR 内，阻止 ../ 或同前缀兄弟目录逃逸
    results_root = os.path.realpath(config.RESULTS_DIR)
    path = os.path.realpath(os.path.join(results_root, os.path.basename(name)))
    if not path.startswith(results_root + os.sep) or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(Path(__file__).resolve().parent.parent / "static" / "index.html")


try:
    from app.family_licensing import register_license_routes

    _repo_root = Path(__file__).resolve().parent.parent
    register_license_routes(app, _repo_root, _repo_root / "data" / "licenses")
except Exception:  # noqa: BLE001 - 许可页缺失不得阻断主应用
    import logging

    logging.getLogger(__name__).exception("注册许可路由失败")
