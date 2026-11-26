"""G2 执行态持久化（领域层）。任务授权与入库回执随执行作业保存，冻结证据由 worker 独立重验。"""

import json
import sqlite3
from collections import OrderedDict
from threading import Lock
from typing import Annotated, Literal
from weakref import WeakKeyDictionary

from pydantic import Field, TypeAdapter, ValidationError
from sqlalchemy import Engine, Select, func, select, text
from sqlalchemy.orm import Session

from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import ConflictError, Diagnostic, DiagnosticCategory
from rdp.jobs.agibot_g2._io import diagnostic
from rdp.jobs.agibot_g2.report import Digest, FrozenReport, TaskJob, Value
from rdp.jobs.cleaning.records import CleaningPreviewRow
from rdp.jobs.conversion.check_models import CheckReport
from rdp.jobs.errors import JobNotFoundError
from rdp.jobs.models import JobRow

PREVIEW = "agibot_g2_preview"
EXECUTE = "agibot_g2_execute"
PROTOCOL = "agibot2026.verify/v1"
type JobId = Annotated[int, Field(strict=True, gt=0)]


class TaskSummary(Value):
    """由冻结任务投影得到的摘要，不随子集或原集数量增长。

    Attributes:
        task_key: 冻结报告中的登记任务键。
        executable: 该任务能否派发子作业。
        diagnostics: 按冻结顺序保留的任务级诊断。
    """

    task_key: str
    executable: bool
    diagnostics: tuple[Diagnostic, ...]


class ExecutionState(Value):
    """与执行作业同主键的私有数据库信封。

    Attributes:
        protocol: 执行态协议，与清洗预览协议分离。
        preview_id: 已冻结报告的真实作业号。
        confirmation: 授权此次执行的确认作业号。
        execution: 真实批次执行作业号，必须等于行主键。
        digest: 授权时核验的冻结摘要，64 位小写十六进制。
        tasks: 按报告原顺序排列的任务级摘要。
        children: 未派发为 None，派发后记录每个可执行任务的当前子作业号。
        checks: 按十进制子作业号索引的子集检查结论。
        datasets: 按十进制子作业号索引的成功入库数据集身份。
    """

    protocol: Literal["agibot2026.execution/v1"]
    preview_id: JobId
    confirmation: JobId
    execution: JobId
    digest: Digest
    tasks: tuple[TaskSummary, ...]
    children: dict[str, JobId] | None
    checks: dict[str, tuple[tuple[str, CheckReport], ...]]
    datasets: dict[str, str]


# 超过 1 MiB 的旧预览才值得缓存；每个引擎最多八份任务摘要，库关闭后自动释放。
_CACHE_THRESHOLD_BYTES = 1_048_576
_CACHE_ENTRIES = 8
type SnapshotKey = tuple[int, int, int]
_CACHE: WeakKeyDictionary[Engine, OrderedDict[SnapshotKey, ExecutionState]] = WeakKeyDictionary()
_CACHE_LOCK = Lock()
_JOB_ID = TypeAdapter(JobId)


def missing() -> JobNotFoundError:
    """统一隐藏未发布和跨报告的授权信息。"""
    return JobNotFoundError(invalid_field("preview_id", "当前协议已冻结的报告成员").diagnostics)


def _invalid() -> ConflictError:
    """执行态损坏时拒绝使用该授权。"""
    return ConflictError(
        (diagnostic("执行态与冻结报告不符，请核查授权", DiagnosticCategory.CONFLICT),)
    )


def _decode(row: CleaningPreviewRow) -> ExecutionState:
    """数据库 JSON 中的数组按 JSON 语义严格校验，同时绑定行主键。"""
    try:
        state = ExecutionState.model_validate_json(json.dumps(row.report), strict=True)
    except ValidationError as error:
        raise _invalid() from error
    if state.execution != row.job_id:
        raise _invalid()
    return state


