"""输入校验、单图/批量任务队列与失败重试。

MAT-01/03：批量只落盘不驻留内存；任务带 TTL/LRU；状态落 ``jobs.json``，
重启后未完成任务重新排队，已完成任务仍可预览/下载。
"""
from __future__ import annotations

import io
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from . import config
from .adapter import ModelNotReady
from .adapter import adapter as default_adapter
from .family_task_store import SQLiteTaskStore, TaskRecord

STATE_FILE = "jobs.json"


class JobState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELED = "canceled"
    INVALID = "invalid"


class InvalidFile(ValueError):
    pass


@dataclass
class Job:
    job_id: str
    filename: str
    state: JobState = JobState.QUEUED
    attempts: int = 0
    max_attempts: int = 2
    error: str = ""
    result_name: str = ""
    mask_name: str = ""
    width: int = 0
    height: int = 0
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    # 原始载荷只在磁盘上，内存里仅保留路径
    input_path: Path | None = field(default=None, repr=False)
    params: object = field(default=None, repr=False)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    mask_history: list[tuple[str, str]] = field(default_factory=list, repr=False)

    @property
    def raw_data(self) -> bytes:
        if self.input_path is None:
            return b""
        try:
            return Path(self.input_path).read_bytes()
        except OSError:
            return b""

    def to_dict(self) -> dict:
        preview = None
        if self.state == JobState.DONE:
            preview = {
                "original": f"/api/preview/{self.job_id}/original",
                "mask": f"/api/preview/{self.job_id}/mask",
                "result": f"/api/preview/{self.job_id}/result",
            }
        return {
            "job_id": self.job_id,
            "filename": self.filename,
            "state": self.state.value,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "error": self.error,
            "result_name": self.result_name,
            "mask_name": self.mask_name,
            "width": self.width,
            "height": self.height,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "preview": preview,
            "download_url": f"/results/{self.result_name}" if self.result_name else None,
        }


def validate_upload(filename: str, data: bytes) -> None:
    """校验扩展名、大小与真实图像可解码性。失败抛 InvalidFile。"""
    ext = Path(filename).suffix.lower()
    if ext not in config.ALLOWED_EXTENSIONS:
        raise InvalidFile(f"不支持的文件类型：{ext or '(无)'}")
    if len(data) > config.MAX_UPLOAD_MB * 1024 * 1024:
        raise InvalidFile(f"文件超过 {config.MAX_UPLOAD_MB}MB 上限")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise InvalidFile(f"无法解码图像：{exc}") from exc
    with Image.open(io.BytesIO(data)) as probe:
        w, h = probe.size
        if w > config.MAX_IMAGE_EDGE or h > config.MAX_IMAGE_EDGE:
            raise InvalidFile(f"图像边长超过 {config.MAX_IMAGE_EDGE}px 上限")


def validate_upload_path(filename: str, path: Path) -> None:
    """与 ``validate_upload`` 同语义，但不把整文件读进内存。"""
    ext = Path(filename).suffix.lower()
    if ext not in config.ALLOWED_EXTENSIONS:
        raise InvalidFile(f"不支持的文件类型：{ext or '(无)'}")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise InvalidFile(f"上传文件不可读：{exc}") from exc
    if size <= 0:
        raise InvalidFile("上传文件为空")
    if size > config.MAX_UPLOAD_MB * 1024 * 1024:
        raise InvalidFile(f"文件超过 {config.MAX_UPLOAD_MB}MB 上限")
    try:
        with Image.open(path) as probe:
            probe.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise InvalidFile(f"无法解码图像：{exc}") from exc
    with Image.open(path) as probe:
        w, h = probe.size
        if w > config.MAX_IMAGE_EDGE or h > config.MAX_IMAGE_EDGE:
            raise InvalidFile(f"图像边长超过 {config.MAX_IMAGE_EDGE}px 上限")


