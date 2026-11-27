"""管理服务端冻结身份：先封存实际报告与计划，再确认，执行前独立重验。"""

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from rdp.infra.db.connection import session_scope
from rdp.jobs.agibot_workflow import _identity, _publication, _record
from rdp.jobs.agibot_workflow.report import (
    DepthPolicy,
    RegisteredSource,
    SourceScope,
    WorkflowReport,
)
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.navwrite.errors import nav_conflict_error


@dataclass(frozen=True)
class FileIdentity:
    """两次清点都从登记根重新枚举，不用旧清单驱动遍历。

    Attributes:
        path: 根内规范相对文件名，拒绝逃逸、链接和重复成员。
        size_bytes: 实际普通文件字节数，非负。
        mtime_ns: 文件系统原始整型纳秒修改时刻。
        sha256: 实际内容摘要，防止等长且恢复时间的替换。
    """

    path: str
    size_bytes: int
    mtime_ns: int
    sha256: str


@dataclass(frozen=True)
class ManifestRef:
    """大文件集合逐条流式写入和比对，不把整库的数百万项装进内存或响应。

    Attributes:
        path: 作业私有清单路径，读取时验证归属、普通文件和摘要。
        sha256: 按源标识、根内路径排序的规范清单内容摘要。
        count: 清单记录数，包括零；不单独作为身份。
    """

    path: Path
    sha256: str
    count: int


@dataclass(frozen=True)
class PreparationMarker:
    """仅完整落盘并校验后生成；工具自身按归档名跳过的 manifest 不足为凭。

    Attributes:
        owner_job_id: 准备暂存的预览作业编号。
        task_id: 原任务编号。
        source: 归档所属的单一登记来源。
        archive: 已完成观测或本体归档身份。
        depth: 解压时实际选择，不能把仅 RGB 的暂存用于 keep。
        recipe_sha256: 工具、型号配置与规则共同决定的准备身份。
        members: 已准备的成员清单及内容身份，路径相对独立作业暂存。
    """

    owner_job_id: int
    task_id: str
    source: RegisteredSource
    archive: FileIdentity
    depth: DepthPolicy
    recipe_sha256: str
    members: ManifestRef


@dataclass(frozen=True)
class InputSnapshot:
    """按规范相对路径排序的完整清点；完成标记不是实际文件核验的替代品。

    Attributes:
        files: 按报告版本生成的清单，覆盖 task_info、观测、H5、归档及冻结件。
        markers: 经逐项验证的暂存完成标记；直接只读输入无需标记。
    """

    files: ManifestRef
    markers: tuple[PreparationMarker, ...]


@dataclass(frozen=True)
class ReportRef:
    """只引用服务端的整份封存件，不携带可执行的客户端载荷。

    Attributes:
        preview_job_id: 成功且未失效的预览作业正编号。
        report_sha256: 整份规范报告的 SHA-256，间接绑定清单与每个原生计划。
    """

    preview_job_id: int
    report_sha256: str


def freeze_report(
    deps: ConversionDependencies, report: WorkflowReport, snapshot: InputSnapshot
) -> ReportRef:
    """在预览 worker 中封存完整报告及其来源清单，完成前不可见为可确认。

    Args:
        deps: worker 受管引擎、工具及存储根登记，用于定位暂存与保存报告。
        report: 含全部任务和执行投影的服务端报告，允许全阻断以便展示原因。
        snapshot: 规划前后独立采集且一致的实际文件与暂存清单。

    Returns:
        规范序列化的报告引用；任务原生计划及准备凭据均由摘要传递绑定。

    Raises:
        ConflictError: 源在规划中变化、快照摘要不符、计划与投影不一致或封存件缺失。

    Side Effects:
        仅在当前作业托管空间提交不可变封存件，不写登记源。

    Time Semantics:
        所有任务规划完成并重验后才发布引用，不用生成时刻代替内容身份。
    """
    try:
        identifier = int(report.preview_job_id)
        base = _identity.base(deps, identifier)
        if (
            snapshot.files.path != base / "manifest.jsonl"
            or snapshot.files.sha256 != report.input_sha256
        ):
            problem = nav_conflict_error("ALPHA_FREEZE", "文件清单不属于本轮预览，请重新预览")
            raise problem
        if report.manifest_version == 3:
            # 预览刚完成独占清单及源前后复核，此处检查落盘冻结件，不第三次枚举源。
            _check_frozen_artifacts(deps, report, base, snapshot.files.sha256)
        else:
            check_snapshot(deps, report)
        data = _identity.canonical(_record.REPORT.dump_python(report, mode="json"))
        with (base / "report.json").open("xb") as stream:
            stream.write(data)
        return ReportRef(identifier, hashlib.sha256(data).hexdigest())
    except (OSError, ValueError, KeyError) as error:
        problem = nav_conflict_error("ALPHA_FREEZE", f"{error}，请重新预览")
        raise problem from error