def _insert(session: Session, state: ExecutionState) -> None:
    """按列复制预览身份，避免补种时由 ORM 隐式读取 report。"""
    metadata = (
        session.execute(
            select(
                CleaningPreviewRow.dataset_id,
                CleaningPreviewRow.tool_name,
                CleaningPreviewRow.robot_model,
                CleaningPreviewRow.binary_sha256,
                CleaningPreviewRow.config_sha256,
                CleaningPreviewRow.rules_sha256,
                CleaningPreviewRow.created_at,
            ).where(CleaningPreviewRow.job_id == state.preview_id)
        )
        .mappings()
        .one_or_none()
    )
    if metadata is None:
        raise missing()
    session.add(
        CleaningPreviewRow(**metadata, job_id=state.execution, report=state.model_dump(mode="json"))
    )
    session.flush()


def _candidates(preview_id: int) -> Select[int]:
    """只按真实作业类型与数据库登记的预览号查找候选批次。"""
    return select(JobRow.job_id).where(
        JobRow.type_name == EXECUTE, JobRow.parameters["preview_id"].as_integer() == preview_id
    )


def authorized(session: Session, preview_id: int, confirmation_id: int | None = None) -> int | None:
    """查询指定预览的执行授权。

    Args:
        session: 调用方的数据库事务。
        preview_id: 真实 G2 预览作业正整数编号。
        confirmation_id: 限定授权来源的确认作业正整数编号，None 表示任意来源。

    Returns:
        已核验的执行编号，无匹配授权时返回 None。

    Raises:
        ConflictError: 执行态信封损坏，无法安全判定授权。

    Side Effects:
        无（只读作业和执行态；遗留授权仅在 SQLite 内投影身份字段）。

    Time Semantics:
        以本事务所见状态为准；没有候选执行作业时直接返回。
    """
    candidates = _candidates(preview_id)
    # 通用作业入口允许提交相同参数；后来的未授权作业不能遮住此前确认的批次。
    has_candidate = damaged = False
    for identifier in session.scalars(candidates.order_by(JobRow.job_id.desc())):
        has_candidate = True
        row = session.get(CleaningPreviewRow, identifier)
        if row is None:
            continue
        try:
            state = _decode(row)
        except ConflictError:
            damaged = True
            continue
        if state.preview_id == preview_id:
            return identifier if confirmation_id in (None, state.confirmation) else None
        damaged = True
    if not has_candidate:
        return None
    legacy = _legacy_authorization(session, preview_id, confirmation_id)
    if legacy is None and damaged:
        # 无其他有效授权时，损坏的伴生行不能使已确认的预览重新变为可编辑。
        problem = _invalid()
        raise problem
    return legacy


def _legacy_authorization(
    session: Session, preview_id: int, confirmation_id: int | None
) -> int | None:
    """查询旧协议的三个身份字段，忽略无关确认意向和伪造批次。"""
    header = session.scalar(
        select(
            func.json_extract(
                CleaningPreviewRow.report, "$.protocol", "$.execution", "$.confirmation"
            )
        ).where(CleaningPreviewRow.job_id == preview_id)
    )
    if header is None:
        return None
    protocol, execution, confirmation = json.loads(header)
    if protocol != PROTOCOL or execution is None or confirmation is None:
        return None
    try:
        identifier = _JOB_ID.validate_python(execution)
        issuer = _JOB_ID.validate_python(confirmation)
    except ValidationError as error:
        problem = _invalid()
        raise problem from error
    if confirmation_id not in (None, issuer):
        return None
    return session.scalar(_candidates(preview_id).where(JobRow.job_id == identifier))


def create(session: Session, report: FrozenReport, confirmation: int, execution: int) -> None:
    """把整份确认绑定到新建的批次作业。

    Args:
        session: 已获写锁且复核了原报告摘要与未确认状态的终态事务。
        report: worker 已核验冻结证据与实物的一致报告。
        confirmation: 当前确认作业的正整数编号。
        execution: 同一事务中新建的批次执行作业正整数编号。

    Returns:
        无。

    Raises:
        ConflictError: 已存在执行态或关联作业违反外键约束。

    Side Effects:
        新增一行执行态，仅复制预览的身份列和任务级摘要，失败随确认事务回滚。

    Time Semantics:
        同一 BEGIN IMMEDIATE 内先入队批次再建立授权，提交后同时可见。
    """
    state = ExecutionState(
        protocol="agibot2026.execution/v1",
        preview_id=int(report.preview_id),
        confirmation=confirmation,
        execution=execution,
        digest=report.digest,
        tasks=tuple(
            TaskSummary(task_key=t.task_key, executable=t.executable, diagnostics=t.diagnostics)
            for t in report.tasks
        ),
        children=None,
        checks={},
        datasets={},
    )
    _insert(session, state)


