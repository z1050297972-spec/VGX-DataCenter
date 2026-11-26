"""G2 单任务恢复服务，负责从冻结预览重跑或复验已有产物所需的入队和授权。"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from rdp.accounts.service import authorize_job_actor
from rdp.audit.types import OperationEvent, OperationType
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import ConflictError, DefectError, DiagnosticCategory
from rdp.jobs import _audit
from rdp.jobs.agibot_g2 import _execution, _store
from rdp.jobs.agibot_g2._io import diagnostic
from rdp.jobs.agibot_g2.report import TaskJob
from rdp.jobs.conversion.ingest_models import APPLY_TYPE, DELETE_TYPE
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
    return _submit_recovery(service, request, failed_job_id, recheck=True)


def submit_retry(service: JobService, request: JobRequest, previous_job_id: int) -> JobRecord:
    """为未完成的 G2 单任务提交基于同一冻结预览的重新清洗和入库作业。

    Args:
        service: 提供作业类型登记、数据库事务及审计的作业服务。
        request: 当前管理员的会话身份、带时区的请求时刻及审计来源。
        previous_job_id: 当前获授权的 G2 单任务作业号，正整数。允许取消（含从未启动）、
            中断或已完成且结果为失败的作业。

    Returns:
        新排队的单任务记录，resubmitted_from 为原作业号。沿用冻结摘要、任务范围和
        输出位置，参数中移除 reuse_staging_from。worker 从原预览暂存读取输入，
        在新作业的转换槽位清洗、执行四层检查并按检查结果入库。

    Raises:
        AuthenticationError: 会话失效或账号停用。
        PasswordChangeRequiredError: 当前账号仍需修改密码。
        AuthorizationError: 当前账号没有管理员权限。
        DefectError: 请求上下文无效或单任务作业类型未登记。
        JobNotFoundError: 原作业不存在，或执行授权引用的预览或执行作业无效。
        ConflictError: 原作业类型或终态不符、执行授权或摘要失效、任务已入库，
            或原作业已有排队、运行或取消中的入库作业。

    Side Effects:
        在同一事务内入队、仅换发该任务授权并记成功审计。遗留预览首次需要时
        只补种轻量执行态。失败回滚业务写入，已开始提交的失败尝试另记审计。

    Time Semantics:
        以请求时刻的 UTC 值登记作业。在 BEGIN IMMEDIATE 写事务内重验身份和授权，
        同一原作业的并发提交至多成功一次。事务提交即返回，清洗和入库由 worker 执行。
    """
    return _submit_recovery(service, request, previous_job_id, recheck=False)


def _recovery_parameters(
    session: Session, previous: JobRecord, params: TaskJob, *, recheck: bool
) -> dict[str, object]:
    """复验锁定旧产物，重跑使用新槽位；两者都保留原授权选定的位置和范围。"""
    parameters = dict(previous.parameters)
    if recheck:
        owner = params.reuse_staging_from or previous.job_id
        kind = DELETE_TYPE
        reference = JobRow.parameters["conversion_job_id"].as_integer() == owner
        reason = "原暂存正在等待删除或正在删除"
        parameters["reuse_staging_from"] = owner
    else:
        kind = APPLY_TYPE
        reference = JobRow.parameters["preview_job_id"].as_integer() == previous.job_id
        reason = "原任务已有活跃入库作业"
        # 复验可能引用更早作业的 out；重新清洗只能写新作业自己的槽位。
        parameters.pop("reuse_staging_from", None)
    active = session.scalar(
        select(JobRow.job_id)
        .where(
            JobRow.type_name == kind,
            reference,
            JobRow.state.in_(("queued", "running", "cancelling")),
        )
        .limit(1)
    )
    if active is not None:
        raise _conflict(reason)
    return parameters


def _submit_recovery(
    service: JobService, request: JobRequest, previous_job_id: int, *, recheck: bool
) -> JobRecord:
    """两种恢复动作共用写事务，使原作业的授权只能被换发一次。"""
    _audit.validate_request(request)
    definition = service.registry.lookup(_store.TASK)
    if definition is None:
        raise DefectError()
    attempted: OperationEvent | None = None
    try:
        with session_scope(service.engine) as session:
            actor = authorize_job_actor(session, request.identity, now=request.now, admin=True)
            previous = find_job(session, previous_job_id)
            eligible = _store.recheckable if recheck else _store.retryable
            if not eligible(previous):
                problem = _conflict(
                    "仅可复验已开始但失败或中断的 G2 单任务"
                    if recheck
                    else "仅可重跑已取消、中断或失败的 G2 单任务"
                )
                raise problem
            params = TaskJob.model_validate(previous.parameters)
            state = _execution.task_state(session, params, previous_job_id, seed=True)
            if str(previous_job_id) in state.datasets:
                problem = _conflict("任务授权已变更或任务已入库")
                raise problem
            parameters = _recovery_parameters(session, previous, params, recheck=recheck)
            attempted = _audit.event(request, actor, OperationType.SUBMIT_JOB, None)
            new = insert_job(
                session,
                NewJob(
                    definition,
                    parameters,
                    actor,
                    request.now,
                    previous_job_id,
                ),
            )
            # 换发授权和入队同事务，worker 不会领到半完成的恢复。
            children = {**(state.children or {}), params.task_key: new.job_id}
            _execution.save(session, state.model_copy(update={"children": children}))
            _audit.finish(session, attempted, new)
        return new
    except Exception as error:
        _audit.failed(service.engine, attempted, error)
        raise


def _conflict(message: str) -> ConflictError:
    """拒绝未授权恢复，不动已有产物或原作业。"""
    return ConflictError((diagnostic(message, DiagnosticCategory.CONFLICT),))
