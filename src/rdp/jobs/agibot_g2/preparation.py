"""worker 准备边界；复用登记根检查、sandbox_argv 和工具进程管理，不在宿主运行清洗。"""

import hashlib
import json
import re
import shutil
from collections import defaultdict
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path

from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    ExternalError,
    InputError,
)
from rdp.jobs._staged_ingest import atomic_json
from rdp.jobs.agibot_g2._inputs import (
    inventory,
    is_extracted_v21_dir,
    is_redundant_sibling_archive,
    issue,
    registered_files,
    snapshot,
)
from rdp.jobs.agibot_g2._runtime import diagnostic, reader
from rdp.jobs.agibot_g2._stage import Stage, names, prepare
from rdp.jobs.agibot_g2.adapter import Operation
from rdp.jobs.agibot_g2.evidence import InputGroup, RegisteredSource, ToolIdentity, Workspace
from rdp.jobs.processes import ToolCommand
from rdp.jobs.sandbox import SandboxSpec, sandbox_argv
from rdp.tools.registry import source_tree_sha256


@dataclass(frozen=True)
class Discovery:
    """保留局部失败的清单；错误不能导致遗漏整个有问题的输入。

    Attributes:
        inputs: 可直接检查或完整解压的输入，按登记源、相对路径稳定排序。
        blocked: 含源/任务/分卷对象的诊断；无法归属时阻断该登记范围，不假装成功。
    """

    inputs: tuple[InputGroup, ...]
    blocked: tuple[Diagnostic, ...]


def discover_inputs(sources: tuple[RegisteredSource, ...], workspace: Workspace) -> Discovery:
    """仅在已登记范围发现 G2 输入，保留任务、子集与归档补包关系。

    Args:
        sources: 本次任务范围内已登记的目录与单文件；仅已登记单文件可按父路径聚组。
        workspace: 当前作业的只读边界和显式深度策略。

    Returns:
        普通 .tar.gz、完整 .tar.gz.000/.001… 及含 meta/info.json 或 data/meta/info.json
        的 v2.1 子集。同目录分卷组件共享准备单元和全部成员身份；缺卷和下载标记按任务阻断。

    Raises:
        InputError: 登记源为空、越出只读边界或无法保证无 atime 副作用。
        ExternalError: 登记根不可用或输入超出有界扫描的预算。

    Side Effects:
        无（目录只读枚举，独立文件不枚举邻居；每个归档至多 64 MiB 时完整校验流，
        超过时检查卷号、非空大小与首卷 gzip 魔数，解压后检查产物快照及 info、verify）。

    Time Semantics:
        准备前获取集合、大小和原始 mtime_ns，解压及冻结时再次比对。
    """
    if not sources:
        raise InputError((diagnostic("没有登记源"),))
    ordered = tuple(sorted(sources, key=lambda entry: entry.source_id))
    for source in ordered:
        _check_source_boundary(source, workspace)
    deduped, dedup_warnings = _deduped_archive_children(ordered)
    active = tuple(source for source in ordered if source.source_id not in deduped)
    overlapping = _overlapping_sources(active)
    inputs: list[InputGroup] = []
    blocked: list[Diagnostic] = list(dedup_warnings)
    file_parents: dict[Path, list[RegisteredSource]] = defaultdict(list)
    for source in active:
        _collect_source(source, overlapping, inputs, blocked, file_parents)
    for members in file_parents.values():
        groups, errors = registered_files(tuple(members))
        inputs.extend(groups)
        blocked.extend(errors)
    return Discovery(tuple(inputs), tuple(blocked))


