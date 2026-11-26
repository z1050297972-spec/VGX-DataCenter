"""恢复失败的 G2 单任务暂存，复用既有作业授权、产物检查和入库流程。"""

from typing import cast

from sqlalchemy import select

from rdp.accounts.service import authorize_job_actor
from rdp.audit.types import OperationEvent, OperationType
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import ConflictError, DefectError, DiagnosticCategory
from rdp.jobs import _audit
from rdp.jobs.agibot_g2 import _store
from rdp.jobs.agibot_g2._io import diagnostic
from rdp.jobs.agibot_g2.report import TaskJob
from rdp.jobs.conversion.ingest_models import DELETE_TYPE
from rdp.jobs.models import JobRow
from rdp.jobs.records import NewJob, find_job, insert_job
from rdp.jobs.service import JobRequest, JobService
from rdp.jobs.types import JobRecord


def submit_recheck(service: JobService, request: JobRequest, failed_job_id: int) -> JobRecord:
    """为仍未入库的 G2 失败任务提交一次仅复验已有产物的作业。

    Args:
        service: 现有作业登记、会话及审计能力，不包含存储读写能力。
        request: 当前管理员的认证身份、UTC 请求时刻和审计来源。
        failed_job_id: 被当前冻结报告授权的失败 G2 单任务作业号，正整数。

    Returns:
        同一任务的新排队记录；来源可追溯至失败作业，其他任务的编号不变。

    Raises:
        AuthorizationError: 当前账号不是管理员。
        DefectError: 未登记 G2 单任务作业类型。
        JobNotFoundError: 原作业或对应冻结报告不存在。
        ConflictError: 不是已授权的失败任务、已经入库或已有另一恢复作业。

    Side Effects:
        同一数据库写事务中登记作业、记录审计并换发该任务授权。保留原失败记录；
        不访问 NAS，不接受存储路径、深度或目标位置覆盖。

    Time Semantics:
        提交时在事务内重验当前授权，双击至多入队一次。不等待 worker 或 NAS。
    """
    _audit.validate_request(request)
    definition = service.registry.lookup(_store.TASK)
    if definition is None:
        raise DefectError()
    attempted: OperationEvent | None = None
    try:
        with session_scope(service.engine) as session:
            actor = authorize_job_actor(session, request.identity, now=request.now, admin=True)
            failed = find_job(session, failed_job_id)
            if not _store.recheckable(failed):
                problem = _conflict("仅可复验已开始但失败或中断的 G2 单任务")
                raise problem
            params = TaskJob.model_validate(failed.parameters)
            item = _store.row(session, params.preview_id)
            children = _store.children(item)
            projection = item.report.get("projection")
            if (
                children.get(params.task_key) != failed_job_id
                or f"dataset-{failed_job_id}" in item.report
                or not isinstance(projection, dict)
                or cast(dict[str, object], projection).get("digest") != params.digest
            ):
                problem = _conflict("任务授权已变更或任务已入库")
                raise problem
            owner = params.reuse_staging_from or failed_job_id
            deleting = session.scalar(
                select(JobRow.job_id)
                .where(
                    JobRow.type_name == DELETE_TYPE,
                    JobRow.parameters["conversion_job_id"].as_integer() == owner,
                    JobRow.state.in_(("queued", "running", "cancelling")),
                )
                .limit(1)
            )
            if deleting is not None:
                problem = _conflict("原暂存正在等待删除或正在删除")
                raise problem
            attempted = _audit.event(request, actor, OperationType.SUBMIT_JOB, None)
            new = insert_job(
                session,
                NewJob(
                    definition,
                    {**failed.parameters, "reuse_staging_from": owner},
                    actor,
                    request.now,
                    failed_job_id,
                ),
            )
            # 换发授权和入队同事务，worker 不会领到半完成的恢复。
            item.report = {**item.report, "children": {**children, params.task_key: new.job_id}}
            _audit.finish(session, attempted, new)
        return new
    except Exception as error:
        _audit.failed(service.engine, attempted, error)
        raise


def _conflict(message: str) -> ConflictError:
    """拒绝未授权恢复，不动已有产物或原作业。"""
    return ConflictError((diagnostic(message, DiagnosticCategory.CONFLICT),))
