"""MAT-06：轻量延迟统计，供 /api/metrics 与基准脚本读取。"""

from __future__ import annotations

import statistics
import threading
import time
from collections import deque


class LatencyWindow:
    def __init__(self, size: int = 200) -> None:
        self._values: deque[float] = deque(maxlen=size)
        self._lock = threading.Lock()

    def observe(self, seconds: float) -> None:
        with self._lock:
            self._values.append(float(seconds))

    def snapshot(self) -> dict:
        with self._lock:
            values = sorted(self._values)
        if not values:
            return {"count": 0, "p50_ms": None, "p95_ms": None, "last_ms": None}
        def pct(p: float) -> float:
            index = min(len(values) - 1, max(0, int(round((len(values) - 1) * p))))
            return round(values[index] * 1000, 2)
        return {
            "count": len(values),
            "p50_ms": pct(0.50),
            "p95_ms": pct(0.95),
            "last_ms": round(values[-1] * 1000, 2),
        }


LATENCY = LatencyWindow()


class timed:
    """with timed(): 记录一次推理耗时。"""

    def __enter__(self):
        self.started = time.perf_counter()
        return self

    def __exit__(self, *exc) -> None:
        LATENCY.observe(time.perf_counter() - self.started)