def revalidate_report(
    deps: ConversionDependencies,
    ref: ReportRef,
    source: SourceScope,
    gate: Literal["confirm", "execute"],
) -> WorkflowReport:
    """在 worker 的两个关口分别读取服务端原件并独立核验，不信客户端或旧验证结果。

    Args:
        deps: 当前 worker 的登记、存储访问器及数据库，不从确认载荷提供。
        ref: 用户看到的报告引用；执行时来自已持久化的整份确认。
        source: 根据当前登记重新解析的授权源，不接受客户端路径。
        gate: confirm 核验待确认报告；execute 还要求成功事务中的对应确认。

    Returns:
        服务端完整报告，仅其中列出的全部可执行任务进入执行队列。

    Raises:
        ConflictError: 报告失效、未就绪、零可执行任务、无对应确认或任一绑定不同；
            包括完整文件集合、准备标记及成员、深度、拟名、工具、配置、规则和原生计划变化。

    Side Effects:
        重采当前身份并校验报告字节；有中断的编辑时，按已提交的数据库摘要恢复冻结件。

    Time Semantics:
        确认时与开始执行前分别重验，排队时间不能延长有效性；冲突必须重新预览。
    """
    try:
        base = _identity.base(deps, ref.preview_job_id)
        with _publication.locked(base):
            with session_scope(deps.engine, read_only=True) as session:
                report, digest = _record.read(session, ref.preview_job_id)
                current = _identity.scope(
                    session, source.dataset_id, deps, report.selected_task_ids
                )
            _publication.recover(base, digest)
            if gate == "execute":
                with session_scope(deps.engine, read_only=True) as session:
                    if not _record.confirmed(session, ref.preview_job_id):
                        problem = nav_conflict_error("ALPHA_EXPIRED", "缺少数据库确认")
                        raise problem
                _publication.finish_confirmation(base, digest)
        if (
            not report.executable_ids
            or source != current
            or report.source != source
            or ref.report_sha256 != digest
            or _identity.file_digest(base / "report.json") != digest
        ):
            problem = nav_conflict_error(
                "ALPHA_EXPIRED", "没有可执行任务、范围或报告身份不符，请重新预览"
            )
            raise problem
        check_snapshot(deps, report)
        return report
    except (OSError, ValueError, KeyError) as error:
        problem = nav_conflict_error("ALPHA_EXPIRED", f"{error}，请重新预览")
        raise problem from error


def verify_child(
    deps: ConversionDependencies,
    ref: ReportRef,
    source: SourceScope,
    task_id: str,
) -> WorkflowReport:
    """单子任务启动前的轻量身份复核：校验已确认报告、工具启动器/配方和本任务计划，不重复全盘枚举源。

    Args:
        deps: worker 的登记、数据库与存储依赖。
        ref: 已确认的整份报告引用。
        source: 预览记录中的授权源范围。
        task_id: 本子作业对应的任务编号。

    Returns:
        已校验的服务端冻结报告。

    Raises:
        ConflictError: 确认缺失、报告/计划/工具启动器或登记配置规则变化。

    Side Effects:
        只读数据库、登记包与本任务的冻结计划文件；若有未收尾确认标记则补齐。

    Time Semantics:
        子任务启动时执行一次；全盘源快照已在确认关口校验。
    """
    try:
        return _verify_child_locked(deps, ref, source, task_id)
    except (OSError, ValueError, KeyError, StopIteration) as error:
        problem = nav_conflict_error("ALPHA_EXPIRED", f"{error}，请重新预览")
        raise problem from error


def _verify_child_locked(
    deps: ConversionDependencies,
    ref: ReportRef,
    source: SourceScope,
    task_id: str,
) -> WorkflowReport:
    """读取数据库确认与本任务冻结计划并校验工具启动器与配方，不枚举全盘源。"""
    base = _identity.base(deps, ref.preview_job_id)
    with _publication.locked(base):
        with session_scope(deps.engine, read_only=True) as session:
            report, digest = _record.read(session, ref.preview_job_id)
            current = _identity.scope(session, source.dataset_id, deps, report.selected_task_ids)
            confirmed = _record.confirmed(session, ref.preview_job_id)
        if not confirmed:
            raise ValueError("缺少数据库确认")
        _publication.recover(base, digest)
        _publication.finish_confirmation(base, digest)
    if (
        task_id not in report.executable_ids
        or source != current
        or report.source != source
        or ref.report_sha256 != digest
        or _identity.file_digest(base / "report.json") != digest
    ):
        raise ValueError("范围、任务或报告身份不符")
    tool = _identity.tool(deps)
    if tool.manifest is None or tool.manifest.program.sha256 != report.launcher_sha256:
        raise ValueError("工具启动器指纹变化")
    for name, data in _identity.recipes(deps, tool).items():
        if data != _identity.read_bytes_retry(base / "recipes" / name):
            raise ValueError("登记配置或规则变化")
    task = next(t for t in report.tasks if t.task_id == task_id)
    if (
        not task.native_plan_sha256
        or _identity.file_digest(base / "plans" / f"{task.task_id}.json") != task.native_plan_sha256
    ):
        raise ValueError("封存计划与投影不符")
    _verify_child_manifest_entries(deps, report, base, task_id)
    return report


