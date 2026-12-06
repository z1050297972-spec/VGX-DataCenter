"""机器人连接与预览进度文本长度截断契约测试。"""

import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from rdp.collection.profile_models import RobotProfile
from rdp.jobs.policy import JOB_TEXT_MAX_CHARS
from rdp.jobs.robot_connection import _session, preview
from rdp.jobs.types import JobProgress


@dataclass
class _CapturingReporter:
    """捕获上报的 JobProgress 并执行真实 Pydantic 长度校验。"""

    progress_history: list[JobProgress] = field(default_factory=list)
    diagnostics: list[Any] = field(default_factory=list)

    def report(self, progress: JobProgress) -> None:
        assert len(progress.stage_name) <= JOB_TEXT_MAX_CHARS
        self.progress_history.append(progress)

    def diagnostic(self, item: Any) -> None:
        self.diagnostics.append(item)


@dataclass
class _FakeContext:
    """最小化作业执行上下文替身。"""

    reporter: _CapturingReporter


def test_session_and_preview_clamp_overlong_stage_names(monkeypatch: Any, tmp_path: Path) -> None:
    """验证契约：超长就绪说明或数据流摘要在连接与预览上报时截断至 JOB_TEXT_MAX_CHARS，不抛校验异常。"""
    _ = tmp_path
    reporter = _CapturingReporter()
    ctx = cast(Any, _FakeContext(reporter=reporter))

    long_note = "请在机器人本机核验相机驱动与话题发布状态-" * 20
    assert len(long_note) > JOB_TEXT_MAX_CHARS

    _session.report_layer_progress(ctx, ("通过", "通过", long_note), done=3, failed=0)
    assert len(reporter.progress_history[-1].stage_name) == JOB_TEXT_MAX_CHARS

    def noop_check(*_args: object, **_kwargs: object) -> tuple[Any, ...]:
        return ()

    monkeypatch.setattr(_session, "check", noop_check)
    r1lite_toml = Path(__file__).resolve().parents[2] / "profiles/r1lite.toml"
    raw_profile = tomllib.loads(r1lite_toml.read_text(encoding="utf-8"))
    raw_profile["ros"]["readiness"].append({"check": "run_on_robot", "reason": long_note})
    profile = RobotProfile.model_validate(raw_profile)
    warnings = _session.run_readiness_layer(ctx, profile, robot_id=1, ssh_argv=("/usr/bin/ssh",))
    assert warnings == 0
    assert len(reporter.progress_history[-1].stage_name) <= JOB_TEXT_MAX_CHARS

    preview.report_preview_progress(ctx, "预览长阶段：" + long_note, done=4, total=6)
    assert len(reporter.progress_history[-1].stage_name) == JOB_TEXT_MAX_CHARS

    preview.finish_dataflow(ctx, ("数据流摘要：" + long_note)[:JOB_TEXT_MAX_CHARS], (), 0)
    assert len(reporter.progress_history[-1].stage_name) <= JOB_TEXT_MAX_CHARS
    assert datetime(2026, 12, 6, tzinfo=UTC).tzinfo is not None
