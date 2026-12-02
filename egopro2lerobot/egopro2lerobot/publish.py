"""将已转换的单集 LeRobot v3.0 目录原子发布到目标存储（如绿联 NAS NFSv3）。

特点：
- 不写多余溯源或 SHA-256 清单文件，保持与官方 EgoProDemo 目录结构完全纯净一致；
- 8 MiB 分块顺序写 + fsync + 远端字节数核对（可选 --verify-hash 开启读回 SHA-256）；
- 全程规避 shutil.copy2 / chmod / RENAME_NOREPLACE，带 14.25s NFSv3 权限抖动重试；
- 先写 `.<uuid>.incoming/`，全部落盘核对通过后原子改名为正式 `<uuid>/`，拒绝静默覆盖。
"""

from __future__ import annotations

import os
import shutil
from contextlib import suppress
from pathlib import Path

from . import fsio

DEFAULT_NAS_FREE_MARGIN_BYTES = 10 * 1024**3  # 默认至少给 NAS 留 10 GiB 余量


def _list_regular_files(root: Path) -> list[Path]:
    """列出本地单集目录内全部普通文件（排序、不跟随软链）。"""
    files: list[Path] = []
    for dirpath, _, filenames in os.walk(root):
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            p = Path(dirpath) / name
            if p.is_file() and not p.is_symlink():
                files.append(p)
    files.sort()
    return files


def publish_episode_dir(
    local_ep_dir: Path,
    dest_ep_dir: Path,
    *,
    verify_hash: bool = False,
    min_free_bytes: int = DEFAULT_NAS_FREE_MARGIN_BYTES,
) -> tuple[int, int]:
    """将本地单集目录原子发布到 dest_ep_dir，返回 (文件数, 上传总字节数)。

    Args:
        local_ep_dir: 本地已转换并校验完成的单集目录（必须含 meta/info.json）。
        dest_ep_dir: 目标单集路径，例如 `<publish_root>/<task_dir>/<file_uuid>`。
        verify_hash: 是否对每个上传文件读回校验 SHA-256；默认 False（已做 TCP + fsync + 字节数核对）。
        min_free_bytes: 目标存储最低保留余量字节数。
    """
    local_ep_dir = local_ep_dir.resolve()
    if not (local_ep_dir / "meta" / "info.json").is_file():
        raise fsio.ToolError(f"本地目录不是完整 LeRobot v3.0 单集（缺 meta/info.json）：{local_ep_dir}")

    if fsio.retry_nfs(lambda: dest_ep_dir.exists(), refresh_path=dest_ep_dir):
        raise FileExistsError(f"目标单集已存在，拒绝覆盖：{dest_ep_dir}")

    files = _list_regular_files(local_ep_dir)
    total_bytes = sum(p.stat().st_size for p in files)

    task_parent = dest_ep_dir.parent
    fsio.retry_nfs(lambda: task_parent.mkdir(parents=True, exist_ok=True), refresh_path=task_parent)

    free = fsio.free_bytes(task_parent)
    if total_bytes + min_free_bytes > free:
        raise fsio.InfraIOError(
            f"目标空间不足：本集需 {fsio.human_bytes(total_bytes)}（另留 {fsio.human_bytes(min_free_bytes)}），"
            f"{task_parent} 仅剩 {fsio.human_bytes(free)}"
        )

    incoming = task_parent / f".{dest_ep_dir.name}.incoming"
    if fsio.retry_nfs(lambda: incoming.exists(), refresh_path=incoming):
        fsio.retry_nfs(lambda: shutil.rmtree(incoming), refresh_path=incoming)

    uploaded_bytes = 0
    try:
        for src in files:
            rel = src.relative_to(local_ep_dir)
            size, _ = fsio.copy_file_atomic(src, incoming / rel, verify_hash=verify_hash)
            uploaded_bytes += size
        fsio.atomic_publish_dir(incoming, dest_ep_dir)
    except BaseException:
        with suppress(OSError):
            if incoming.exists():
                shutil.rmtree(incoming, ignore_errors=True)
        raise

    return len(files), uploaded_bytes
