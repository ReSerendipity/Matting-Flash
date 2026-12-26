"""MAT-04：推理硬超时后任务不得永久停在 RUNNING。"""
from __future__ import annotations

import time
from pathlib import Path

from PIL import Image

from app import config
from app.adapter import ModelState
from app.queue import JobState, MattingService


class _SlowAdapter:
    state = ModelState.READY
    detail = "fake"

    def predict(self, image):
        time.sleep(3.0)
        return None


def test_running_job_times_out_and_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(config, "JOB_TIMEOUT_SECONDS", 0.15)
    image_path = tmp_path / "input.png"
    Image.new("RGB", (16, 16), (255, 0, 0)).save(image_path)

    service = MattingService(adapter_instance=_SlowAdapter(), autostart=True, persist=False)
    try:
        (job,) = service.submit_batch_paths([("input.png", image_path)], params=None)
        deadline = time.time() + 4.0
        while time.time() < deadline and job.state != JobState.FAILED:
            time.sleep(0.1)
        assert job.state == JobState.FAILED
        assert "超时" in job.error
        assert job.finished_at is not None
    finally:
        service.stop()


class _LateAdapter:
    """超时后仍会返回结果的适配器，用于验证晚到结果不得覆盖 FAILED。"""

    state = ModelState.READY
    detail = "fake"

    def predict(self, image):
        time.sleep(0.6)
        return None


def test_late_result_does_not_overwrite_timeout(tmp_path, monkeypatch):
    """MAT-04：watchdog 置 FAILED 并 set cancel_event 后，晚到结果必须被丢弃。"""
    monkeypatch.setattr(config, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(config, "JOB_TIMEOUT_SECONDS", 0.15)
    image_path = tmp_path / "input.png"
    Image.new("RGB", (16, 16), (0, 255, 0)).save(image_path)

    service = MattingService(adapter_instance=_LateAdapter(), autostart=True, persist=False)
    try:
        (job,) = service.submit_batch_paths([("input.png", image_path)], params=None)
        deadline = time.time() + 4.0
        while time.time() < deadline and job.state != JobState.FAILED:
            time.sleep(0.05)
        assert job.state == JobState.FAILED
        # 等适配器返回（0.6s）后确认状态没有被 process_job 改成 DONE。
        time.sleep(0.9)
        assert job.state == JobState.FAILED
        assert job.result_name == ""
    finally:
        service.stop()
