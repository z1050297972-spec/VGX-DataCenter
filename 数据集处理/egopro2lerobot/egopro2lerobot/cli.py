"""egopro2lerobot 统一命令行入口：inspect / convert / stream / verify / publish。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, convert, discover, fsio, publish, stream, verify


def _load_task_filter(task_args: list[str] | None, tasks_file: Path | None) -> set[str] | None:
    """合并 --task 与 --tasks-file 过滤集合；均未指定时返回 None（表示全部任务）。"""
    selected: set[str] = set()
    if task_args:
        for t in task_args:
            t_clean = t.strip()
            if t_clean:
                selected.add(t_clean)
    if tasks_file is not None:
        if not tasks_file.is_file():
            raise fsio.ToolError(f"任务列表文件不存在：{tasks_file}")
        for line in tasks_file.read_text(encoding="utf-8").splitlines():
            t_clean = line.strip()
            if t_clean and not t_clean.startswith("#"):
                selected.add(t_clean)
    return selected or None


def build_parser() -> argparse.ArgumentParser:
    """构造 CLI 参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="egopro2lerobot",
        description="光轮 EgoSuite（EgoProStandard / EgoProDemo）MCAP 转官方 LeRobot v3.0 独立工具",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. inspect
    p_ins = sub.add_parser("inspect", help="只读巡检源盘任务规模、磁盘分布与可选 MCAP summary 抽检")
    p_ins.add_argument("--raw-root", action="append", required=True, type=Path, help="源 MCAP 根目录（可多次传入双盘路径）")
    p_ins.add_argument("--task", action="append", help="仅巡检指定任务目录名（可多次指定）")
    p_ins.add_argument("--tasks-file", type=Path, help="按行读取要巡检的任务目录名文件")
    p_ins.add_argument("--publish-root", type=Path, help="可选目标发布目录，用于统计已发布数量")
    p_ins.add_argument("--probe-summary", type=int, default=0, help="抽检 N 条 MCAP 尾部 summary（默认 0 不读文件内容）")

    # 2. convert
    p_conv = sub.add_parser("convert", help="转换单条或多条 MCAP 到本地目录（<output>/<原任务目录名>/<mcap文件名>/）")
    p_conv.add_argument("inputs", nargs="+", type=Path, help="源 .mcap 文件、任务目录或根目录")
    p_conv.add_argument("-o", "--output", required=True, type=Path, help="输出根目录（如 /mnt/nas_platform/EgoSuite-LightWheel）")
    p_conv.add_argument("--overwrite", action="store_true", help="目标 episode 目录已存在时允许覆盖")
    p_conv.add_argument("--max-hand-bad-ratio", type=float, default=None, help="可选：手部坏帧占比超过该值则跳过（默认不过滤）")
    p_conv.add_argument("--max-hand-bad-streak", type=int, default=None, help="可选：最长连续手部坏帧超过该值则跳过（默认不过滤）")

    # 3. stream
    p_str = sub.add_parser("stream", help="主力大批量流水线：本地 NVMe 逐集转换 → 原子上传 NAS → 立即释放本地空间（支持断点续跑）")
    p_str.add_argument("--raw-root", action="append", required=True, type=Path, help="源 MCAP 根目录（可多次传入双盘路径）")
    p_str.add_argument("--publish-root", required=True, type=Path, help="最终发布目录（如 /mnt/nas_platform/EgoSuite-LightWheel）")
    p_str.add_argument(
        "--work-root",
        type=Path,
        default=stream.DEFAULT_WORK_ROOT,
        help=f"本地 NVMe 暂存与断点日志目录（禁止 tmpfs，默认 {stream.DEFAULT_WORK_ROOT}）",
    )
    p_str.add_argument("--task", action="append", help="仅转换指定任务目录名（可多次指定）")
    p_str.add_argument("--tasks-file", type=Path, help="按行读取待转换的任务目录名文件")
    p_str.add_argument("--workers", type=int, default=2, help="并发 worker 进程数（默认 2，每 20 集轮换防内存膨胀）")
    p_str.add_argument("--max-per-disk", type=int, default=0, help="单块物理源盘最大并发数（默认 0 自动：双盘每盘 1，单盘跟随 workers 最高 2）")
    p_str.add_argument("--max-episodes", type=int, default=None, help="本次最多处理 N 集（试跑用）")
    p_str.add_argument("--verify-hash", action="store_true", help="上传后读回整文件校验 SHA-256（默认关闭：仅 fsync + 远端字节数核对）")
    p_str.add_argument("--allow-tmpfs-work", action="store_true", help="允许将 --work-root 放在 tmpfs（仅小样本临时测试用）")
    p_str.add_argument("--min-local-free-gb", type=float, default=stream.DEFAULT_MIN_LOCAL_FREE_GB, help="本地暂存盘最低保留余量（GiB，默认 4）")
    p_str.add_argument("--min-nas-free-gb", type=float, default=stream.DEFAULT_MIN_NAS_FREE_GB, help="目标发布盘最低保留余量（GiB，默认 10）")
    p_str.add_argument("--min-free-mem-mb", type=float, default=stream.DEFAULT_MIN_FREE_MEM_MB, help="主机可用内存背压阈值（MiB，默认 2048）")
    p_str.add_argument("--max-hand-bad-ratio", type=float, default=None, help="可选：手部坏帧占比阈值（默认不过滤）")
    p_str.add_argument("--max-hand-bad-streak", type=int, default=None, help="可选：最长连续手部坏帧阈值（默认不过滤）")
    p_str.add_argument("--fail-fast", action="store_true", help="遇到单条坏 MCAP 立即中止而非记录跳过")

    # 4. verify
    p_ver = sub.add_parser("verify", help="四层校验单个或多个已转换的 LeRobot v3.0 episode 目录")
    p_ver.add_argument("target", type=Path, help="单集目录、任务目录或总发布目录")
    p_ver.add_argument("--raw-mcap", type=Path, default=None, help="可选：提供源 MCAP 文件以比对无损视频帧 0 像素误差（仅单集时有效）")
    p_ver.add_argument("--sample", type=int, default=0, help="目录含多集时均匀抽检 N 集（默认 0 表示全部）")
    p_ver.add_argument("--no-load", action="store_true", help="跳过 LeRobotDataset 加载抽帧检查（仅查结构/视频头/Parquet）")
    p_ver.add_argument("--extra-lerobot-python", type=Path, default=None, help="可选：额外用另一环境 Python（如 lerobot 0.6.2）验证 pyav + torchcodec")

    # 5. publish
    p_pub = sub.add_parser("publish", help="将本地已转换的单集目录原子发布到 NAS（拒绝覆盖）")
    p_pub.add_argument("source", type=Path, help="本地单集目录（含 meta/info.json）")
    p_pub.add_argument("destination", type=Path, help="目标单集路径（如 /mnt/nas_platform/EgoSuite-LightWheel/<task>/<uuid>）")
    p_pub.add_argument("--verify-hash", action="store_true", help="上传后读回整文件校验 SHA-256（默认关闭）")
    p_pub.add_argument("--min-nas-free-gb", type=float, default=10.0, help="目标存储最低保留余量（GiB，默认 10）")

    return parser


