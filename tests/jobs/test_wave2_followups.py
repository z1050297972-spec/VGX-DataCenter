"""Wave 2 自动后继流水线契约测试：导航写自动生效、下载自动入库、清洗自动转换与 Alpha 自动确认。"""

from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from rdp.accounts.types import Role
from rdp.infra.actors import ActorRef
from rdp.infra.db.connection import session_scope
from rdp.jobs._followups import submit_followup
from rdp.jobs.cleaning.models import CleaningReport, CleaningSummary, EpisodeReport, FileReport
from rdp.jobs.cleaning.records import CleaningPreviewRow
from rdp.jobs.conversion.parameters import ConversionParameters
from rdp.jobs.downloads.ingest_models import (
    INGEST_APPLY_TYPE,
    INGEST_PREVIEW_TYPE,
    IngestParameters,
)
from rdp.jobs.models import JobRow
from rdp.jobs.navwrite.jobs import NAV_APPLY_TYPE, NavApplyParameters
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.registry import JobDefinition, JobRegistry
from rdp.jobs.types import JobRecord, JobState, JobSummary, RecoveryMode
from tests.jobs.jobs_api_support import job_api_case

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
ADMIN = ActorRef(1, "管理员")


class _AlphaConfirmStub(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    preview_job_id: int
    report_sha256: str
    output_root: str | None = None
    target_dir: str | None = None


def _registry() -> JobRegistry:
    registry = JobRegistry()
    for kind, model in (
        (NAV_APPLY_TYPE, NavApplyParameters),
        (INGEST_PREVIEW_TYPE, IngestParameters),
        (INGEST_APPLY_TYPE, NavApplyParameters),
        ("convert_mcap2lerobot", ConversionParameters),
        ("agibot_workflow_confirm", _AlphaConfirmStub),
    ):
        registry.register(
            JobDefinition(
                kind,
                kind,
                model,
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


def test_download_auto_ingest_chains_preview_and_apply(tmp_path: Path) -> None:
    """验证契约：数据集下载 auto_ingest=True 串联 download_ingest_preview(auto_apply=True) -> apply；模型下载不触发。"""
    registry = _registry()
    with job_api_case(tmp_path) as case:
        with session_scope(case.engine) as session:
            submit_followup(
                session,
                registry,
                _completed(20, "download", {"repo_type": "dataset", "auto_ingest": True}),
                NOW,
            )
            submit_followup(
                session,
                registry,
                _completed(21, "download", {"repo_type": "model", "auto_ingest": True}),
                NOW,
            )
            submit_followup(
                session,
                registry,
                _completed(22, INGEST_PREVIEW_TYPE, {"download_job_id": 20, "auto_apply": True}),
                NOW,
            )
        with session_scope(case.engine, read_only=True) as session:
            rows = session.scalars(select(JobRow).order_by(JobRow.job_id)).all()
            assert [(r.type_name, r.parameters) for r in rows] == [
                (
                    INGEST_PREVIEW_TYPE,
                    {
                        "download_job_id": 20,
                        "dataset_name": None,
                        "target_subdir": None,
                        "format_entries": None,
                        "auto_apply": True,
                    },
                ),
                (INGEST_APPLY_TYPE, {"preview_job_id": 22}),
            ]


def test_cleaning_auto_convert_and_alpha_auto_confirm(tmp_path: Path) -> None:
    """验证契约：清洗预览 auto_convert 按默认保留集入队转换；Alpha auto_confirm 入队整份确认。"""
    registry = _registry()
    report = CleaningReport(
        source_format="pika_native",
        tool_config_sha256="a" * 64,
        rules_sha256="b" * 64,
        fps=30,
        reference_topic=None,
        rules=None,
        pika_tool_sha256="e" * 64,
        files=(
            FileReport(
                file_index=0,
                source_id="src-1",
                path=str(tmp_path / "a.mcap"),
                size_bytes=10,
                mtime_ns=1,
                fatal_issues=(),
                warnings=(),
                reference_frames=30,
                kept_frames=30,
                bad_frames=0,
                gaps=0,
                short_segments=0,
                short_frames=0,
                topics=(),
                default_excluded=False,
                episode_id="episode0",
                pika_hdf5_sha256="f" * 64,
                pika_snapshot_sha256="f" * 64,
            ),
        ),
        episodes=(
            EpisodeReport(
                file_index=0,
                segment_index=0,
                start_frame=0,
                end_frame=30,
                frame_count=30,
                duration_s=1.0,
                stamp_span_s=1.0,
                start_time_s=0.0,
                issues=(),
                default_action="keep",
            ),
            EpisodeReport(
                file_index=0,
                segment_index=1,
                start_frame=30,
                end_frame=35,
                frame_count=5,
                duration_s=0.16,
                stamp_span_s=0.16,
                start_time_s=1.0,
                issues=(),
                default_action="exclude",
            ),
        ),
        summary=CleaningSummary(
            files=1,
            excluded_files=0,
            episodes=2,
            excluded_episodes=1,
            reference_frames=35,
            kept_frames=30,
        ),
    )
    with job_api_case(tmp_path) as case:
        with session_scope(case.engine) as session:
            for jid, kind in (
                (30, "cleaning_preview_mcap2lerobot"),
                (40, "agibot_workflow_preview"),
            ):
                session.add(
                    JobRow(
                        job_id=jid,
                        type_name=kind,
                        display_name=kind,
                        parameters={},
                        submitter_id=ADMIN.account_id,
                        submitter_name=ADMIN.name,
                        submitted_at=NOW,
                        state="queued",
                        recovery_mode="interrupt",
                        recovery_count=0,
                        total_items=0,
                        failed_items=0,
                        warning_count=0,
                        aborted=False,
                        elapsed_s=0.0,
                        artifacts=[],
                        diagnostics=[],
                    )
                )
            session.flush()
            session.add(
                CleaningPreviewRow(
                    job_id=30,
                    dataset_id="dataset-1",
                    tool_name="mcap2lerobot",
                    robot_model="Galaxea R1 Lite",
                    binary_sha256="c" * 64,
                    config_sha256="a" * 64,
                    rules_sha256="b" * 64,
                    report=report.model_dump(mode="json"),
                    created_at=NOW,
                )
            )
            session.add(
                CleaningPreviewRow(
                    job_id=40,
                    dataset_id="dataset-2",
                    tool_name="agibot2lerobot",
                    robot_model="逐任务自动匹配",
                    binary_sha256="c" * 64,
                    config_sha256="a" * 64,
                    rules_sha256="b" * 64,
                    report={
                        "kind": "agibot_workflow_preview",
                        "sha256": "d" * 64,
                        "value": {"executable_ids": ["327"]},
                    },
                    created_at=NOW,
                )
            )
            session.flush()
            submit_followup(
                session,
                registry,
                _completed(
                    30,
                    "cleaning_preview_mcap2lerobot",
                    {"source_ids": ["src-1"], "auto_convert": True},
                ),
                NOW,
            )
            submit_followup(
                session,
                registry,
                _completed(
                    40,
                    "agibot_workflow_preview",
                    {
                        "dataset_id": "dataset-2",
                        "depth": "remove",
                        "auto_confirm": True,
                        "target_dir": "agibot_world_alpha",
                    },
                ),
                NOW,
            )
        with session_scope(case.engine, read_only=True) as session:
            rows = session.scalars(
                select(JobRow).where(JobRow.job_id > 40).order_by(JobRow.job_id)
            ).all()
            assert [r.type_name for r in rows] == [
                "convert_mcap2lerobot",
                "agibot_workflow_confirm",
            ]
            assert rows[0].parameters["cleaning_preview_job_id"] == 30
            assert rows[0].parameters["excluded_episodes"] == [
                {"file_index": 0, "segment_index": 1}
            ]
            assert rows[1].parameters == {
                "preview_job_id": 40,
                "report_sha256": "d" * 64,
                "output_root": None,
                "target_dir": "agibot_world_alpha",
            }
