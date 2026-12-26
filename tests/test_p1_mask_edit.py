"""MAT-05：蒙版笔刷编辑与撤销、批量 ZIP 端点契约。"""

from __future__ import annotations

from PIL import Image

from app import config
from app.queue import Job, JobState, MattingService


def test_mask_brush_edit_and_undo(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "RESULTS_DIR", tmp_path)
    result = tmp_path / "cutout.png"
    mask = tmp_path / "mask.png"
    Image.new("RGBA", (32, 32), (255, 0, 0, 255)).save(result)
    Image.new("L", (32, 32), 255).save(mask)
    service = MattingService(autostart=False, persist=False)
    job = Job(
        job_id="j1", filename="a.png", state=JobState.DONE,
        result_name=result.name, mask_name=mask.name, width=32, height=32,
    )
    service._jobs[job.job_id] = job
    edited = service.edit_mask("j1", [{"x": 16, "y": 16, "radius": 8, "mode": "erase"}])
    assert edited is not None
    assert edited["result_name"] != "cutout.png"
    alpha = Image.open(tmp_path / edited["result_name"]).getchannel("A")
    assert alpha.getpixel((16, 16)) == 0
    undone = service.undo_mask("j1")
    assert undone["result_name"] == "cutout.png"
    assert service.undo_mask("j1") is None