def read(
    session: Session, preview_id: int, execution: int, *, seed: bool = False
) -> ExecutionState:
    """核验预览与执行作业身份，并读取当前任务摘要与授权。

    Args:
        session: 调用方事务；seed 为真时须持有数据库写锁。
        preview_id: 冻结预览作业的正整数编号。
        execution: 候选批次执行作业的正整数编号。
        seed: 首次写遗留状态时为真，允许在本事务补种执行态行。

    Returns:
        与两项作业身份匹配的严格类型执行态，任务维持冻结顺序。

    Raises:
        JobNotFoundError: 指定的作业、报告、协议或执行授权不匹配。
        ConflictError: 执行态或遗留任务摘要损坏。

    Side Effects:
        只读路径优先按执行主键读伴生行；旧预览仅在 SQLite 内提取所需字段。
        seed 为真时可新增一条伴生行，失败随调用事务回滚。

    Time Semantics:
        每次先查数据库再考虑遗留只读快照；写事务在更新任务前取得最新授权。
    """
    if (
        session.scalar(_candidates(preview_id).where(JobRow.job_id == execution)) is None
        or session.scalar(select(JobRow.type_name).where(JobRow.job_id == preview_id)) != PREVIEW
    ):
        problem = missing()
        raise problem
    row = session.get(CleaningPreviewRow, execution)
    if row is not None:
        state = _decode(row)
        if state.preview_id != preview_id:
            problem = missing()
            raise problem
        return state
    if seed:
        state = _legacy(session, preview_id, execution)
        _insert(session, state)
        return state
    size = session.scalar(
        select(func.octet_length(CleaningPreviewRow.report)).where(
            CleaningPreviewRow.job_id == preview_id
        )
    )
    if size is None:
        problem = missing()
        raise problem
    if size <= _CACHE_THRESHOLD_BYTES:
        return _legacy(session, preview_id, execution)
    engine = session.get_bind().engine
    key = (preview_id, execution, size)
    # 仅缓存已冻结的旧行；每次查询先检查伴生行，因此其他进程换发授权后立即切换。
    with _CACHE_LOCK:
        cache = _CACHE.setdefault(engine, OrderedDict())
        if key not in cache:
            cache[key] = _legacy(session, preview_id, execution)
            if len(cache) > _CACHE_ENTRIES:
                cache.popitem(last=False)
        cache.move_to_end(key)
        return cache[key]


def save(session: Session, state: ExecutionState) -> None:
    """持久化当前事务已核验的任务授权、检查或入库回执。

    Args:
        session: 已持有写锁并读取或补种执行态的当前事务。
        state: 同一执行作业的完整轻量信封，子作业编号均为正整数。

    Returns:
        无。

    Raises:
        ConflictError: 目标行或授权身份与原执行态不一致。

    Side Effects:
        只更新对应执行态行；与调用方的派发、复验、检查或入库动作同事务回滚。

    Time Semantics:
        写锁覆盖读改写全过程，其他 worker 提交后可见；不自行提交。
    """
    row = session.get(CleaningPreviewRow, state.execution)
    if row is None:
        problem = _invalid()
        raise problem
    original = _decode(row)
    if (
        original.protocol,
        original.execution,
        original.preview_id,
        original.confirmation,
        original.digest,
    ) != (
        state.protocol,
        state.execution,
        state.preview_id,
        state.confirmation,
        state.digest,
    ):
        problem = _invalid()
        raise problem
    # model_copy 的 update 不会运行 Pydantic 校验，写入前按数据库 JSON 表示再次校验。
    validated = ExecutionState.model_validate_json(state.model_dump_json(), strict=True)
    row.report = validated.model_dump(mode="json")


