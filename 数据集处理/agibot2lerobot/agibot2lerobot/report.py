"""日志与进度上报。

人读的日志走 stderr；加了 --events 时，每个事件另写一行 JSON（给数据中心这类调用方解析）。
"""

from __future__ import annotations

import json
import sys
import time


class Reporter:
    def __init__(self, events_path: str | None = None):
        self._events = None
        if events_path == "-":
            self._events = sys.stdout
        elif events_path:
            self._events = open(events_path, "a", encoding="utf-8")  # noqa: SIM115
        self._last_progress = 0.0

    def event(self, kind: str, **fields) -> None:
        if self._events is not None:
            self._events.write(json.dumps({"event": kind, "time": time.time(), **fields}, ensure_ascii=False) + "\n")
            self._events.flush()

    def log(self, message: str, **fields) -> None:
        print(message, file=sys.stderr, flush=True)
        self.event("log", message=message, **fields)

    def progress(self, stage: str, done: int, total: int, **fields) -> None:
        self.event("progress", stage=stage, done=done, total=total, **fields)
        now = time.time()
        if done == total or now - self._last_progress >= 2.0:
            self._last_progress = now
            print(f"  [{stage}] {done}/{total}", file=sys.stderr, flush=True)


class ToolError(Exception):
    """可预期的失败（缺文件、空间不够、目标已存在等），只打印信息，不打印调用栈。"""
