"""通过临时 SQLite 和真实 HTTP 路由验证 G2 执行态及遗留授权，不使用实物工具。"""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from rdp.infra.db.connection import session_scope
from rdp.jobs.agibot_g2 import _store
from rdp.jobs.agibot_g2.report import FrozenReport
from rdp.jobs.agibot_g2.workflow import job_definitions
from rdp.jobs.cleaning.records import CleaningPreviewRow, read_preview
from rdp.jobs.conversion.ingest_models import APPLY_TYPE, DELETE_TYPE
from rdp.jobs.errors import JobNotFoundError
from rdp.jobs.models import JobRow
from rdp.jobs.records import StateChange, transition_job
from rdp.jobs.registry import production_registry
from rdp.jobs.types import JobState
from tests.accounts.account_api_support import ApiCase, add_actor
from tests.agibot.g2.agibot_g2_worker_support import seed
from tests.jobs.jobs_api_support import job_api_case
from tests.jobs.jobs_storage_support import NOW, job_row

_BASE = "/api/agibot-workflows"
_DIGEST = "1" * 64
_CHECK: list[list[object]] = [["sub", {"result": "不通过", "warning_count": 0, "layers": []}]]


def _job(session: Session, identifier: int, kind: str, params: dict[str, object]) -> None:
    """构造曾经开始但中断的作业，便于单独检验当前授权。"""
    item = job_row(JobState.INTERRUPTED, job_id=identifier)
    item.type_name, item.parameters = kind, params
    session.add(item)


@pytest.fixture
def legacy(tmp_path: Path) -> Iterator[ApiCase]:
    """制造旧版已确认预览、已入库的同批任务及较新的伪造批次，触发器禁止重写快照。"""
    registry = production_registry()
    for definition in job_definitions(None, None):
        registry.register(definition)
    with job_api_case(tmp_path / "state", registry=registry) as api:
        seed(api, tmp_path / "input")
        with session_scope(api.engine) as session:
            _job(session, 71, _store.PREVIEW, {"dataset_id": "world2026"})
            for identifier, kind in (
                (72, _store.CONFIRM),
                (73, _store.EXECUTE),
                (77, _store.EXECUTE),
            ):
                _job(session, identifier, kind, {"preview_id": 71, "digest": _DIGEST})
            for identifier, key in ((74, "apple"), (75, "pear"), (76, "apple")):
                _job(
                    session,
                    identifier,
                    _store.TASK,
                    {
                        "preview_id": 71,
                        "task_key": key,
                        "digest": _DIGEST,
                        "dataset_id": "world2026",
                    },
                )
            session.flush()
            session.add(
                CleaningPreviewRow(
                    job_id=71,
                    dataset_id="world2026",
                    tool_name="G2",
                    robot_model="g2a",
                    binary_sha256=_DIGEST,
                    config_sha256=_DIGEST,
                    rules_sha256=_DIGEST,
                    created_at=NOW,
                    report={
                        "protocol": "agibot2026.verify/v1",
                        "confirmation": 72,
                        "execution": 73,
                        "children": {"apple": 74, "pear": 75},
                        "74": _CHECK,
                        "dataset-75": "dataset-9",
                        "projection": {
                            "digest": _DIGEST,
                            "tasks": [
                                {
                                    "task_key": k,
                                    "executable": True,
                                    "diagnostics": [],
                                    "subsets": [],
                                }
                                for k in ("pear", "apple")
                            ],
                        },
                        "evidence": "x" * 1_048_576,
                    },
                )
            )
            session.execute(
                text(
                    "CREATE TRIGGER frozen BEFORE UPDATE ON cleaning_previews WHEN old.job_id = 71 "
                    "BEGIN SELECT RAISE(ABORT, '冻结预览被改写'); END"
                )
            )
        assert api.login().status_code == 200
        yield api


def test_legacy_drawer_and_recheck(legacy: ApiCase, monkeypatch: pytest.MonkeyPatch) -> None:
    """旧批次结果保序并保留回执；复验只换发单个授权，后续读取立刻看见其他事务的新行。"""

    def reject_preview(target: CleaningPreviewRow, _context: object) -> None:
        assert target.job_id != 71, "将整个遗留预览载入了 Python"

    def reject_projection(*_args: object) -> None:
        pytest.fail("执行结果重新校验了完整投影")

    monkeypatch.setattr(FrozenReport, "model_validate_json", reject_projection)
    event.listen(CleaningPreviewRow, "load", reject_preview)
    try:
        api = legacy.client
        assert api.get(f"{_BASE}/datasets/world2026/g2-latest").json()["execution_id"] == "73"
        assert api.get(f"{_BASE}/confirmations/72/execution").json() == "73"
        assert api.get(f"{_BASE}/executions/77/tasks").status_code == 404
        url = f"{_BASE}/executions/73/tasks"
        pear, apple = api.get(url).json()
        assert [pear["task_key"], apple["task_key"]] == ["pear", "apple"]
        assert apple["checks"] == _CHECK
        recheck = f"{_BASE}/tasks/74/recheck"
        assert api.post(f"{_BASE}/tasks/76/recheck").status_code == 409
        assert api.post(f"{_BASE}/tasks/75/recheck").status_code == 409
        response = api.post(recheck)
        assert response.status_code == 201, response.text
        assert api.post(recheck).status_code == 409
        assert [t["task_key"] for t in api.get(url).json()] == ["pear"]
        with session_scope(legacy.engine, read_only=True) as session:
            row = session.get(CleaningPreviewRow, 73)
            assert row is not None
            assert row.report["checks"] == {"74": _CHECK}
            assert row.report["datasets"] == {"75": "dataset-9"}
            assert row.report["children"] == {"pear": 75, "apple": int(response.json()["job_id"])}
            with pytest.raises(JobNotFoundError):
                read_preview(session, 73)
    finally:
        event.remove(CleaningPreviewRow, "load", reject_preview)


