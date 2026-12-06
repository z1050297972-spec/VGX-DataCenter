"""写入底座的作业类型与预览作业入口（worker 写入侧，领域层，M1-07，ADR 0005、0009）。

本模块登记通用写入作业类型，具体的建链、新增数据集、改指向、数据来源标注各自在 M1-08、09、10
加预览作业，用本模块的 run_preview 保存结果，再统一提交 nav_write_apply：

- `nav_write_apply`（写导航层）：参数只有预览作业编号。写导航层，恢复方式"标记中断"，
  JobDefinition.writes_navigation=True，所以"导航层恢复失败"标记在时它只排队、不开始。

"预览是只读 worker 作业"（M1-07 工单）：预览要访问存储根（L1、L3、L19），而 Web 不访问存储根。
自己写作业而不用现成队列的理由同 ADR 0005：已有 M0 的作业框架，本模块只加类型。
"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from sqlalchemy import Engine

from rdp.accounts.types import Role
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import DefectError
from rdp.infra.timeutil import ensure_utc
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite import _create_plan as plans
from rdp.jobs.navwrite.jsonio import dump_navigation_json, load_navigation_json
from rdp.jobs.navwrite.lineage_parameters import LINEAGE_PREVIEW_TYPE, LineageParameters
from rdp.jobs.navwrite.models import NavPreview, NavWritePlan, PlanReport, WriteFileStep
from rdp.jobs.navwrite.pipeline import NavWriteDependencies, run_write_plan
from rdp.jobs.navwrite.policy import NAV_APPLY_TYPE as NAV_APPLY_TYPE
from rdp.jobs.navwrite.previews import preview_path, write_preview
from rdp.jobs.records import find_job
from rdp.jobs.registry import JobDefinition
from rdp.jobs.types import ExecutionMode, JobProgress, RecoveryMode

# 稳定的作业类型键，写进持久化的作业记录，不复用历史含义。
NAV_APPLY_NAME = "写导航层"


class NavApplyParameters(BaseModel):
    """写入作业的参数：只指向一份预览，计划本身不通过参数传递。

    Attributes:
        model_config: 冻结，拒绝多余字段，不回显不可信输入。
        preview_job_id: 预览作业编号，严格整数 ≥ 1；该作业必须已成功结束并留有预览文件。
            作业参数上限 16 KiB，装不下一份计划，所以只带编号。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    preview_job_id: int = Field(strict=True, ge=1)


@dataclass(frozen=True)
class PreviewBuild:
    """具体预览作业的 builder 交回的东西。

    Attributes:
        plan: 要执行的计划，plan.state 记录入口位置及新增分配状态。
        report: 给人看的报告，由 plan 推出，不独立重算规则。
        parameters: 要回显的参数（已校验、无秘密）。
    """

    plan: NavWritePlan
    report: PlanReport
    parameters: dict[str, JsonValue]


type PreviewBuilder = Callable[[Callable[[], None]], PreviewBuild]


def run_preview(
    context: ExecutionContext, dependencies: NavWriteDependencies, builder: PreviewBuilder
) -> NavPreview:
    """预览作业的公共收尾：调用 builder、检查可验证、把结果存成文件。

    Args:
        context: 预览作业的执行上下文；预览不拿导航层写锁。
        dependencies: 写入依赖。
        builder: 具体操作的预览生成函数，接收有界检查点（取消和停止检查），返回 PreviewBuild。

    Returns:
        已写入 nav-previews/<作业编号>.json.gz 的 NavPreview；作业编号即 context.job_id。

    Raises:
        InputError: builder 判定输入不合格（诊断由 builder 给出）。
        ExternalError: 访问存储根失败（离线或超时按外部失败，ADR 0006）或写预览文件失败。
        JobCancelledError: 检查点收到取消；已写的预览文件不留（先写临时文件）。
        WorkerStoppingError: worker 停止；RESTART 恢复方式会重新计算。
        DefectError: builder 返回的计划不满足模型约束。

    Side Effects:
        读导航层与存储根（只读），写 nav-previews。不拿写锁、不写导航层。同一作业重跑时先删旧的预览文件。

    Time Semantics:
        正常 1 到 2 秒，与 ADR 0005 估计的单条建链耗时一致；访问存储根的超时取登记值，超时按离线。
        预览状态不是原子快照，写入作业持锁检查路径和新增分配，不核验逐文件内容。
    """
    paths = dependencies.paths
    preview_path(paths, context.job_id).unlink(missing_ok=True)  # 重跑：先删上一次的结果
    if context.reporter.snapshot().progress is None:
        context.reporter.report(
            JobProgress(
                stage_index=1,
                stage_count=1,
                stage_name="生成预览",
                done=0,
                total=1,
                unit="预览",
                total_items=0,
                failed_items=0,
                warning_count=0,
            )
        )
    build = builder(context.reporter.check_cancelled)
    preview = NavPreview(
        preview_job_id=context.job_id,
        created_at=context.clock.now(),
        parameters=build.parameters,
        plan=build.plan,
        report=build.report,
    )
    context.reporter.check_cancelled()  # 写文件之前最后一次响应取消；之后的写入是原子的
    write_preview(paths, preview)
    current_progress = context.reporter.snapshot().progress
    if current_progress is None or (
        current_progress.stage_index == 1
        and current_progress.stage_count == 1
        and (current_progress.total is None or current_progress.done < current_progress.total)
    ):
        context.reporter.report(
            JobProgress(
                stage_index=1,
                stage_count=1,
                stage_name="生成预览",
                done=1,
                total=1,
                unit="预览",
                total_items=max(
                    1, current_progress.total_items if current_progress is not None else 0
                ),
                failed_items=current_progress.failed_items if current_progress is not None else 0,
                warning_count=current_progress.warning_count if current_progress is not None else 0,
            )
        )
    return preview