def _collect_source(
    source: RegisteredSource,
    overlapping: set[str],
    inputs: list[InputGroup],
    blocked: list[Diagnostic],
    file_parents: dict[Path, list[RegisteredSource]],
) -> None:
    """按单个登记源归集输入或局部阻断，避免单个重叠目录影响同批其他任务。"""
    if source.source_id in overlapping:
        blocked.append(issue(source, ".", "登记源重叠，归属不唯一"))
        return
    root = source.resolved_path
    try:
        if root.is_file():
            file_parents[root.parent].append(source)
            return
        groups, errors = inventory(source)
    except PermissionError as error:
        raise InputError((diagnostic("不能保证无 atime 副作用"),)) from error
    except OSError as error:
        raise ExternalError((diagnostic("无法遍历登记源", DiagnosticCategory.EXTERNAL),)) from error
    except ValueError as error:
        blocked.append(issue(source, ".", str(error)))
        return
    inputs.extend(sorted(groups, key=lambda group: group.relative))
    blocked.extend(errors)


def _check_source_boundary(source: RegisteredSource, workspace: Workspace) -> None:
    """核对每个登记源都在只读边界内且规范路径一致，拒绝越界或漂移软链。"""
    root = source.resolved_path
    if (
        not any(root.is_relative_to(r) for r in workspace.readonly_roots)
        or root.resolve() != root
        or source.registered_path.resolve() != root
    ):
        raise InputError((diagnostic("登记路径解析或只读边界不符"),))


def _overlapping_sources(sources: tuple[RegisteredSource, ...]) -> set[str]:
    """找出互为父子或完全相同的登记源，交由调用方按源阻断而非混用血缘。"""
    overlapping: set[str] = set()
    for index, first in enumerate(sources):
        first_root = first.resolved_path
        for second in sources[index + 1 :]:
            second_root = second.resolved_path
            if first_root.is_relative_to(second_root) or second_root.is_relative_to(first_root):
                overlapping.add(first.source_id)
                overlapping.add(second.source_id)
    return overlapping


def _deduped_archive_children(
    sources: tuple[RegisteredSource, ...],
) -> tuple[set[str], list[Diagnostic]]:
    """已解压 v2.1 父目录与同级完整归档同时登记时，去重保留已解压子集而不误伤真重叠。"""
    deduped: set[str] = set()
    warnings: list[Diagnostic] = []
    for parent in sources:
        parent_root = parent.resolved_path
        if not is_extracted_v21_dir(parent_root):
            continue
        related = [
            other
            for other in sources
            if other.source_id != parent.source_id
            and (
                other.resolved_path.is_relative_to(parent_root)
                or parent_root.is_relative_to(other.resolved_path)
            )
        ]
        if not related or not all(
            other.resolved_path.is_file()
            and is_redundant_sibling_archive(other.resolved_path, parent_root)
            for other in related
        ):
            continue
        for child in related:
            deduped.add(child.source_id)
            warnings.append(
                issue(
                    child,
                    child.resolved_path.name,
                    "与同目录已解压 v2.1 登记源重复，已去重跳过冗余归档",
                ).model_copy(update={"level": DiagnosticLevel.WARNING})
            )
    return deduped, warnings


def prepare_input(
    group: InputGroup, workspace: Workspace, tool: ToolIdentity, *, tool_verified: bool = False
) -> tuple[Path, ...]:
    """解析一组输入对应的子集，拒绝未验证的完成标记或部分解压。

    Args:
        group: 已登记的准备单元，包含全部成员身份和每个文件的大小、mtime_ns。
        workspace: 已核对登记、空间及权限的当前私有暂存。
        tool: 已验证的 G2 程序、配置和规则。
        tool_verified: 仅当前 worker 已复核登记双指纹时为真；单独调用仍复核。

    Returns:
        已解压输入直接只读定位；归档只在暂存内生成，保留原任务下各子集的相对层级。

    Raises:
        ConflictError: 标记不属于当前预览、源、分卷集合、策略、工具或准备产物文件快照。
        ExternalError: 解压、独立工作副本或深度处理未成功，不返回部分子集。

    Side Effects:
        extract 直接从按成员只读绑定的 tmpfs 视图读取，产生的文件只落在本槽 data。
        同目录多组件共用解压目录。keep 包含深度补包；
        remove 仅在私有独立副本调用 depth，元数据不可与源硬链接，不 purge、不覆盖。
        完成标记在全量验证后原子写；裸 .extract-ok 不代表成功，中断证据隔离留存。

    Time Semantics:
        解压前后只复核本组登记成员及文件快照，结束后重验产物；续跑只跳过身份完全一致的已完成单元。
    """
    try:
        command = registered_adapter_command if tool_verified else adapter_command
        return prepare(
            group,
            Stage(
                workspace,
                tool,
                partial(
                    command,
                    workspace=workspace,
                    tool=tool,
                    archive_group=group,
                ),
            ),
        )
    except (ValueError, OSError) as error:
        raise ExternalError(
            (diagnostic(f"准备子集失败：{error}", DiagnosticCategory.EXTERNAL),)
        ) from error


