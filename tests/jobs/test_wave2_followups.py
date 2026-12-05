"""Wave 2 自动后继流水线契约测试：导航写自动生效。"""

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from rdp.accounts.types import Role
from rdp.infra.actors import ActorRef
from rdp.infra.db.connection import session_scope
from rdp.jobs._followups import submit_followup
from rdp.jobs.models import JobRow
from rdp.jobs.navwrite.jobs import NAV_APPLY_TYPE, NavApplyParameters
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.registry import JobDefinition, JobRegistry
from rdp.jobs.types import JobRecord, JobState, JobSummary, RecoveryMode
from tests.jobs.jobs_api_support import job_api_case

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
ADMIN = ActorRef(1, "管理员")


def _registry() -> JobRegistry:
    registry = JobRegistry()
    registry.register(
        JobDefinition(
            NAV_APPLY_TYPE,
            NAV_APPLY_TYPE,
            NavApplyParameters,
            RecoveryMode.INTERRUPT,
            lambda _: None,
            submission_role=Role.ADMINISTRATOR,
        )
    )
    return registry


def _completed(
    job_id: int, type_name: str, parameters: dict[str, object], *, failed: bool = False
) -> JobRecord:
    return JobRecord(
        job_id=job_id,
        type_name=type_name,
        display_name=type_name,
        parameters=parameters,
        submitted_by=ADMIN,
        submitter_deleted=False,
        submitted_at=NOW,
        resubmitted_from=None,
        state=JobState.COMPLETED,
        started_at=NOW,
        ended_at=NOW,
        progress=None,
        progress_at=None,
        elapsed_s=0.1,
        artifacts=(),
        tool_exit_code=None,
        log_path=f"logs/{type_name}/{job_id}.log",
        summary=JobSummary(
            state=JobState.COMPLETED,
            outcome=JobOutcome.FAILED if failed else JobOutcome.SUCCEEDED,
            progress=None,
            total_items=1,
            failed_items=int(failed),
            warning_count=0,
            aborted=failed,
            elapsed_s=0.1,
            artifacts=(),
            tool_exit_code=None,
        ),
        diagnostics=(),
        recovery_mode=RecoveryMode.INTERRUPT,
        recovery_count=0,
    )


def test_nav_preview_auto_apply_enqueues_nav_write_apply(tmp_path: Path) -> None:
    """验证契约：导航预览开启 auto_apply 且成功时自动入队 nav_write_apply 并保留原提交人。"""
    registry = _registry()
    with job_api_case(tmp_path) as case:
        with session_scope(case.engine) as session:
            submit_followup(
                session,
                registry,
                _completed(
                    10, "nav_fields_preview", {"dataset_id": "dataset-1", "auto_apply": True}
                ),
                NOW,
            )
            submit_followup(
                session,
                registry,
                _completed(11, "nav_fields_preview", {"dataset_id": "dataset-1"}),
                NOW,
            )
            submit_followup(
                session,
                registry,
                _completed(
                    12,
                    "nav_create_dataset_preview",
                    {"dataset_name": "dup", "auto_apply": True},
                    failed=True,
                ),
                NOW,
            )
        with session_scope(case.engine, read_only=True) as session:
            rows = session.scalars(select(JobRow).order_by(JobRow.job_id)).all()
            assert len(rows) == 1
            assert rows[0].type_name == NAV_APPLY_TYPE
            assert rows[0].parameters == {"preview_job_id": 10}
            assert rows[0].submitter_id == ADMIN.account_id
