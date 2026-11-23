"""单输入暂存与身份标记。原生 .extract-ok 只说明工具结束，不能作为平台续跑凭据。"""

import hashlib
import json
import shutil
from collections import Counter
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from rdp.infra.diagnostics import (
    ConflictError,
    Diagnostic,
    DiagnosticCategory,
    ExternalError,
    InputError,
)
from rdp.jobs.agibot_g2._inputs import recheck_group, snapshot
from rdp.jobs.agibot_g2._io import diagnostic, reader
from rdp.jobs.agibot_g2.adapter import Operation
from rdp.jobs.agibot_g2.evidence import FileStamp, InputGroup, ToolIdentity, Workspace
from rdp.jobs.conversion._process import run_bounded
from rdp.jobs.downloads._ingest_receipt import atomic_json
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.processes import ToolCommand, run_external_process

_ACTIVE: ContextVar[ExecutionContext | None] = ContextVar("g2_worker_context", default=None)


@contextmanager
def managed(context: ExecutionContext) -> Generator[None]:
    """只在当前作业线程绑定日志与取消通道，结束或异常都恢复上下文。"""
    token = _ACTIVE.set(context)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


@dataclass(frozen=True)
class Stage:
    """受管准备上下文。

    Attributes:
        work: 私有工作区及登记范围。
        tool: 冻结的登记工具身份。
        command: 已绑定工作区及工具身份的沙箱命令构造器。
    """

    work: Workspace
    tool: ToolIdentity
    command: Callable[[Operation, Path], ToolCommand]

    def invoke(self, op: Operation, body: dict[str, object]) -> None:
        """每次调用只持有一个有界清单，不把工具参数当成 shell 字符串。"""
        with TemporaryDirectory(dir=self.work.private_root) as tmp:
            request = Path(tmp) / "request.json"
            request.write_text(json.dumps(body))
            cmd = self.command(op, request)
            if ctx := _ACTIVE.get():
                run_external_process(cmd, ctx.reporter, ctx.log, ctx.clock)
                return
            _, err, rc = run_bounded(cmd.argv, timeout_s=cmd.timeout_s)
            if rc:
                raise ExternalError(
                    (
                        diagnostic(
                            f"{op} 退出码 {rc}：{err[-1000:].decode(errors='replace')}",
                            DiagnosticCategory.EXTERNAL,
                        ),
                    )
                )

    def guard(self, path: Path) -> None:
        """暂存与读根互不包含；任何写操作前都核对归属。"""
        root = self.work.private_root
        if (
            root.resolve() != root
            or not root.is_dir()
            or any(
                root.is_relative_to(r) or r.is_relative_to(root) for r in self.work.readonly_roots
            )
        ):
            raise InputError((diagnostic("作业暂存不独立"),))
        if path.resolve() != path or not any(
            path.is_relative_to(r) for r in (root, *self.work.readonly_roots)
        ):
            raise InputError((diagnostic("输入不在受管边界"),))


def _conflict(text: str) -> ConflictError:
    """报告必须重新生成，残片保留而非覆盖。"""
    return ConflictError((diagnostic(text, DiagnosticCategory.CONFLICT),))