def _cmd_inspect(args: argparse.Namespace) -> int:
    tasks = _load_task_filter(args.task, args.tasks_file)
    report = discover.inspect_sources(
        args.raw_root,
        tasks=tasks,
        publish_root=args.publish_root,
        probe_summary_limit=args.probe_summary,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def _cmd_convert(args: argparse.Namespace) -> int:
    items, _ = discover.discover_mcaps(args.inputs)
    if not items:
        raise fsio.ToolError("未在输入路径中找到任何 .mcap 文件。")
    for idx, it in enumerate(items, 1):
        res = convert.convert_episode(
            it.path,
            args.output,
            overwrite=args.overwrite,
            task_dir_name=it.task_dir_name,
            max_hand_bad_ratio=args.max_hand_bad_ratio,
            max_hand_bad_streak=args.max_hand_bad_streak,
        )
        if res.skipped_reason is not None:
            print(f"[{idx}/{len(items)}] SKIP {it.task_dir_name}/{it.file_uuid}: {res.skipped_reason}", file=sys.stderr)
            continue
        ratio = res.output_bytes / max(res.source_bytes, 1)
        speed = (res.source_bytes / 1e6) / max(res.elapsed_s, 1e-6)
        print(
            f"[{idx}/{len(items)}] OK {res.output_dir} "
            f"({res.total_frames}f@{res.fps}fps, body={res.has_body_pose}, bad={res.hand_bad_frame_count}, "
            f"{fsio.human_bytes(res.source_bytes)}->{fsio.human_bytes(res.output_bytes)} [{ratio:.2f}x], "
            f"{res.elapsed_s:.2f}s / {speed:.1f} MB/s)"
        )
    return 0


def _cmd_stream(args: argparse.Namespace) -> int:
    tasks = _load_task_filter(args.task, args.tasks_file)
    cfg = stream.StreamConfig(
        raw_roots=args.raw_root,
        publish_root=args.publish_root,
        work_root=args.work_root,
        tasks=tasks,
        workers=args.workers,
        max_per_disk=args.max_per_disk,
        max_episodes=args.max_episodes,
        verify_hash=args.verify_hash,
        allow_tmpfs_work=args.allow_tmpfs_work,
        min_local_free_gb=args.min_local_free_gb,
        min_nas_free_gb=args.min_nas_free_gb,
        min_free_mem_mb=args.min_free_mem_mb,
        max_hand_bad_ratio=args.max_hand_bad_ratio,
        max_hand_bad_streak=args.max_hand_bad_streak,
        fail_fast=args.fail_fast,
    )
    summary = stream.run_stream(cfg)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 130 if summary.get("interrupted") else 0


def _cmd_verify(args: argparse.Namespace) -> int:
    ep_dirs = verify.find_episode_dirs(args.target)
    if not ep_dirs:
        raise fsio.ToolError(f"未在目标路径中找到任何包含 meta/info.json 的目录：{args.target}")
    if args.raw_mcap is not None and len(ep_dirs) != 1:
        raise fsio.ToolError("--raw-mcap 仅支持单集校验")
    if args.sample > 0 and len(ep_dirs) > args.sample:
        step = max(1, len(ep_dirs) // args.sample)
        ep_dirs = ep_dirs[::step][: args.sample]

    results = []
    for idx, ep_dir in enumerate(ep_dirs, 1):
        res = verify.verify_episode(
            ep_dir,
            raw_mcap=args.raw_mcap,
            check_load=not args.no_load,
            extra_lerobot_python=args.extra_lerobot_python,
        )
        results.append(res)
        print(
            f"[{idx}/{len(ep_dirs)}] PASS {ep_dir.parent.name}/{ep_dir.name} "
            f"({res['frames']}f@{res['fps']}fps, bad={res['hand_bad_frames']})",
            file=sys.stderr,
        )
    print(json.dumps({"checked": len(results), "results": results}, indent=2, ensure_ascii=False))
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    fsio.ensure_writable_destination(args.destination.parent)
    files, total_bytes = publish.publish_episode_dir(
        args.source,
        args.destination,
        verify_hash=args.verify_hash,
        min_free_bytes=int(args.min_nas_free_gb * (1024**3)),
    )
    print(
        json.dumps(
            {
                "destination": str(args.destination),
                "files": files,
                "bytes": total_bytes,
                "hash_verified": args.verify_hash,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI 主入口。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "inspect":
            return _cmd_inspect(args)
        if args.command == "convert":
            return _cmd_convert(args)
        if args.command == "stream":
            return _cmd_stream(args)
        if args.command == "verify":
            return _cmd_verify(args)
        if args.command == "publish":
            return _cmd_publish(args)
        parser.error(f"未知子命令：{args.command}")
    except fsio.ToolError as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已中断。", file=sys.stderr)
        return 130
    return 0
