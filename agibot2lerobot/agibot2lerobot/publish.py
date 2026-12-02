"""把转换好的数据集发布到目标位置（例如 NAS 挂载目录）。

先复制到目标旁边的临时目录，逐个文件读回来核对 SHA-256，全部一致后才改成正式名字；
中途失败不会留下看起来完整的半成品，已有同名数据集时拒绝覆盖。
"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

from . import fsio
from .report import Reporter, ToolError

_CHUNK = 8 * 1024 * 1024
MANIFEST = "meta/agibot_manifest.sha256"
SPACE_MARGIN = 1024**3


def _files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file())


def _hash(path: Path) -> str:
    def _compute() -> str:
        digest = hashlib.sha256()
        with fsio.open_ro(path) as file:
            while chunk := file.read(_CHUNK):
                digest.update(chunk)
        return digest.hexdigest()

    return fsio.retry_nfs(_compute)


def _copy_with_hash(path: Path, target: Path) -> str:
    """带 NFS 瞬时重试地复制单个文件并 fsync，返回源内容 SHA-256。"""
    def _copy() -> str:
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with fsio.open_ro(path) as source, target.open("wb") as output:
            while chunk := source.read(_CHUNK):
                digest.update(chunk)
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        return digest.hexdigest()

    return fsio.retry_nfs(_copy)


def publish(dataset: str | Path, destination_root: str | Path, reporter: Reporter, verify_hash: bool = True) -> dict:
    dataset = Path(dataset).resolve()
    destination_root = Path(destination_root)
    if not (dataset / "meta/info.json").is_file():
        raise ToolError(f"{dataset} 不是完整的 LeRobot 数据集（缺 meta/info.json）")
    if not destination_root.is_dir():
        raise ToolError(f"目标目录不存在：{destination_root}。如果它是 NAS，请确认已经挂载。")
    final = destination_root / dataset.name
    if final.exists():
        raise ToolError(f"目标已存在，拒绝覆盖：{final}")
    files = [p for p in _files(dataset) if str(p.relative_to(dataset)) != MANIFEST]
    total = sum(p.stat().st_size for p in files)
    free = fsio.free_bytes(destination_root)
    if total + SPACE_MARGIN > free:
        raise ToolError(f"目标空间不够：需要 {fsio.human(total)}，{destination_root} 只剩 {fsio.human(free)}")
    reporter.log(f"发布 {dataset.name} → {destination_root}（{len(files)} 个文件，{fsio.human(total)}）")

    incoming = destination_root / f".{dataset.name}.incoming"
    shutil.rmtree(incoming, ignore_errors=True)
    hashes = {}
    done = 0
    try:
        for path in files:
            relative = path.relative_to(dataset)
            target = incoming / relative
            hashes[str(relative)] = _copy_with_hash(path, target)
            done += path.stat().st_size
            reporter.progress("copy", done, total, dataset=dataset.name, unit="bytes")
        done = 0
        for relative, expected in hashes.items():
            target = incoming / relative
            target_size = fsio.retry_nfs(lambda t=target: t.stat().st_size, refresh_path=target)
            if target_size != (dataset / relative).stat().st_size:
                raise ToolError(f"复制后大小不一致：{relative}")
            if verify_hash and _hash(target) != expected:
                raise ToolError(f"复制后内容校验不一致：{relative}")
            done += target_size
            reporter.progress("check", done, total, dataset=dataset.name, unit="bytes")
        manifest = incoming / MANIFEST
        manifest_text = "".join(f"{digest}  {relative}\n" for relative, digest in sorted(hashes.items()))

        def _write_manifest() -> None:
            tmp = manifest.with_name(manifest.name + ".tmp")
            try:
                tmp.write_text(manifest_text, encoding="utf-8")
                tmp.replace(manifest)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise

        fsio.retry_nfs(_write_manifest)
        fsio.retry_nfs(lambda: incoming.rename(final))
    except BaseException:
        shutil.rmtree(incoming, ignore_errors=True)
        raise
    reporter.log(f"已发布：{final}（{'已逐文件校验 SHA-256' if verify_hash else '只核对了文件大小'}）")
    return {"dataset": str(final), "files": len(files), "bytes": total, "hash_verified": verify_hash}