def _identity(group: InputGroup, stage: Stage) -> str:
    """既绑定逻辑源也绑定解析路径、分卷清单、策略、工具与实际作业号。"""
    raw = json.dumps(
        (asdict(group), asdict(stage.work), asdict(stage.tool)),
        default=str,
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _copy(group: InputGroup, dest: Path) -> None:
    """仅复制冻结清单的普通文件；元数据与视频均不通过共享 inode 回写源。"""
    base = group.source.resolved_path
    if not base.is_dir():
        base = base.parent
    for f in group.files:
        path = dest / f.relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with reader(base / f.relative) as src, path.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        if path.stat().st_size != f.size_bytes:
            raise _conflict("复制期间源文件大小变化")


def _fresh(group: InputGroup, stage: Stage, slot: Path) -> tuple[FileStamp, ...]:
    """单独准备受限输入视图，在不可共享的私有副本上调用 extract 和 depth。"""
    dest = slot / "data"
    if group.kind == "extracted":
        _copy(group, dest)
    else:
        view = slot / "archives"
        view.mkdir()  # 宿主仅创建空挂载点，归档字节只由受管解压器读取。
        stage.invoke("extract", {"source": str(view), "output": str(dest)})
    files = snapshot(dest)
    roots = _roots(dest, files)
    if not roots:
        raise ValueError("准备后没有 v2.1 子集")
    if stage.work.depth == "remove":
        for root in roots:
            if not (root / "data").exists() and (
                root.name == "lite_depth_patch"
                or group.source.resolved_path.parent.name == "lite_depth_patch"
            ):
                continue  # 独立补包需与另一个源的 lite 一起校验。
            stage.invoke("depth", {"source": str(root)})
        # 去深度会修改成员及元数据；只为这次实际写入重新采集。
        return snapshot(dest)
    return files


def _roots(base: Path, files: tuple[FileStamp, ...]) -> tuple[Path, ...]:
    """从已验证快照导出子集路径，不接受标记内传入的目标目录。"""
    return tuple(
        base / Path(f.relative).parent.parent
        for f in files
        if Path(f.relative).parts[-2:] == ("meta", "info.json")
        and not any(part.startswith(".") for part in Path(f.relative).parts)
    )


def _receipt(files: tuple[FileStamp, ...], identity: str) -> str:
    """使用源清单摘要和完整产物快照生成确定性完成凭据。"""
    return json.dumps(
        {"identity": identity, "files": [asdict(f) for f in files]},
        sort_keys=True,
    )


def prepare(group: InputGroup, stage: Stage) -> tuple[Path, ...]:
    """只复用完全匹配的标记，失败作业不得重用外部工具的局部完成戳。"""
    source = group.source.resolved_path
    for member in (group.source, *group.extra_sources):
        path = member.resolved_path
        stage.guard(path)
        if (
            not any(path.is_relative_to(r) for r in stage.work.readonly_roots)
            or member.registered_path.resolve() != path
        ):
            raise _conflict("源登记或路径解析变化")
    identity = _identity(group, stage)
    key = hashlib.sha256(json.dumps([group.source.source_id, group.relative]).encode()).hexdigest()
    slot = stage.work.private_root / f"input-{key}"
    marker = slot / "complete.json"
    _recheck(group)
    if group.kind == "extracted" and stage.work.depth == "keep":
        return (source / group.relative,)
    if slot.exists():
        if slot.resolve() != slot or not marker.is_file() or marker.is_symlink():
            raise _conflict("已有暂存无有效身份标记或产物变化")
        files = snapshot(slot / "data")
        if marker.read_text() != _receipt(files, identity):
            raise _conflict("已有暂存无有效身份标记或产物变化")
    else:
        slot.mkdir(mode=0o700)
        files = _fresh(group, stage, slot)
        _recheck(group)
        atomic_json(marker, _receipt(files, identity))
    return _roots(slot / "data", files)


def _recheck(group: InputGroup) -> None:
    """准备期间输入失配属于版本冲突，禁止复用旧槽。"""
    try:
        recheck_group(group)
    except (ValueError, OSError) as error:
        raise _conflict(str(error)) from error


def _tasks(file: Path) -> set[str]:
    """只保留原字符串，不先去空白或标点，避免将近似名当作交集。"""
    result: set[str] = set()
    with reader(file) as stream:
        while row := stream.readline(65537):
            if len(row) > 65536 or len(result) > 100_000:
                raise ValueError("任务词表超过预算")
            if row.strip():
                name: object = json.loads(row)["task"]
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("任务名非法")
                result.add(name)
    return result


def candidate(roots: tuple[Path, ...], stage: Stage) -> str:
    """原子集全部参加精确交集；工具仅对非空交集进行格式化。"""
    vocabs = [_tasks(root / "meta/tasks.jsonl") for root in roots]
    if not vocabs or not (common := vocabs[0].intersection(*vocabs[1:])):
        raise ValueError("缺少子集或没有精确共有任务名")
    with TemporaryDirectory(dir=stage.work.private_root) as tmp:
        result = Path(tmp) / "name.json"
        stage.invoke("rename", {"common": sorted(common), "result": str(result)})
        name: object = json.loads(result.read_bytes())
    if (
        not isinstance(name, str)
        or not name
        or Path(name).name != name
        or name in (".", "..")
        or any(ord(c) < 32 for c in name)
    ):
        raise ValueError("无安全拟名")
    return name


def names(tasks: tuple[Path, ...], stage: Stage) -> tuple[tuple[Path, str | Diagnostic], ...]:
    """先求各任务名，再对全批次处理冲突，避免按发现顺序把首个任务当作特例。"""
    planned: list[tuple[Path, str | Diagnostic]] = []
    for task in tasks:
        stage.guard(task)
        try:
            name = candidate(_roots(task, snapshot(task)), stage)
        except (OSError, ValueError, KeyError, TypeError) as error:
            planned.append((task, diagnostic(f"{task.name}：{error}")))
        else:
            planned.append((task, name))
    return disambiguate(planned)


def disambiguate(
    planned: list[tuple[Path, str | Diagnostic]],
) -> tuple[tuple[Path, str | Diagnostic], ...]:
    """全批次最终名字必须唯一，按 task_ID 加后缀后再验证一次。"""
    counts = Counter(n for _, n in planned if isinstance(n, str))
    resolved = [
        (task, f"{n} ({task.name})" if isinstance(n, str) and counts[n] > 1 else n)
        for task, n in planned
    ]
    final = Counter(n for _, n in resolved if isinstance(n, str))
    return tuple(
        (task, diagnostic("按任务 ID 消歧后仍撞名") if isinstance(n, str) and final[n] > 1 else n)
        for task, n in resolved
    )