def _verify_child_manifest_entries(
    deps: ConversionDependencies, report: WorkflowReport, base: Path, task_id: str
) -> None:
    """只核对清单中属于当前任务的标注和准备完成标记的元数据，避免重扫整批全部源。"""
    import json

    roots = snapshot_roots(deps, report)
    manifest_path = base / "manifest.jsonl"
    if _identity.file_digest(manifest_path) != report.input_sha256:
        raise ValueError("封存文件清单摘要变化")
    wanted = {f"task_{task_id}.json", f"complete-{task_id}.json"}
    for line in manifest_path.read_bytes().splitlines():
        if not line:
            continue
        label, _logical, rel, size, mtime_ns, _ident = json.loads(line)
        if Path(rel).name not in wanted:
            continue
        root = roots.get(label)
        if root is None:
            raise ValueError("任务清单根映射缺失")
        st = (root / rel).stat()
        if (st.st_size, st.st_mtime_ns) != (size, mtime_ns):
            raise ValueError("当前任务标注或准备标记变化")


def snapshot_roots(deps: ConversionDependencies, report: WorkflowReport) -> dict[str, Path]:
    """重建覆盖全部输入与准备件的具名清单范围。

    Args:
        deps: worker 的登记、数据库与存储依赖。
        report: 待重验的冻结预览报告。

    Returns:
        登记源、准备区、配置与计划的绝对路径。

    Raises:
        ConflictError: 暂存路径越界或含链接。

    Side Effects:
        无，只读登记和冻结数据。

    Time Semantics:
        针对本次核验时的实际输入。
    """
    base = _identity.base(deps, int(report.preview_job_id))
    return {
        **_identity.source_roots(deps, report.source),
        **{k: base / k for k in ("recipes", "prepared", "plans")},
    }


def check_snapshot(deps: ConversionDependencies, report: WorkflowReport) -> None:
    """从当前登记和磁盘重新采集身份，逐项核对冻结计划。

    Args:
        deps: worker 的登记、数据库与存储依赖。
        report: 待重验的冻结预览报告。

    Returns:
        无，全部冻结件一致时返回。

    Raises:
        ValueError: 冻结的配置、工具、文件清单或计划已发生变化。

    Side Effects:
        无，只读登记和冻结数据。

    Time Semantics:
        针对本次核验时的实际输入。
    """
    base = _identity.base(deps, int(report.preview_job_id))
    roots = snapshot_roots(deps, report)
    if report.manifest_version == 3:
        digest = _identity.input_manifest(roots, report.depth).sha256
    else:
        digest, _ = _identity.manifest(roots, legacy=report.manifest_version == 1)
    _check_frozen_artifacts(deps, report, base, digest)


def _check_frozen_artifacts(
    deps: ConversionDependencies, report: WorkflowReport, base: Path, digest: str
) -> None:
    """核对已采集清单及落盘冻结件，同一作业封存无需再枚举源。"""
    if digest != report.input_sha256 or _identity.file_digest(base / "manifest.jsonl") != digest:
        raise ValueError("源、暂存、配置或计划身份变化")
    tool = _identity.tool(deps)
    manifest = tool.manifest
    # 允许 Python 源码树小修漂移（运行时实测指纹写入血缘），启动器/配置/规则仍严格一致。
    if manifest is None or manifest.program.sha256 != report.launcher_sha256:
        raise ValueError("工具启动器指纹变化")
    for name, data in _identity.recipes(deps, tool).items():
        if data != _identity.read_bytes_retry(base / "recipes" / name):
            raise ValueError("登记配置或规则变化")
    executable = tuple(t.task_id for t in report.tasks if t.native_plan_sha256 and not t.blockers)
    if executable != report.executable_ids or len(set(executable)) != len(executable):
        raise ValueError("报告可执行任务不一致")
    for task in report.tasks:
        if (
            task.native_plan_sha256
            and _identity.file_digest(base / "plans" / f"{task.task_id}.json")
            != task.native_plan_sha256
        ):
            raise ValueError("封存计划与投影不符")