def execute_apply(dependencies: NavWriteDependencies | None, context: ExecutionContext) -> None:
    """nav_write_apply 的执行函数：读取预览并交给 run_write_plan。

    Args:
        dependencies: worker 的写入依赖；Web 侧登记传 None，执行时缺依赖属于程序缺陷。
        context: 参数为 NavApplyParameters 的执行上下文，mode 只允许 FRESH（中断后不自动续跑）。

    Returns:
        无；作业结果由框架按计数计算：成功为成功，导航层已退回为失败。

    Raises:
        DefectError: 缺依赖、参数类型或 mode 不对。
        InputError: 同 run_write_plan。
        ConflictError: 同 run_write_plan。
        ExternalError: 同 run_write_plan。
        JobCancelledError: 同 run_write_plan。
        WorkerStoppingError: 同 run_write_plan。

    Side Effects:
        同 run_write_plan；提交人身份从作业记录读取，写入变更记录和操作日志。
        人工血缘追加在落恢复日志前补齐实际写作业编号、提交人和 UTC 时刻。

    Time Semantics:
        同 run_write_plan。恢复方式为标记中断：worker 中断后由 recover_navigation_writes 退回，
        不会自动重新执行。
    """
    if dependencies is None or not isinstance(context.parameters, NavApplyParameters):
        raise DefectError()
    if context.mode is not ExecutionMode.FRESH:
        raise DefectError()
    run_write_plan(
        context,
        dependencies,
        context.parameters.preview_job_id,
        prepare_locked=partial(_prepare_lineage_apply, dependencies.rescan.engine, context),
    )


def _prepare_lineage_apply(
    engine: Engine, context: ExecutionContext, preview: NavPreview
) -> NavPreview:
    """按持久作业类型识别人工登记，落恢复日志前补齐实际写作业编号、提交人与 UTC 时刻。"""
    with session_scope(engine, read_only=True) as session:
        source = find_job(session, preview.preview_job_id)
        if source.type_name != LINEAGE_PREVIEW_TYPE:
            return preview
        actor = find_job(session, context.job_id).submitted_by
    parameters = LineageParameters.model_validate(preview.parameters)
    if parameters.action == "remove":
        return preview
    if len(preview.plan.steps) != 1 or not isinstance(preview.plan.steps[0], WriteFileStep):
        raise DefectError()
    step = preview.plan.steps[0]
    payload = load_navigation_json(step.after_content.encode("utf-8"))
    lineage = payload["lineage"]
    if not isinstance(lineage, list) or not lineage or not isinstance(lineage[-1], dict):
        raise DefectError()
    record = lineage[-1]
    record["job_id"] = context.job_id
    record["recorded_by"] = {
        "kind": "人工补录",
        "account_id": actor.account_id,
        "account_name": actor.name,
        "at": ensure_utc(context.clock.now()).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    content = dump_navigation_json(payload)
    stamped = step.model_copy(
        update={"after": plans.image(content), "after_content": content.decode("utf-8")}
    )
    return preview.model_copy(
        update={"plan": preview.plan.model_copy(update={"steps": (stamped,)})}
    )


def build_navwrite_definitions(
    dependencies: NavWriteDependencies | None,
) -> tuple[JobDefinition, ...]:
    """构造通用写入作业类型定义，供 production_registry 加入登记表。

    Args:
        dependencies: worker 传完整依赖；Web 传 None，只能校验提交参数，不能执行。

    Returns:
        仅含 nav_write_apply：RecoveryMode.INTERRUPT、writes_navigation=True；
        并发 1、无 GPU、storage 声明为空
        （写入只碰导航层和状态目录，预览按数据集降级检查存储根，与重新扫描相同）。

    Raises:
        DefectError: 依赖的引擎不受管或 nav_root 不是绝对路径。

    Side Effects:
        只构造定义，不执行、不读配置或存储根。

    Time Semantics:
        Web 与 worker 各在启动登记期构造一次；参数模型和恢复方式不受提交人覆盖。
    """
    if dependencies is not None and not dependencies.rescan.nav_root.is_absolute():
        raise DefectError()
    return (
        JobDefinition(
            NAV_APPLY_TYPE,
            NAV_APPLY_NAME,
            NavApplyParameters,
            RecoveryMode.INTERRUPT,
            partial(execute_apply, dependencies),
            writes_navigation=True,
            submission_role=Role.ADMINISTRATOR,
        ),
    )