# SQLite 3.51 起 jsonb_each 可直接把嵌套对象交给下一层 JSON 函数，
# 避免把数百 MB 的 projection 和每个任务重新编码为文本。旧版使用相同的 JSON1 投影。
_LEGACY_FIELDS = text(
    """
        SELECT r.key, CASE r.key
            WHEN 'projection' THEN json_object(
                'digest', json_extract(r.value, '$.digest'),
                'tasks', (SELECT json_group_array(json(task)) FROM (
                    SELECT json_extract(t.value, '$.task_key', '$.executable', '$.diagnostics') AS task
                    FROM json_each(r.value, '$.tasks') t ORDER BY t.key
                ))
            )
            ELSE CASE WHEN r.type IN ('true', 'false') THEN r.type
                      WHEN r.type IN ('array', 'object') THEN json(r.value) ELSE json_quote(r.value) END
        END
        FROM cleaning_previews p, json_each(p.report) r
        WHERE p.job_id = :preview AND (
            r.key IN ('protocol', 'execution', 'confirmation', 'children', 'projection')
            OR r.key GLOB '[0-9]*' OR r.key GLOB 'dataset-[0-9]*'
        )
    """.replace(
        "json_each(", "jsonb_each(" if sqlite3.sqlite_version_info >= (3, 51) else "json_each("
    )
)


def _legacy(session: Session, preview_id: int, execution: int) -> ExecutionState:
    """SQLite 内解出旧授权、每个任务三个标量以及当前子作业回执，避免返回任何逐集字段。"""
    # 顶层 JSON 只遍历一次。过滤 evidence、images 后才投影值；projection 分支只返回
    # 摘要和有序任务三元组，即使单个任务含数万原集，也不会把该任务的原始 JSON 发回 Python。
    rows = session.execute(
        _LEGACY_FIELDS,
        {"preview": preview_id},
    )
    fields = {key: json.loads(value) for key, value in rows}
    identifier = fields.get("execution")
    if fields.get("protocol") != PROTOCOL or type(identifier) is not int or identifier != execution:
        raise missing()
    try:
        projection = fields["projection"]
        tasks = [
            dict(zip(("task_key", "executable", "diagnostics"), task, strict=True))
            for task in projection["tasks"]
        ]
        return ExecutionState.model_validate_json(
            json.dumps(
                {
                    "protocol": "agibot2026.execution/v1",
                    "preview_id": preview_id,
                    "execution": execution,
                    "confirmation": fields["confirmation"],
                    "digest": projection["digest"],
                    "children": fields.get("children"),
                    "tasks": tasks,
                    "checks": {k: v for k, v in fields.items() if k.isdecimal()},
                    "datasets": {
                        k.removeprefix("dataset-"): v
                        for k, v in fields.items()
                        if k.startswith("dataset-")
                    },
                }
            ),
            strict=True,
        )
    except (ValueError, KeyError, TypeError) as error:
        raise _invalid() from error


def task_state(session: Session, params: TaskJob, job_id: int, *, seed: bool) -> ExecutionState:
    """核验当前子作业的执行授权。

    Args:
        session: 调用方的受管事务，补种时须先取得写锁。
        params: 从真实子作业读取的预览编号、任务键和冻结摘要。
        job_id: 正整数子作业号，必须与派发或最近换发的授权一致。
        seed: 首次写遗留报告时为真，只读查询为假。

    Returns:
        该子作业所属批次在当前事务内的执行态。

    Raises:
        ConflictError: 批次无授权、摘要变化、子作业未获授权或信封损坏。
        JobNotFoundError: 授权指向的作业不是 G2 预览或执行作业。

    Side Effects:
        seed 为真时可在当前事务补种执行态，不修改原冻结行。

    Time Semantics:
        与换发授权、写检查或入库回执共用同一个写事务。
    """
    identifier = authorized(session, params.preview_id)
    if identifier is not None:
        state = read(session, params.preview_id, identifier, seed=seed)
        if state.digest == params.digest and (state.children or {}).get(params.task_key) == job_id:
            return state
    raise ConflictError((diagnostic("单任务作业未经整份报告授权", DiagnosticCategory.CONFLICT),))
