from __future__ import annotations

import time

from app.queue import Job, JobState, MattingService


def test_task_store_mirror_and_pagination(tmp_path, monkeypatch):
    from app import config

    monkeypatch.setattr(config, "RESULTS_DIR", tmp_path / "results")
    service = MattingService(autostart=False)
    job = Job(job_id="mat-1", filename="a.png", state=JobState.DONE, finished_at=time.time())
    service._jobs[job.job_id] = job
    service._save_state()
    page = service.list_page(limit=1)
    assert page["total"] == 1
    assert page["items"][0]["task_id"] == "mat-1"
    assert page["items"][0]["status"] == "done"
