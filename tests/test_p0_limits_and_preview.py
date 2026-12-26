"""MAT-01/02/03：批量流式限额、二进制预览、TTL/LRU 与重启恢复。"""

from __future__ import annotations

import io
import time
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

from app import config
from app.adapter import ModelState
from app.postprocess import PostParams
from app.queue import JobState, MattingService


class ReadyAdapter:
    state = ModelState.READY
    detail = "fake"

    def predict(self, image):
        w, h = image.size
        return np.ones((h, w), dtype=np.float32)


def png_bytes(width: int = 32, height: int = 24, color=(10, 20, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def test_batch_count_limit_is_413_without_spool_residue(tmp_path: Path, monkeypatch):
    from app import main as main_mod

    spool = tmp_path / "spool"
    monkeypatch.setattr(config, "spool_dir", lambda: spool)
    service = MattingService(ReadyAdapter(), autostart=False)
    monkeypatch.setattr(main_mod, "service", service)
    client = TestClient(main_mod.app, base_url="http://test")
    files = [("files", (f"{i}.png", png_bytes(), "image/png")) for i in range(51)]
    response = client.post("/api/batch", files=files, data={"params": "{}"})
    assert response.status_code == 413, response.text
    assert response.json()["detail"]["code"] == "PAYLOAD_TOO_LARGE"
    assert not spool.exists() or list(spool.iterdir()) == []


def test_batch_streams_to_disk_not_into_job_memory(tmp_path: Path, monkeypatch):
    from app import main as main_mod

    monkeypatch.setattr(config, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(config, "spool_dir", lambda: tmp_path / "spool")
    service = MattingService(ReadyAdapter(), autostart=False)
    monkeypatch.setattr(main_mod, "service", service)
    client = TestClient(main_mod.app, base_url="http://test")
    response = client.post(
        "/api/batch",
        files=[("files", ("a.png", png_bytes(), "image/png")), ("files", ("b.png", png_bytes(), "image/png"))],
        data={"params": "{}"},
    )
    assert response.status_code == 200, response.text
    jobs = response.json()["jobs"]
    assert len(jobs) == 2
    for item in jobs:
        job = service.get_job(item["job_id"])
        assert job is not None and job.input_path is not None
        assert job.input_path.is_file()
        assert "raw_data" not in job.__dict__


def test_single_response_is_metadata_and_previews_are_binary(tmp_path: Path, monkeypatch):
    from app import main as main_mod

    monkeypatch.setattr(config, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(config, "spool_dir", lambda: tmp_path / "spool")
    service = MattingService(ReadyAdapter(), autostart=False)
    monkeypatch.setattr(main_mod, "service", service)
    client = TestClient(main_mod.app, base_url="http://test")
    payload = png_bytes(4096, 4096, color=(120, 90, 60))
    response = client.post(
        "/api/matting/single",
        files={"file": ("big.png", payload, "image/png")},
        data={"params": "{}"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(response.content) < 1_000_000, len(response.content)
    assert "base64" not in response.text
    assert body["preview"]["original"].endswith("/original")
    job_id = body["job_id"]
    for kind in ("original", "mask", "result"):
        preview = client.get(f"/api/preview/{job_id}/{kind}")
        assert preview.status_code == 200, (kind, preview.text)
        assert preview.headers["content-type"].startswith("image/")
        assert preview.headers["accept-ranges"] == "bytes"
        etag = preview.headers["etag"]
        assert client.get(f"/api/preview/{job_id}/{kind}", headers={"If-None-Match": etag}).status_code == 304
        partial = client.get(f"/api/preview/{job_id}/{kind}", headers={"Range": "bytes=0-3"})
        assert partial.status_code == 206
        assert len(partial.content) == 4
    original = client.get(f"/preview/{job_id}/original")
    assert original.status_code == 200 and original.content == payload


def test_ttl_cleanup_removes_job_files(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(config, "spool_dir", lambda: tmp_path / "spool")
    monkeypatch.setattr(config, "JOB_TTL_SECONDS", 3600)
    service = MattingService(ReadyAdapter(), autostart=False)
    info = service.submit_single("a.png", png_bytes(), PostParams())
    job = service.get_job(info["job_id"])
    assert job is not None and job.state == JobState.DONE
    assert (config.RESULTS_DIR / job.result_name).is_file()
    removed = service._cleanup(now=time.time() + 7200)
    assert removed == 1
    assert service.get_job(job.job_id) is None
    assert not (config.RESULTS_DIR / job.result_name).exists()
    assert job.input_path is not None and not job.input_path.exists()


def test_restart_restores_done_job_and_requeues_unfinished(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(config, "spool_dir", lambda: tmp_path / "spool")
    first = MattingService(ReadyAdapter(), autostart=False)
    info = first.submit_single("a.png", png_bytes(), PostParams())
    done_id = info["job_id"]
    queued = first.submit_batch([("b.png", png_bytes())], PostParams())[0]
    queued.state = JobState.RUNNING
    first._save_state()

    second = MattingService(ReadyAdapter(), autostart=False, restore=True)
    restored_done = second.get_job(done_id)
    assert restored_done is not None and restored_done.state == JobState.DONE
    assert (config.RESULTS_DIR / restored_done.result_name).is_file()
    restored_queued = second.get_job(queued.job_id)
    assert restored_queued is not None and restored_queued.state == JobState.QUEUED
    assert restored_queued.attempts == 0


def test_jobs_list_pagination(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(config, "spool_dir", lambda: tmp_path / "spool")
    service = MattingService(ReadyAdapter(), autostart=False)
    service.submit_batch([(f"{i}.png", png_bytes()) for i in range(5)], PostParams())
    page = service.list_jobs_page(offset=1, limit=2)
    assert page["total"] == 5 and len(page["jobs"]) == 2
    assert page["offset"] == 1 and page["limit"] == 2
