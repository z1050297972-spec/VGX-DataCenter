"""已清洗的 G2 产物经真实作业复验后只入库一次。"""

import json
import shutil
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest

from rdp.infra.diagnostics import DiagnosticCategory, DiagnosticObject, ExternalError
from rdp.jobs.agibot_g2 import _stage, _task
from rdp.jobs.agibot_g2._io import diagnostic
from rdp.jobs.logs import JobLog
from rdp.jobs.processes import ToolCommand
from rdp.jobs.progress import ProgressReporter
from rdp.jobs.types import JobClock
from tests.agibot.g2.agibot_g2_support import clean_fixture, info
from tests.agibot.g2.agibot_g2_worker_support import Case, g2_case


@pytest.fixture(scope="module")
def source(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """用真实工具夹具生成微型 v2.1 源，而非伪造清洗结果。"""
    return clean_fixture(tmp_path_factory.mktemp("g2-recheck-fixture")).source.root


@contextmanager
def _failed_after_clean(
    tmp_path: Path, source: Path, monkeypatch: pytest.MonkeyPatch, *, warning: bool = False
) -> Generator[tuple[Case, str, str, Path]]:
    """只在首次校验入口注入故障，实际清洗与恢复仍跑真实代码。"""
    with g2_case(tmp_path, source) as case:
        if warning:
            meta_path = tmp_path / "input/agibot_world_2026/category/task_1/sub/data"
            data = info(meta_path)
            data["vendor_extension"] = "未知字段"
            (meta_path / "meta/info.json").write_text(json.dumps(data))
        execution = case.authorize(case.preview())
        case.run(execution)
        (failed,) = case.pending("agibot_g2_task")

        old = tmp_path / "writable/暂存/转换" / failed / "out"
        path = old / "sub/meta/cleaning_provenance.json"
        real_run = _stage.run_external_process

        def cannot_read(
            command: ToolCommand,
            reporter: ProgressReporter,
            log: JobLog,
            clock: JobClock,
        ) -> int:
            if "compare" in command.argv:
                detail = diagnostic("工具退出码 1", DiagnosticCategory.EXTERNAL)
                stderr = DiagnosticObject(key="stderr_tail", value=f"G2_STORAGE_READ: {path}")
                raise ExternalError((detail.model_copy(update={"objects": (stderr,)}),))
            return real_run(command, reporter, log, clock)

        with monkeypatch.context() as first:
            first.setattr(_stage, "run_external_process", cannot_read)
            result = case.run(failed)
        assert result.summary and result.summary.aborted and not result.artifacts
        assert path.is_file()
        problems = [d for g in result.diagnostics for d in g.samples]
        assert any(d.rule == "g2.storage_read" and str(path) in d.actual for d in problems)

        def cannot_clean(*_args: object) -> None:
            pytest.fail("已有清洗产物时不得重新清洗")

        monkeypatch.setattr(_task, "_clean", cannot_clean)
        yield case, execution, failed, old


def _submit(case: Case, failed: str) -> str:
    response = case.api.client.post(f"/api/agibot-workflows/tasks/{failed}/recheck")
    assert response.status_code == 201, response.text
    assert response.json()["resubmitted_from"] == failed
    return response.json()["job_id"]


def test_recheck_staged_publishes_without_cleaning_again(
    tmp_path: Path, source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实清洗后注入检查故障；复验同一个媒体 inode 并且只入库一次。"""
    with _failed_after_clean(tmp_path, source, monkeypatch) as (case, execution, failed, old):
        video = next(old.rglob("*.mp4"))
        inode = video.stat().st_ino
        relative = video.relative_to(old)
        initial = f"/api/agibot-workflows/tasks/{failed}/recheck"
        results = f"/api/agibot-workflows/executions/{execution}/tasks"
        (task,) = case.api.client.get(results).json()
        assert task["recheck_job_id"] == failed
        recovery = _submit(case, failed)
        assert case.api.client.post(initial).status_code == 409
        deletion = case.api.client.post(f"/api/conversions/{failed}/delete")
        assert deletion.status_code == 201, deletion.text
        skipped = case.run(deletion.json()["job_id"])
        assert skipped.summary and skipped.summary.aborted and video.exists()
        result = case.run(recovery)
        assert result.summary and not result.summary.aborted, result.diagnostics
        (ingest,) = case.pending("conversion_ingest_apply")
        result = case.run(ingest)
        assert result.summary and not result.summary.aborted, result.diagnostics
        (task,) = case.api.client.get(f"/api/agibot-workflows/executions/{execution}/tasks").json()
        assert task["status"] == "ingested"
        assert task["recheck_job_id"] is None
        (dest,) = (tmp_path / "writable/转换").iterdir()
        assert (dest / relative).stat().st_ino == inode
        assert not old.exists()
        assert case.api.client.post(initial).status_code == 409


def test_recheck_incomplete_output_is_not_published(
    tmp_path: Path, source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已有输出不完整时不给入库授权，连续复验仍使用同一原暂存。"""
    with _failed_after_clean(tmp_path, source, monkeypatch) as (case, _, failed, old):
        shutil.rmtree(old / "sub/meta")
        recovery = _submit(case, failed)
        for attempt in range(2):
            result = case.run(recovery)
            assert result.summary and result.summary.aborted
            assert not case.pending("conversion_ingest_apply")
            assert old.is_dir()
            if attempt == 0:
                recovery = _submit(case, recovery)


def test_recheck_keeps_the_existing_warning_gate(
    tmp_path: Path, source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """复验的四层检查有警告时不自动入库，仍由普通入库确认入口放行。"""
    with _failed_after_clean(tmp_path, source, monkeypatch, warning=True) as (
        case,
        execution,
        failed,
        old,
    ):
        recovery = _submit(case, failed)
        case.run(recovery)
        (task,) = case.api.client.get(f"/api/agibot-workflows/executions/{execution}/tasks").json()
        assert task["status"] == "awaiting_warning"
        assert old.is_dir() and not case.pending("conversion_ingest_apply")
        applied = case.api.client.post(
            "/api/jobs/conversion-ingest", json={"preview_job_id": recovery}
        )
        assert applied.status_code == 201, applied.text
        result = case.run(applied.json()["job_id"])
        assert result.summary and not result.summary.aborted, result.diagnostics
        assert not old.exists()
