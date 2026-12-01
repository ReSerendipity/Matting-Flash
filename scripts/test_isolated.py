"""在临时空权重/结果目录中运行测试，避免误用本机权重或污染用户数据。"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    extra_args = sys.argv[1:] if argv is None else argv
    with tempfile.TemporaryDirectory(prefix="matting-flash-tests-") as temp_dir:
        root = Path(temp_dir)
        weights = root / "weights"
        results = root / "results"
        weights.mkdir()
        results.mkdir()

        env = os.environ.copy()
        env["MATTING_WEIGHTS_DIR"] = str(weights)
        env["MATTING_RESULTS_DIR"] = str(results)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *extra_args]
        print(f"[isolated] weights={weights}", flush=True)
        print(f"[isolated] results={results}", flush=True)
        print(f"[isolated] command={' '.join(command)}", flush=True)
        completed = subprocess.run(command, cwd=PROJECT_ROOT, env=env, check=False)
        return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