def test_recheck_during_deletion(legacy: ApiCase) -> None:
    """已排队删除实际暂存所有者时拒绝复验，失败事务亦不得补种执行态。"""
    with session_scope(legacy.engine) as session:
        pending = job_row(JobState.QUEUED, job_id=78)
        pending.type_name = DELETE_TYPE
        pending.parameters = {"conversion_job_id": 74}
        session.add(pending)
    assert legacy.client.post(f"{_BASE}/tasks/74/recheck").status_code == 409
    with session_scope(legacy.engine, read_only=True) as session:
        assert session.get(CleaningPreviewRow, 73) is None


@pytest.mark.parametrize(
    ("state", "started"),
    [
        (JobState.CANCELLED, False),
        (JobState.CANCELLED, True),
        (JobState.INTERRUPTED, True),
        (JobState.COMPLETED, True),
    ],
)
def test_retry_unfinished_task(legacy: ApiCase, state: JobState, started: bool) -> None:
    """当前授权的未完成任务可重跑一次；从复验作业重跑也必须重新清洗。"""
    with session_scope(legacy.engine) as session:
        old = session.get(JobRow, 74)
        assert old is not None
        # 从空队列走真实状态转换，使启动前取消保留空开始时刻，失败有真实终态摘要。
        queued = job_row(JobState.QUEUED, job_id=74)
        queued.type_name = old.type_name
        queued.parameters = {**old.parameters, "reuse_staging_from": 70}
        session.merge(queued)
        current = JobState.QUEUED
        if started:
            transition_job(
                session, 74, StateChange(current, JobState.RUNNING, NOW, log_path="logs/G2/74.log")
            )
            current = JobState.RUNNING
            if state is JobState.CANCELLED:
                transition_job(session, 74, StateChange(current, JobState.CANCELLING, NOW))
                current = JobState.CANCELLING
        transition_job(
            session, 74, StateChange(current, state, NOW, aborted=state is JobState.COMPLETED)
        )
    api = legacy.client
    _, apple = api.get(f"{_BASE}/executions/73/tasks").json()
    assert apple["retry_job_id"] == "74"
    assert apple["recheck_job_id"] == (None if state is JobState.CANCELLED else "74")
    retry = f"{_BASE}/tasks/74/retry"
    response = api.post(retry)
    assert response.status_code == 201, response.text
    job = response.json()
    assert job["resubmitted_from"] == "74" and job["state"] == "queued"
    assert job["parameters"] == {
        "preview_id": 71,
        "task_key": "apple",
        "digest": _DIGEST,
        "dataset_id": "world2026",
    }
    assert api.post(retry).status_code == 409
    assert api.post(f"{_BASE}/tasks/{job['job_id']}/retry").status_code == 409
    assert [t["task_key"] for t in api.get(f"{_BASE}/executions/73/tasks").json()] == ["pear"]


@pytest.mark.parametrize("state", [JobState.QUEUED, JobState.RUNNING, JobState.CANCELLING])
def test_retry_during_ingest(legacy: ApiCase, state: JobState) -> None:
    """三种活跃入库状态均占用原任务，冲突回滚遗留执行态的首次补种。"""
    with session_scope(legacy.engine) as session:
        apply = job_row(state, job_id=78)
        apply.type_name = APPLY_TYPE
        apply.parameters = {"preview_job_id": 74}
        session.add(apply)
    assert legacy.client.post(f"{_BASE}/tasks/74/retry").status_code == 409
    with session_scope(legacy.engine, read_only=True) as session:
        assert session.get(CleaningPreviewRow, 73) is None


def test_retry_requires_admin_and_current_uningested_task(legacy: ApiCase) -> None:
    """即使参数相同也不能借用授权；入库回执、额外查询字段和成员身份分别拒绝。"""
    api = legacy.client
    for identifier in (75, 76, 77):
        assert api.post(f"{_BASE}/tasks/{identifier}/retry").status_code == 409
    retry = f"{_BASE}/tasks/74/retry"
    assert api.post(retry, params={"target_dir": "other"}).status_code == 422
    add_actor(legacy)
    assert legacy.login("member", SecretStr("member-updated-value")).status_code == 200
    assert api.post(retry).status_code == 403