def plan_names(
    task_dirs: tuple[Path, ...], workspace: Workspace, tool: ToolIdentity
) -> tuple[tuple[Path, str | Diagnostic], ...]:
    """为整批源任务分别拟名，不将输出名当作任务身份。

    Args:
        task_dirs: 已发现的全部真实任务目录，各自含原子集，不能为空目录的替身。
        workspace: 当前作业登记及暂存边界。
        tool: 只读 rename 模块所属的已核验工具。

    Returns:
        每个原任务及拟相对输出名或阻断诊断。先对所有 meta/tasks.jsonl 原字符串求精确
        非空交集，再向 rename 提供交集候选，绝不走 union_tasks；同名加 task_<ID> 后缀。

    Raises:
        InputError: 任务不属于登记范围；缺子集词表、交集为空、无安全拟名、仍撞名按任务返回阻断。

    Side Effects:
        无（只读词表并复用命名规则；不执行原地 rename 或 merge）。

    Time Semantics:
        在同批所有子集准备完毕后、冻结和任何任务输出创建前消歧。
    """
    return names(
        task_dirs, Stage(workspace, tool, partial(adapter_command, workspace=workspace, tool=tool))
    )


def adapter_command(
    operation: Operation,
    request_file: Path,
    workspace: Workspace,
    tool: ToolIdentity,
    *,
    archive_group: InputGroup | None = None,
) -> ToolCommand:
    """构建真实 worker 可交给现有外部进程管理器的单次受管命令。

    Args:
        operation: 受管工具动作或产物校验动作，取值见 Operation。
        request_file: 私有作业清单的绝对路径，不从 HTTP 接受 argv。
        workspace: 本次唯一可写持久根，与所有只读输入无交叠。
        tool: 核验过的登记解释器、启动器和 agibot2026 源码根。
        archive_group: extract 时已核验的登记成员；其他操作无需绑定。

    Returns:
        单步超时 12 小时的 ToolCommand；sandbox_argv 强制 bwrap、只读工具和源、私有 tmp，
        设置 PYTHONDONTWRITEBYTECODE=1，用工具 Python -B 加载平台脚本，只从登记树导入工具。

    Raises:
        InputError: 工具环境/路径不可验证、可写挂载越界或不能保证只读且不更新 atime。

    Side Effects:
        无（只校验并构造命令，不启动进程，不继承不受信 PYTHONPATH）。

    Time Semantics:
        独立调用核验双指纹；受管批次复用当前作业已核验的登记身份。
    """
    try:
        _check_tool(tool)
        _check_fingerprints(tool)
    except (OSError, ValueError) as error:
        raise InputError((diagnostic(f"不能建立受管工具命令：{error}"),)) from error
    return registered_adapter_command(
        operation, request_file, workspace, tool, archive_group=archive_group
    )


