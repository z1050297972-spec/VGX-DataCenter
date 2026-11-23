"""Pika 逐集 JSON 事件适配；复用终端有界分行，不从日志推断成功。"""

import json
from dataclasses import replace
from typing import Literal, cast

from rdp.jobs.terminal._agibot2lerobot import Agibot2LerobotParser
from rdp.jobs.terminal.types import TerminalUpdate
from rdp.jobs.types import JobProgress
from rdp.tools.pika_managed._spec import MAX_EPISODES


class Pika2LerobotParser(Agibot2LerobotParser):
    """每条命令只允许进入预先安排的一个阶段，避免工具改变作业阶段顺序。"""

    def __init__(
        self,
        stage_count: int,
        first_stage: int,
        stage: Literal["preview", "scan", "convert"],
        *,
        expected: int | None = None,
    ) -> None:
        """固定作业阶段；定向预检和编码额外要求同一个冻结总数。"""
        super().__init__(stage_count, first_stage)
        self.stage = stage
        self.total = expected
        self.invalid = False

    def feed(self, chunk: bytes) -> TerminalUpdate:
        """同一次调用合并异常事件；读出器再按进程去重。"""
        return self._with_warning(super().feed(chunk))

    def finish(self) -> TerminalUpdate:
        """末行同样遵循阶段与计数约束。"""
        return self._with_warning(super().finish())

    def _with_warning(self, update: TerminalUpdate) -> TerminalUpdate:
        """异常事件只提示一次，不移除同一批次里的合法进度。"""
        if not self.invalid:
            return update
        self.invalid = False
        return replace(update, warning="忽略不合法或倒退的 Pika 进度事件")

    def _record(self, lines: list[str]) -> bool:
        """区分普通日志和事件，解析后校验总数边界和单调性。"""
        raw = bytes(self.pending).strip()
        self.pending.clear()
        if not raw.startswith(b'{"event"'):
            lines.append(raw.decode("utf-8", errors="replace"))
            return False
        try:
            value: object = json.loads(raw)
        except (ValueError, RecursionError):
            value = None
        if not isinstance(value, dict):
            self.invalid = True
            return False
        event = cast(dict[str, object], value)
        done, total = event.get("done"), event.get("total")
        if (
            event.get("event") != "progress"
            or event.get("stage") != self.stage
            or type(done) is not int
            or not 0 <= done <= MAX_EPISODES
            or (total is not None and (type(total) is not int or not done <= total <= MAX_EPISODES))
            or (self.total is not None and total != self.total)
            or (self.latest is not None and done < self.latest.done)
        ):
            self.invalid = True
            return False
        self.total = total
        self.latest = JobProgress(
            stage_index=self.first_stage,
            stage_count=self.stage_count,
            stage_name={"preview": "读取文件", "scan": "扫描", "convert": "转换"}[self.stage],
            done=done,
            total=total,
            unit="集",
            warning_count=0,
            failed_items=0,
            total_items=0,
        )
        return True