def test_latest_without_execution_skips_reports(legacy: ApiCase) -> None:
    """新预览尚无候选执行作业时，恢复抽屉只访问作业与数据集索引。"""
    with session_scope(legacy.engine) as session:
        _job(session, 80, _store.PREVIEW, {"dataset_id": "world2026"})

    def forbid_report_sql(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
        assert "cleaning_previews" not in sql.lower()

    event.listen(legacy.engine, "before_cursor_execute", forbid_report_sql)
    try:
        latest = legacy.client.get(f"{_BASE}/datasets/world2026/g2-latest")
        assert latest.status_code == 200
        assert latest.json() == {
            "preview_id": "80",
            "edit_id": None,
            "confirmation_id": None,
            "execution_id": None,
        }
    finally:
        event.remove(legacy.engine, "before_cursor_execute", forbid_report_sql)


def test_latest_skips_empty_cancelled_previews(legacy: ApiCase) -> None:
    """连续空取消回到同数据集最近的非取消批次；全部取消才返回最新的取消作业。"""
    with session_scope(legacy.engine) as session:
        for identifier, dataset in ((78, "world2026"), (79, "world2026"), (80, "other")):
            row = job_row(
                JobState.CANCELLED if identifier < 80 else JobState.RUNNING, job_id=identifier
            )
            row.type_name, row.parameters = _store.PREVIEW, {"dataset_id": dataset}
            session.add(row)
    url = f"{_BASE}/datasets/world2026/g2-latest"
    assert legacy.client.get(url).json() == {
        "preview_id": "71",
        "edit_id": None,
        "confirmation_id": "72",
        "execution_id": "73",
    }
    with session_scope(legacy.engine) as session:
        original = session.get(JobRow, 71)
        assert original
        original.state = JobState.CANCELLED.value
    assert legacy.client.get(url).json()["preview_id"] == "79"


def test_latest_keeps_cancelled_frozen_preview(legacy: ApiCase) -> None:
    """已冻结的最新预览即使取消也应保留，即便还没有执行作业。"""
    with session_scope(legacy.engine) as session:
        old = session.get(CleaningPreviewRow, 71)
        assert old
        row = job_row(JobState.CANCELLED, job_id=78)
        row.type_name, row.parameters = _store.PREVIEW, {"dataset_id": "world2026"}
        session.add(row)
        session.flush()
        session.add(
            CleaningPreviewRow(
                job_id=78,
                dataset_id="world2026",
                tool_name="G2",
                robot_model="g2a",
                binary_sha256=_DIGEST,
                config_sha256=_DIGEST,
                rules_sha256=_DIGEST,
                created_at=NOW,
                report={"protocol": _store.PROTOCOL, "projection": old.report["projection"]},
            )
        )

    def forbid_report_payload(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
        assert "cleaning_previews.report" not in sql.lower()

    event.listen(legacy.engine, "before_cursor_execute", forbid_report_payload)
    try:
        assert (
            legacy.client.get(f"{_BASE}/datasets/world2026/g2-latest").json()["preview_id"] == "78"
        )
    finally:
        event.remove(legacy.engine, "before_cursor_execute", forbid_report_payload)


@pytest.mark.parametrize(
    ("outcome", "failed", "warnings"),
    [("succeeded", 0, 0), ("succeeded_with_warnings", 0, 1), ("partially_succeeded", 1, 0)],
)
def test_retry_rejects_running_and_nonfailed_outcomes(
    legacy: ApiCase, outcome: str, failed: int, warnings: int
) -> None:
    """运行中或完成但未归类为失败的任务均不允许重跑，包含带警告的成功。"""
    url = f"{_BASE}/tasks/74/retry"
    with session_scope(legacy.engine) as session:
        old = session.get(JobRow, 74)
        assert old
        running = job_row(JobState.RUNNING, job_id=74)
        running.type_name, running.parameters = old.type_name, old.parameters
        assert running.progress
        running.failed_items, running.warning_count = failed, warnings
        running.progress = {**running.progress, "failed_items": failed, "warning_count": warnings}
        session.merge(running)
    assert legacy.client.post(url).status_code == 409
    with session_scope(legacy.engine) as session:
        done = transition_job(session, 74, StateChange(JobState.RUNNING, JobState.COMPLETED, NOW))
        assert done.summary and done.summary.outcome == outcome
    assert legacy.client.post(url).status_code == 409
    _, apple = legacy.client.get(f"{_BASE}/executions/73/tasks").json()
    assert apple["retry_job_id"] is None


def test_concurrent_retries_issue_one_grant(legacy: ApiCase) -> None:
    """同一遗留授权同时收到两份重跑请求时，一份入队、一份冲突。"""
    url = f"{_BASE}/tasks/74/retry"
    with ThreadPoolExecutor(max_workers=2) as pool:
        submissions = [pool.submit(legacy.client.post, url) for _ in range(2)]
        assert sorted(f.result().status_code for f in submissions) == [201, 409]