def registered_adapter_command(
    operation: Operation,
    request_file: Path,
    workspace: Workspace,
    tool: ToolIdentity,
    *,
    archive_group: InputGroup | None = None,
) -> ToolCommand:
    """复用当前作业已核验的登记身份构建命令。

    Args:
        operation: 受管白名单动作。
        request_file: 当前私有作业内的绝对清单路径。
        workspace: 当前独占可写目录及已登记只读边界。
        tool: 当前作业关口已验证双指纹的工具身份。
        archive_group: 解压时必填，只挂载本组冻结的分卷。

    Returns:
        可交给受管进程管理器的工具命令，单步期限 12 小时。

    Raises:
        InputError: 工具路径、内存配置、挂载边界或请求归属不合法。

    Side Effects:
        无（只读请求和路径元数据，不启动命令或扫描工具源码树）。

    Time Semantics:
        作业关口先核验工具；同一作业内各子集调用不重新计算双指纹。
    """
    root = workspace.private_root
    try:
        if (
            request_file.resolve() != request_file
            or root not in request_file.parents
            or not request_file.is_file()
            or root.resolve() != root
        ):
            raise InputError((diagnostic("请求不属于当前作业私有目录"),))
        _check_tool(tool)
        script = Path(__file__).with_name("adapter.py").resolve(strict=True)
        tools = (tool.library_root, tool.interpreter.parent, script)
        roots = (*workspace.readonly_roots, *tools)
        command = (
            str(tool.interpreter),
            "-I",
            "-B",
            str(script),
            str(tool.library_root),
            operation,
            str(request_file),
        )
        argv = sandbox_argv(command, SandboxSpec((root,)), readonly_roots=roots)
        if "--" not in argv:
            if operation == "extract":
                _populate_archive_view(archive_group, request_file, workspace)
            isolated = (
                "/usr/bin/env",
                "-C",
                str(root),
                "SHELLOPTS=pipefail",  # 原生 extract 以 bash 管道解压，必须传播 gzip 的 CRC 错误。
                "OPENBLAS_NUM_THREADS=1",
                *argv,
            )
            return ToolCommand("agibot2lerobot-2026", isolated, root, 12 * 3600.0)
        split = argv.index("--")
        # /tmp 是私有 tmpfs；显式重挂登记源，也使临时登记测试与生产具备同样的只读语义。
        # 解压只需当前登记卷，将数据直接绑定到 view 即可；不另挂其他任务或存储根。
        direct = tools if operation == "extract" else roots
        mounts = tuple(token for r in direct for token in ("--ro-bind", str(r), str(r)))
        if operation == "extract":
            mounts += _archive_mounts(archive_group, request_file, workspace)
        elif operation in ("info", "verify"):
            source = Path(json.loads(request_file.read_bytes())["source"])
            if source.is_relative_to(root):
                # 准备区整体可写以生成报告，但体检和预览必须看只读子集。
                mounts += ("--ro-bind", str(source), str(source))
        isolated = (
            *argv[:split],
            *mounts,
            "--clearenv",
            "--setenv",
            "PATH",
            "/usr/bin:/bin",
            "--setenv",
            "SHELLOPTS",
            "pipefail",  # 原生 extract 以 bash 管道解压，必须传播 gzip 的 CRC 错误。
            "--setenv",
            "OPENBLAS_NUM_THREADS",
            "1",
            "--setenv",
            "PYTHONDONTWRITEBYTECODE",
            "1",
            "--chdir",
            str(root),
            *argv[split:],
        )
        return ToolCommand("agibot2lerobot-2026", isolated, root, 12 * 3600.0)
    except (OSError, ValueError) as error:
        raise InputError((diagnostic(f"不能建立受管工具命令：{error}"),)) from error


def _verified_archive_entries(
    archive_group: InputGroup | None, request_file: Path, workspace: Workspace
) -> tuple[Path, list[tuple[Path, Path]]]:
    """校验归档视图与全部登记成员路径，返回视图目录和 (源路径, 目标路径) 列表。"""
    root = workspace.private_root
    if archive_group is None:
        raise ValueError("解压缺少登记归档")
    view = Path(json.loads(request_file.read_bytes())["source"])
    if root not in view.parents or view.resolve() != view:
        raise ValueError("归档视图不属于暂存")
    base = archive_group.source.resolved_path
    base = base if base.is_dir() else base.parent
    entries: list[tuple[Path, Path]] = []
    for f in archive_group.files:
        src = base / f.relative
        if (
            Path(f.relative).is_absolute()
            or ".." in Path(f.relative).parts
            or src.resolve() != src
            or not any(src.is_relative_to(r) for r in workspace.readonly_roots)
        ):
            raise ValueError("归档成员越界")
        entries.append((src, view / f.relative))
    return view, entries


