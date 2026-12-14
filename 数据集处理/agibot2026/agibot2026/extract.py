"""子命令 extract：断点续跑解压 AgiBot World 2026 归档（含分卷与已解压项同步）。"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

from .config import EventReporter, ToolError

SKIPPED_DEPTH_MARKER = ".depth-skipped"


def _mark_skipped_depth_subsets(root: Path) -> None:
    """在跳过深度视频解压的子集根（含 meta/info.json）写入标记供 remove-depth 核验。"""
    stack = [root]
    while stack:
        here = stack.pop()
        if (here / "meta" / "info.json").is_file():
            (here / SKIPPED_DEPTH_MARKER).write_text("1\n", encoding="utf-8")
            continue
        for child in here.iterdir():
            if (
                child.name.startswith(".")
                or child.name in ("videos", "meta", "data") and (here / "meta").is_dir()
                or child.name.startswith("chunk-")
            ):
                continue
            if child.is_dir() and not child.is_symlink():
                stack.append(child)


def run_extract(
    src: Path,
    dst: Path,
    *,
    categories: list[str] | None = None,
    skip_depth_patch: bool = False,
    skip_depth: bool = False,
    dry_run: bool = False,
    skip_mount_check: bool = False,
    reporter: EventReporter | None = None,
) -> int:
    """将源目录下的 .tar.gz 及 .tar.gz.000 分卷解压到目标目录，已完成的包通过 .extract-ok 跳过。"""
    rep = reporter or EventReporter()
    src = src.resolve()
    dst = dst.resolve()
    if not src.is_dir():
        raise ToolError(f"源目录不存在：{src}")
    if src == dst or dst.is_relative_to(src) or src.is_relative_to(dst):
        raise ToolError(f"源目录与目标目录不能重叠：{src} vs {dst}")

    if not skip_mount_check and str(dst).startswith("/mnt/nas_platform"):
        nas_root = Path("/mnt/nas_platform")
        proc = subprocess.run(["mountpoint", "-q", str(nas_root)], check=False)
        if proc.returncode != 0:
            raise ToolError(f"NAS 未挂载，停止执行：{nas_root}")

    selected_roots = [src / c for c in categories] if categories else [src]
    for r in selected_roots:
        if not r.is_dir():
            raise ToolError(f"指定的分类目录不存在：{r}")

    archives: list[Path] = []
    for r in selected_roots:
        for p in sorted(r.rglob("*")):
            if not p.is_file():
                continue
            if p.name.endswith(".tar.gz") or p.name.endswith(".tar.gz.000"):
                archives.append(p)

    pending: list[tuple[Path, str, list[Path], Path, Path]] = []
    skipped_done = 0
    skipped_patch = 0
    failed = 0

    for f in archives:
        rel = f.relative_to(src).as_posix()
        if skip_depth_patch and "depth_patch" in rel:
            skipped_patch += 1
            continue
        if Path(f"{f}.aria2").exists():
            rep.log(f"[跳过-未完成下载] {rel}")
            failed = 1
            continue
        stamp = dst / ".extract-ok" / f"{rel}.ok"
        if stamp.is_file():
            skipped_done += 1
            continue
        if f.name.endswith(".tar.gz.000"):
            prefix = f.name[:-4]
            parts = sorted(f.parent.glob(f"{prefix}.[0-9][0-9][0-9]"))
            out = dst / f.relative_to(src).parent
        else:
            parts = [f]
            out = dst / rel[: -len(".tar.gz")]
        pending.append((f, rel, parts, out, stamp))

    rep.log(
        f"解压扫描完成：共发现 {len(archives)} 个归档，已完成跳过 {skipped_done} 个，"
        f"跳过深度补包 {skipped_patch} 个，待解压 {len(pending)} 个。"
    )
    if dry_run:
        for _, rel, parts, out, _ in pending:
            print(f"[待解压] {rel} ({len(parts)} 分卷) -> {out}")
        print("当前为 --dry-run 预览，未写入任何文件。")
        return 1 if failed else 0

    (dst / ".extract-ok").mkdir(parents=True, exist_ok=True)

    # 先同步源目录中已解压的非归档文件
    for r in selected_roots:
        rel_sub = "" if r == src else r.relative_to(src).as_posix()
        rsync_src = f"{r}/"
        rsync_dst = f"{dst / rel_sub}/" if rel_sub else f"{dst}/"
        Path(rsync_dst).mkdir(parents=True, exist_ok=True)
        rsync_cmd = [
            "rsync",
            "-a",
            "--prune-empty-dirs",
            "--no-owner",
            "--no-group",
            "--ignore-existing",
            "--exclude=*.tar.gz",
            "--exclude=*.tar.gz.[0-9][0-9][0-9]",
            "--exclude=*.aria2",
            rsync_src,
            rsync_dst,
        ]
        if skip_depth_patch:
            rsync_cmd.insert(-2, "--exclude=*depth_patch*")
        if skip_depth:
            rsync_cmd.insert(-2, "--exclude=*.mp4") if "depth_patch" in rsync_src else None
            rsync_cmd.insert(-2, "--exclude=observation.images.*_depth/*.mp4")
        subprocess.run(rsync_cmd, check=True)
        if skip_depth:
            _mark_skipped_depth_subsets(Path(rsync_dst))

    decomp = "pigz -dc" if shutil.which("pigz") else "gzip -dc"
    tar_excludes = (
        ' --exclude="*/observation.images.*_depth/*.mp4" --exclude="observation.images.*_depth/*.mp4"'
        if skip_depth
        else ""
    )

    for idx, (_, rel, parts, out, stamp) in enumerate(pending, 1):
        out.mkdir(parents=True, exist_ok=True)
        stamp.parent.mkdir(parents=True, exist_ok=True)
        rep.log(f"[{idx}/{len(pending)}] 正在解压：{rel}")
        rep.progress("extract", idx - 1, len(pending))
        cmd = f'cat -- "$@" | {decomp} | tar --ignore-zeros{tar_excludes} -xf - -C "$0"'
        proc = subprocess.run(["bash", "-c", cmd, str(out), *[str(p) for p in parts]], check=False)
        if proc.returncode == 0:
            if skip_depth:
                _mark_skipped_depth_subsets(out)
            stamp.touch()
            rep.progress("extract", idx, len(pending))
        else:
            rep.log(f"解压失败：{rel}")
            failed = 1

    rep.result(
        "extract",
        ok=(failed == 0),
        exit_code=failed,
        result={"total": len(archives), "extracted": len(pending), "skipped_done": skipped_done},
    )
    return failed
