"""把 SQLite 摘要作为提交点。候选文件在提交前写齐；提交后中断可以按同一批候选件继续发布。"""

import fcntl
import json
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def locked(base: Path) -> Generator[None, None, None]:
    """同一预览的重验、确认与发布共享排他锁，进程退出自动释放。"""
    with (base / ".report.lock").open("ab") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def recover(base: Path, digest: str) -> None:
    """在锁内按已提交的数据库摘要恢复中断的多文件替换；可重复执行。"""
    marker = base / ".publishing"
    if not marker.exists():
        return
    intent = json.loads(marker.read_bytes())
    if digest == intent["old"]:
        # 数据库仍引用旧版本，取消或回滚无需改动任何冻结件。
        return
    if digest != intent["new"]:
        raise ValueError("编辑恢复记录与数据库报告不符")
    stage = base / "work" / f"edit-{int(intent['job'])}"
    # 候选文件保留到发布完成；每次 replace 均可在进程退出后安全重放。
    files = [Path("plans") / f"{_task(task)}.json" for task in intent["tasks"]]
    for relative in [*files, Path("manifest.jsonl"), Path("report.json")]:
        temp = stage / "publish.tmp"
        temp.unlink(missing_ok=True)
        os.link(stage / relative, temp)
        temp.replace(base / relative)
    marker.unlink()


def finish_confirmation(base: Path, digest: str) -> None:
    """只在数据库确认已提交且持锁时发布标记，也能补全提交后进程退出的窗口。"""
    mark = base / "confirmed"
    if not mark.exists():
        pending = base / f"confirm-{digest}.pending"
        if not pending.is_file() or pending.is_symlink() or pending.read_text() != digest:
            raise ValueError("没有对应冻结摘要的确认凭据")
        pending.replace(mark)
    if mark.is_symlink() or mark.read_text() != digest:
        raise ValueError("已确认标记与报告摘要不符")


def _task(value: str) -> str:
    """仅接受原始十进制组件，保留合法的前导零。"""
    if not value.isascii() or not value.isdecimal():
        raise ValueError("编辑恢复记录含无效任务号")
    return value