class MattingService:
    def __init__(
        self,
        adapter_instance=None,
        autostart: bool = True,
        *,
        restore: bool = False,
        persist: bool = True,
        task_store: SQLiteTaskStore | None = None,
    ) -> None:
        self.adapter = adapter_instance or default_adapter
        self._jobs: dict[str, Job] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._watchdog: threading.Thread | None = None
        self._persist_enabled = persist
        self._last_cleanup = 0.0
        self._task_store = task_store or SQLiteTaskStore(config.RESULTS_DIR.parent / "tasks.sqlite3")
        if restore:
            self._restore()
        if autostart:
            self.start()

    # ---- 生命周期 ----
    def start(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(target=self._run, daemon=True)
        self._worker.start()
        if config.JOB_TIMEOUT_SECONDS > 0 and (
            self._watchdog is None or not self._watchdog.is_alive()
        ):
            self._watchdog = threading.Thread(target=self._watchdog_loop, daemon=True)
            self._watchdog.start()

    def stop(self) -> None:
        self._stop.set()
        for worker in (self._worker, self._watchdog):
            if worker is not None and worker.is_alive() and worker is not threading.current_thread():
                worker.join(timeout=2.0)

    # ---- 状态落盘 ----
    def _state_path(self) -> Path:
        return config.RESULTS_DIR / STATE_FILE

    def _save_state(self) -> None:
        if not self._persist_enabled:
            return
        try:
            config.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
            with self._lock:
                payload = {
                    "version": 1,
                    "jobs": [
                        {
                            "job_id": job.job_id,
                            "filename": job.filename,
                            "state": job.state.value,
                            "attempts": job.attempts,
                            "max_attempts": job.max_attempts,
                            "error": job.error,
                            "result_name": job.result_name,
                            "mask_name": job.mask_name,
                            "width": job.width,
                            "height": job.height,
                            "created_at": job.created_at,
                            "started_at": job.started_at,
                            "finished_at": job.finished_at,
                            "input_path": str(job.input_path) if job.input_path else None,
                        }
                        for job in self._jobs.values()
                    ],
                }
            tmp = self._state_path().with_name(f".{STATE_FILE}.{uuid.uuid4().hex}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._state_path())
        except OSError:
            pass
        self._mirror_all()

    def _mirror_all(self) -> None:
        """FAM-02：把任务镜像到统一 TaskStore；jobs.json 仍是事实源。"""
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            status = {
                JobState.QUEUED: "pending",
                JobState.RUNNING: "running",
                JobState.DONE: "done",
                JobState.FAILED: "failed",
                JobState.CANCELED: "cancelled",
                JobState.INVALID: "failed",
            }.get(job.state, "failed")
            params = job.params
            if hasattr(params, "model_dump"):
                params = params.model_dump()
            elif not isinstance(params, dict):
                params = {}
            try:
                self._task_store.upsert(
                    TaskRecord(
                        task_id=job.job_id,
                        kind="matting",
                        status=status,
                        stage=job.state.value,
                        message=job.error or job.state.value,
                        progress=1.0 if status == "done" else 0.0,
                        created_at=job.created_at,
                        finished_at=job.finished_at,
                        error_code="MATTING_FAILED" if status == "failed" else "",
                        error_detail={"error": job.error} if job.error else None,
                        artifacts=[
                            {"name": name, "kind": kind}
                            for name, kind in (
                                (job.result_name, "result"),
                                (job.mask_name, "mask"),
                            )
                            if name
                        ],
                        params=params,
                        meta={
                            "filename": job.filename,
                            "width": job.width,
                            "height": job.height,
                            "attempts": job.attempts,
                        },
                    )
                )
            except Exception:  # noqa: BLE001 - mirror must not break queue
                continue

    def _restore(self) -> int:
        path = self._state_path()
        if not path.is_file():
            return 0
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            raw_jobs = data.get("jobs") if isinstance(data, dict) else None
            if not isinstance(raw_jobs, list):
                return 0
        except (OSError, ValueError):
            return 0
        restored = 0
        now = time.time()
        for raw in raw_jobs:
            if not isinstance(raw, dict):
                continue
            try:
                job = Job(
                    job_id=str(raw["job_id"]),
                    filename=str(raw.get("filename") or "upload.png"),
                    state=JobState(str(raw.get("state") or "failed")),
                    attempts=int(raw.get("attempts", 0)),
                    max_attempts=int(raw.get("max_attempts", 1)),
                    error=str(raw.get("error") or ""),
                    result_name=str(raw.get("result_name") or ""),
                    mask_name=str(raw.get("mask_name") or ""),
                    width=int(raw.get("width", 0)),
                    height=int(raw.get("height", 0)),
                    created_at=float(raw.get("created_at") or now),
                    started_at=raw.get("started_at"),
                    finished_at=raw.get("finished_at"),
                    input_path=Path(str(raw["input_path"])) if raw.get("input_path") else None,
                )
            except (KeyError, TypeError, ValueError):
                continue
            if job.input_path is not None and not job.input_path.is_file():
                if job.state == JobState.DONE and job.result_name:
                    if not (config.RESULTS_DIR / job.result_name).is_file():
                        job.state = JobState.FAILED
                        job.error = "结果文件已清理"
                else:
                    job.state = JobState.FAILED
                    job.error = job.error or "上传文件已清理"
            if job.state in (JobState.QUEUED, JobState.RUNNING):
                # 未完成任务重新排队；attempts 重置，避免重启即判死
                job.state = JobState.QUEUED
                job.attempts = 0
                job.error = ""
                job.started_at = None
                job.finished_at = None
            if job.state == JobState.DONE and not (config.RESULTS_DIR / job.result_name).is_file():
                job.state = JobState.FAILED
                job.error = "结果文件缺失，无法恢复"
            with self._lock:
                self._jobs[job.job_id] = job
            restored += 1
        self._mirror_all()
        return restored

    # ---- 单图 ----
    def submit_single(self, filename: str, data: bytes, params) -> dict:
        if self.adapter.state.value != "READY":
            raise ModelNotReady(self.adapter.detail)
        validate_upload(filename, data)
        image = Image.open(io.BytesIO(data))
        alpha_raw = self.adapter.predict(image)
        info = self.render_and_save(filename, image, alpha_raw, params)
        job = Job(
            job_id=uuid.uuid4().hex[:12],
            filename=filename,
            state=JobState.DONE,
            attempts=1,
            max_attempts=1,
            result_name=info["cutout_name"],
            mask_name=info["mask_name"],
            width=info["width"],
            height=info["height"],
            finished_at=time.time(),
            input_path=self._store_input(filename, data),
            params=params,
        )
        with self._lock:
            self._jobs[job.job_id] = job
        self._save_state()
        info.update(
            {
                "job_id": job.job_id,
                "state": "DONE",
                "preview": {
                    "original": f"/api/preview/{job.job_id}/original",
                    "mask": f"/api/preview/{job.job_id}/mask",
                    "result": f"/api/preview/{job.job_id}/result",
                },
                "download_url": f"/results/{job.result_name}",
            }
        )
        return info

    # ---- 批量 ----
    def _store_input(self, filename: str, data: bytes) -> Path:
        spool = config.spool_dir()
        spool.mkdir(parents=True, exist_ok=True)
        suffix = Path(filename).suffix.lower()
        if suffix not in config.ALLOWED_EXTENSIONS:
            suffix = ".bin"
        path = spool / f"upload-{uuid.uuid4().hex[:12]}{suffix}"
        path.write_bytes(data)
        return path

    def submit_batch(self, files: list[tuple[str, bytes]], params) -> list[Job]:
        """兼容旧调用的内存入口；落盘后复用路径版本。"""
        staged = [(filename, self._store_input(filename, data)) for filename, data in files]
        return self.submit_batch_paths(staged, params)

    def submit_batch_paths(self, files: list[tuple[str, Path]], params) -> list[Job]:
        if len(files) > config.MAX_BATCH_FILES:
            raise InvalidFile(f"单次最多 {config.MAX_BATCH_FILES} 个文件")
        jobs: list[Job] = []
        for filename, path in files:
            job = Job(
                job_id=uuid.uuid4().hex[:12],
                filename=filename,
                max_attempts=config.MAX_RETRY_ATTEMPTS + 1,
                input_path=Path(path),
                params=params,
            )
            try:
                validate_upload_path(filename, job.input_path)
            except InvalidFile as exc:
                job.state = JobState.INVALID
                job.error = str(exc)
            with self._lock:
                self._jobs[job.job_id] = job
            jobs.append(job)
        self._save_state()
        self._cleanup()
        return jobs

    def get_job(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self) -> list[dict]:
        with self._lock:
            return [j.to_dict() for j in self._jobs.values()]

    def list_jobs_page(self, offset: int = 0, limit: int = 50) -> dict:
        with self._lock:
            ordered = sorted(self._jobs.values(), key=lambda item: item.created_at, reverse=True)
            total = len(ordered)
            page = ordered[max(0, offset) : max(0, offset) + max(1, min(limit, 200))]
            return {
                "jobs": [job.to_dict() for job in page],
                "total": total,
                "offset": max(0, offset),
                "limit": max(1, min(limit, 200)),
            }

    def list_page(
        self,
        offset: int = 0,
        limit: int = 50,
        *,
        status: str | None = None,
        query: str | None = None,
    ) -> dict:
        """FAM-02：统一任务分页视图，数据来自 SQLite 镜像。"""
        return self._task_store.list_page(offset, limit, status=status, kind="matting", query=query)

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            if job.state in (JobState.QUEUED, JobState.RUNNING):
                job.cancel_event.set()
                job.state = JobState.CANCELED
                job.error = "用户取消"
                job.finished_at = time.time()
                self._save_state()
                return True
            return False

    def retry(self, job_id: str) -> Job | None:
        """为失败/无效任务生成一个新的排队任务（新 job_id），原记录保留。"""
        with self._lock:
            src = self._jobs.get(job_id)
        if src is None or src.state not in (JobState.FAILED, JobState.INVALID):
            return None
        job = Job(
            job_id=uuid.uuid4().hex[:12],
            filename=src.filename,
            max_attempts=src.max_attempts,
            input_path=src.input_path,
            params=src.params,
        )
        try:
            if job.input_path is None:
                raise InvalidFile("原始上传文件已清理")
            validate_upload_path(job.filename, job.input_path)
        except InvalidFile as exc:
            job.state = JobState.INVALID
            job.error = str(exc)
        with self._lock:
            self._jobs[job.job_id] = job
        self._save_state()
        return job

    # ---- 处理 ----
    def render_and_save(self, filename: str, image: Image.Image, alpha_raw, params) -> dict:
        from .export_png import alpha_to_image, composite_rgba, save_transparent
        from .postprocess import apply_alpha

        fmt = str(getattr(params, "output_format", "png") or "png").lower()
        ext = fmt if fmt in ("png", "webp", "avif") else "png"
        alpha = apply_alpha(alpha_raw, params)
        stem = Path(filename).stem
        cutout_name = f"{stem}_cutout_{uuid.uuid4().hex[:6]}.{ext}"
        mask_name = f"{stem}_mask_{uuid.uuid4().hex[:6]}.png"
        save_transparent(composite_rgba(image, alpha), config.RESULTS_DIR / cutout_name, ext)
        alpha_to_image(alpha).save(config.RESULTS_DIR / mask_name, format="PNG")
        return {
            "cutout_name": cutout_name,
            "mask_name": mask_name,
            "width": image.width,
            "height": image.height,
        }

    def _is_canceled(self, job: Job) -> bool:
        return job.state == JobState.CANCELED or job.cancel_event.is_set()

    def process_job(self, job: Job) -> None:
        """同步处理一个任务，含重试。供 worker 与测试共用。"""
        while job.attempts < job.max_attempts:
            if self._is_canceled(job):
                return
            job.state = JobState.RUNNING
            job.started_at = time.time()
            try:
                if self.adapter.state.value != "READY":
                    raise ModelNotReady(self.adapter.detail)
                if job.input_path is None or not Path(job.input_path).is_file():
                    raise InvalidFile("原始上传文件已清理")
                image = Image.open(job.input_path)
                alpha_raw = self.adapter.predict(image)
                if self._is_canceled(job):
                    return
                info = self.render_and_save(job.filename, image, alpha_raw, job.params)
                job.result_name = info["cutout_name"]
                job.mask_name = info["mask_name"]
                job.width = info["width"]
                job.height = info["height"]
                job.state = JobState.DONE
                job.error = ""
                job.finished_at = time.time()
                self._save_state()
                return
            except Exception as exc:
                if self._is_canceled(job):
                    return
                job.attempts += 1
                job.error = str(exc)
        if not self._is_canceled(job):
            job.state = JobState.FAILED
            job.finished_at = time.time()
            self._save_state()

    def _watchdog_loop(self) -> None:
        """MAT-04：推理超过硬超时后把任务推进到 FAILED，避免永久 RUNNING。

        推理线程本身无法被安全强杀；watchdog 只负责状态与持久化，下一次
        worker 轮询会跳过该任务，不再重复占用。
        """
        timeout = max(0.0, float(config.JOB_TIMEOUT_SECONDS))
        if timeout <= 0:
            return
        while not self._stop.wait(1.0):
            now = time.time()
            expired: list[Job] = []
            with self._lock:
                for job in self._jobs.values():
                    if (
                        job.state == JobState.RUNNING
                        and job.started_at is not None
                        and now - job.started_at > timeout
                    ):
                        job.state = JobState.FAILED
                        job.error = f"推理超时（>{timeout:.0f}s）"
                        job.cancel_event.set()
                        job.finished_at = now
                        expired.append(job)
            if expired:
                self._save_state()

    def _run(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            if now - self._last_cleanup > 2.0:
                self._cleanup()
                self._last_cleanup = now
            with self._lock:  # 快照：避免批量提交时并发改字典
                pending = [j for j in self._jobs.values() if j.state == JobState.QUEUED]
            if not pending:
                self._stop.wait(0.2)
                continue
            job = sorted(pending, key=lambda j: j.created_at)[0]
            if job.state == JobState.QUEUED:
                self.process_job(job)
            self._stop.wait(0.05)

    # ---- 蒙版精修（MAT-05） ----
    def edit_mask(self, job_id: str, strokes: list[dict]) -> dict | None:
        """按圆形笔刷修改结果 alpha；保存新版本并记录历史供撤销。"""
        from PIL import ImageDraw

        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state != JobState.DONE or not job.result_name:
                return None
        source = config.RESULTS_DIR / job.result_name
        if not source.is_file():
            return None
        image = Image.open(source).convert("RGBA")
        draw = ImageDraw.Draw(image)
        for stroke in strokes:
            try:
                x = float(stroke.get("x"))
                y = float(stroke.get("y"))
                radius = max(0.5, min(512.0, float(stroke.get("radius", 12))))
            except (TypeError, ValueError):
                continue
            value = 0 if str(stroke.get("mode", "erase")) == "erase" else 255
            draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=(255, 255, 255, value))
        with self._lock:
            job.mask_history.append((job.result_name, job.mask_name))
            if len(job.mask_history) > 20:
                job.mask_history.pop(0)
        stem = Path(job.result_name).stem.rsplit("_edit_", 1)[0]
        result_name = f"{stem}_edit_{uuid.uuid4().hex[:6]}.png"
        mask_name = f"{stem}_edit_{uuid.uuid4().hex[:6]}_mask.png"
        image.save(config.RESULTS_DIR / result_name, "PNG")
        image.getchannel("A").save(config.RESULTS_DIR / mask_name, "PNG")
        with self._lock:
            job.result_name = result_name
            job.mask_name = mask_name
        self._save_state()
        return job.to_dict()

    def undo_mask(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or not job.mask_history:
                return None
            job.result_name, job.mask_name = job.mask_history.pop()
        self._save_state()
        return job.to_dict()

    # ---- TTL / LRU ----
    def _terminal(self, job: Job) -> bool:
        return job.state in (JobState.DONE, JobState.FAILED, JobState.INVALID, JobState.CANCELED)

    def _remove_job(self, job: Job) -> None:
        with self._lock:
            self._jobs.pop(job.job_id, None)
        for name in (job.result_name, job.mask_name):
            if name:
                try:
                    (config.RESULTS_DIR / name).unlink(missing_ok=True)
                except OSError:
                    pass
        if job.input_path is not None:
            try:
                path = Path(job.input_path)
                path.unlink(missing_ok=True)
                parent = path.parent
                if parent != config.spool_dir() and parent.name.startswith("upload-"):
                    parent.rmdir()
            except OSError:
                pass

    def _cleanup(self, now: float | None = None) -> int:
        current = time.time() if now is None else now
        removed = 0
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            ended = job.finished_at or job.created_at
            if self._terminal(job) and current - ended > config.JOB_TTL_SECONDS:
                self._remove_job(job)
                removed += 1
        with self._lock:
            jobs = list(self._jobs.values())
        overflow = len(jobs) - config.MAX_JOBS
        if overflow > 0:
            terminal = sorted(
                (job for job in jobs if self._terminal(job)),
                key=lambda item: item.finished_at or item.created_at,
            )
            for job in terminal[:overflow]:
                self._remove_job(job)
                removed += 1
        if removed:
            self._save_state()
        return removed