def _populate_archive_view(
    archive_group: InputGroup | None, request_file: Path, workspace: Workspace
) -> None:
    """无 bwrap 时通过符号链接把已核验归档卷暴露到私有视图目录，不复制原始字节。"""
    _, entries = _verified_archive_entries(archive_group, request_file, workspace)
    for src, dst in entries:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists() and not dst.is_symlink():
            dst.symlink_to(src)


def _archive_mounts(
    archive_group: InputGroup | None, request_file: Path, workspace: Workspace
) -> tuple[str, ...]:
    """只挂载已核验文件；解压只能修改本槽，其他准备槽和报告库均为只读。"""
    root = workspace.private_root
    view, entries = _verified_archive_entries(archive_group, request_file, workspace)
    binds = [token for src, dst in entries for token in ("--ro-bind", str(src), str(dst))]
    return (
        "--ro-bind",
        str(root),
        str(root),
        "--bind",
        str(view.parent),
        str(view.parent),
        "--tmpfs",
        str(view),
        *binds,
        "--remount-ro",
        str(view),
    )


def _check_tool(tool: ToolIdentity) -> None:
    """只核对运行路径和内存配置，不从磁盘重新读取工具源码。"""
    if (
        tool.launcher != tool.library_root / "bin/agibot2026"
        or tool.launcher.resolve() != tool.launcher
        or not tool.launcher.is_file()
    ):
        raise ValueError("启动器不在登记工具内")
    if not tool.interpreter.is_absolute() or not tool.interpreter.is_file():
        raise ValueError("工具解释器与登记启动器不符")
    if any(
        hashlib.sha256(raw).hexdigest() != digest
        for raw, digest in ((tool.rules, tool.rules_sha256), (tool.config, tool.config_sha256))
    ):
        raise ValueError("配置或规则指纹不符")


def _check_fingerprints(tool: ToolIdentity) -> None:
    """独立调用核对启动器身份与源码目录可读性；源码树小修按实测指纹入血缘，不阻断运行。"""
    with reader(tool.launcher) as stream:
        launcher = stream.read(65537)
    if len(launcher) > 65536 or hashlib.sha256(launcher).hexdigest() != tool.launcher_sha256:
        raise ValueError("启动器身份不符")
    match = re.search(rb'^exec (/[^\s]+) -B -m agibot2026 "\$@"$', launcher, re.M)
    if not match or Path(match[1].decode()) != tool.interpreter:
        raise ValueError("工具解释器与登记启动器不符")
    source_tree_sha256(tool.library_root, "agibot2026")


type Part = tuple[InputGroup, Path]


def combine(stage: Stage, base: Part, patch: Part) -> Path:
    """复制完整输入文件而非硬链接；原生补包检查只在成对的工作副本上运行。"""
    identity = json.dumps(
        [asdict(base[0]), asdict(patch[0]), stage.work.depth], default=str, sort_keys=True
    )
    slot = stage.work.private_root / ("input-pair-" + hashlib.sha256(identity.encode()).hexdigest())
    slot.mkdir(mode=0o700)
    for (_, source), name in ((base, "lite"), (patch, "lite_depth_patch")):
        for stamp in snapshot(source):
            relative = Path(stamp.relative)
            if any(p.startswith(".") and p != ".depth-skipped" for p in relative.parts):
                continue
            dest = slot / name / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            with reader(source / relative) as stream, dest.open("xb") as out:
                shutil.copyfileobj(stream, out)
    stage.invoke("patch", {"source": str(slot / "lite_depth_patch"), "depth": stage.work.depth})
    (slot / "lite_depth_patch" / ".depth-skipped").unlink(missing_ok=True)
    (slot / "lite" / ".depth-skipped").unlink(missing_ok=True)
    atomic_json(slot / "complete.json", identity)
    return slot / "lite"
