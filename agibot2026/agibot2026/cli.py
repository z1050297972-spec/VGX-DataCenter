"""统一命令行入口：与 mcap2lerobot / agibot2lerobot-g2 规格对齐的子命令与丰富选项。"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from . import __version__
from .cleaning import run_clean, run_info, run_verify
from .config import (
    DEFAULT_CLEANING_CONFIG,
    EventReporter,
    ToolError,
    apply_cli_overrides,
    load_cleaning_config,
)
from .depth import ERRORS as DEPTH_ERRORS, run_remove_depth
from .extract import run_extract
from .rename import CATEGORIES, run_rename_tasks


def _add_cleaning_override_args(parser: argparse.ArgumentParser) -> None:
    """为 verify / clean / pipeline 统一挂载三层漏斗清洗的可调参数选项。"""
    group = parser.add_argument_group("三层漏斗清洗规则选项（覆盖配置文件默认值）")
    group.add_argument(
        "-c",
        "--config",
        type=Path,
        default=DEFAULT_CLEANING_CONFIG,
        help=f"清洗规则 TOML 配置文件路径（默认：{DEFAULT_CLEANING_CONFIG.name}）",
    )
    group.add_argument(
        "--trim-scope",
        choices=("head-tail", "all"),
        default=None,
        help="head-tail(默认): 只自动裁剪贴着集首/集尾的静止段；all: 同时裁剪段中静止并记录 cut_boundaries",
    )
    group.add_argument(
        "--long-static-s",
        type=float,
        default=None,
        help="触发长静止候选段的最短持续时长（秒，默认 3.0s = 90 步）",
    )
    group.add_argument(
        "--min-delete-s",
        type=float,
        default=None,
        help="留出动作/交互缓冲后，净删除区间仍需满足的最短时长（秒，默认 3.0s = 90 步）",
    )
    group.add_argument(
        "--buffer-frames",
        type=int,
        default=None,
        help="靠近动作或任务交互边界保留的缓冲帧数（默认 15 帧 = 0.5s）",
    )
    group.add_argument(
        "--min-episode-frames",
        type=int,
        default=None,
        help="裁剪后单集最少保留帧数（默认 30 帧 = 1.0s；不足则自动撤回该集静止裁剪）",
    )
    group.add_argument(
        "--step-threshold",
        type=float,
        default=None,
        help="第一层：全身位姿与动作目标单步最大绝对差阈值（默认 0.001）",
    )
    group.add_argument(
        "--window-span-threshold",
        type=float,
        default=None,
        help="第一层：候选段内 1 秒（30 帧）滑窗最大极差阈值（默认 0.003，拦截慢漂）",
    )
    group.add_argument(
        "--segment-span-threshold",
        type=float,
        default=None,
        help="第一层：候选段整段最大极差/位移/四元数转角阈值（默认 0.005，拦截长时蠕动）",
    )
    group.add_argument(
        "--visual-global-threshold",
        type=float,
        default=None,
        help="第二层：工作区相机 0.1s 帧对全画面平均像素差阈值（默认 2.0）",
    )
    group.add_argument(
        "--visual-patch-threshold",
        type=float,
        default=None,
        help="第二层：工作区相机 0.1s 帧对 8x8 局部网格最大块像素差阈值（默认 6.0，捕捉顾客走近/衣物余摆）",
    )
    group.add_argument(
        "--visual-confirm-steps",
        type=int,
        default=None,
        help="第二层：抗单帧闪烁的连续确认采样步数（默认 2 步 = 0.2s）",
    )
    group.add_argument(
        "--no-visual",
        action="store_true",
        help="跳过第二层多相机视频抽帧定界，仅使用第一层数值与事件门（用于秒级快速扫描）",
    )
    group.add_argument(
        "--allow-unobservable-base",
        action="store_true",
        help="允许对缺少 state/robot/position 的 37 个桌面/固定点位子集同样执行自动裁剪",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agibot2026",
        description="AgiBot World 2026 (G2 / LeRobot v2.1) 统一解压、去深度、任务重命名与三层多模态清洗工具。",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--events",
        metavar="FILE|-|/dev/stderr",
        default=None,
        help="可选：将结构化进度与结果以 JSONL 写入指定文件、stdout(-) 或 /dev/stderr",
    )

    subparsers = parser.add_subparsers(dest="command", required=True, metavar="SUBCOMMAND")

    # 1. info
    p_info = subparsers.add_parser("info", help="查看单个子集或数据集总目录的概要信息")
    p_info.add_argument(
        "target",
        nargs="?",
        type=Path,
        default=Path("/mnt/nas_platform/agibot_world_2026"),
        help="单个子集或总目录路径（默认：/mnt/nas_platform/agibot_world_2026）",
    )

    # 2. extract
    p_ext = subparsers.add_parser("extract", help="断点续跑解压 .tar.gz 与 .tar.gz.000 分卷归档到目标盘")
    p_ext.add_argument(
        "--src",
        type=Path,
        default=Path("/mnt/dataset1/agibot_world_2026"),
        help="源归档根目录（默认：/mnt/dataset1/agibot_world_2026）",
    )
    p_ext.add_argument(
        "--dst",
        type=Path,
        default=Path("/mnt/nas_platform/agibot_world_2026"),
        help="解压目标根目录（默认：/mnt/nas_platform/agibot_world_2026）",
    )
    p_ext.add_argument(
        "--category",
        action="append",
        choices=(*CATEGORIES, "simulation"),
        help="仅解压指定大类（可多次指定；默认解压全部四大类）",
    )
    p_ext.add_argument(
        "--skip-depth-patch",
        action="store_true",
        help="解压时直接跳过 simulation 下的 lite_depth_patch 深度补包归档",
    )
    p_ext.add_argument(
        "--skip-depth",
        action="store_true",
        help="流式解压时直接跳过深度视频 MP4 落盘（配合 remove-depth --apply 免写 95% 深度体积）",
    )
    p_ext.add_argument(
        "--dry-run",
        action="store_true",
        help="只预览待解压归档与已完成跳过数量，不实际写入",
    )
    p_ext.add_argument(
        "--skip-mount-check",
        action="store_true",
        help="跳过 /mnt/nas_platform 挂载点检查（用于本地或临时目录测试）",
    )

    # 3. remove-depth
    p_dep = subparsers.add_parser(
        "remove-depth",
        help="离线剔除 LeRobot v2.1 深度视频并同步更新 info.json 与 episodes_stats.jsonl（默认只预览）",
    )
    p_dep.add_argument(
        "root",
        nargs="?",
        type=Path,
        default=Path("/mnt/nas_platform/agibot_world_2026"),
        help="单个子集或 --batch 总目录绝对路径（默认：/mnt/nas_platform/agibot_world_2026）",
    )
    p_dep.add_argument("--batch", action="store_true", help="递归扫描总目录下所有已解压子集和仿真深度补包")
    p_dep.add_argument("--skip-blocked", action="store_true", help="批量执行时跳过受阻目录，仅处理通过校验的子集")
    p_dep.add_argument("--confirm-permanent", action="store_true", help="与 --batch --purge 配合使用以确认永久删除深度视频")
    p_dep.add_argument(
        "--remove-backup-dir",
        action="store_true",
        help="在 --purge --confirm-permanent 永久删除深度视频后，连同 .depth-backup 元数据留底外壳目录一并清理",
    )
    dep_act = p_dep.add_mutually_exclusive_group()
    dep_act.add_argument("--apply", action="store_true", help="实际隔离深度视频并改写元数据（保留可恢复备份）")
    dep_act.add_argument("--restore", action="store_true", help="按同级 .depth-backup 备份恢复单个子集")
    dep_act.add_argument("--purge", action="store_true", help="批量查看或永久删除已隔离的深度视频备份")

    # 4. rename-tasks
    p_ren = subparsers.add_parser(
        "rename-tasks",
        help="将 task_<ID> 目录改名为子集 meta/tasks.jsonl 的共有任务名（默认只读预览）",
    )
    p_ren.add_argument(
        "root",
        nargs="?",
        type=Path,
        default=Path("/mnt/nas_platform/agibot_world_2026"),
        help="数据集总目录路径（默认：/mnt/nas_platform/agibot_world_2026）",
    )
    p_ren.add_argument(
        "--mode",
        choices=("conflict-id", "always-id", "merge"),
        default="conflict-id",
        help="conflict-id(默认): 仅同级重名时加 task_ID；always-id: 全部保留 task_ID 后缀；merge: 同名任务合并子集目录",
    )
    p_ren.add_argument("--no-spaces", action="store_true", help="将目录名中的空格与标点统一替换为下划线 _")
    p_ren.add_argument("--apply", action="store_true", help="实际执行目录改名（默认仅打印预览对照表）")

    # 5. verify
    p_ver = subparsers.add_parser(
        "verify",
        help="运行双模型共识三层漏斗清洗检测，输出可裁静止区间、复核项及可选六路相机联审拼图",
    )
    p_ver.add_argument("target", type=Path, help="要检查的单个子集或总目录路径")
    p_ver.add_argument("-v", "--verbose", action="count", default=0, help="-v 打印每集删除区间，-vv 同时打印全部复核明细")
    p_ver.add_argument("--result", type=Path, default=None, help="将完整结构化清洗预览报告写入指定 JSON 文件")
    p_ver.add_argument(
        "--export-contact-sheets",
        type=Path,
        default=None,
        metavar="DIR",
        help="为检出的删除区间和争议慢漂/缺位姿区间自动导出六路相机 × 采样时刻联审拼图 PNG",
    )
    p_ver.add_argument("--max-episodes", type=int, default=None, help="每个子集最多抽检前 N 集（默认检查全部集）")
    _add_cleaning_override_args(p_ver)

    # 6. clean
    p_cln = subparsers.add_parser(
        "clean",
        help="按三层漏斗规则（或 verify 生成的报告）裁剪子集静止帧，输出干净的 LeRobot v2.1 子集",
    )
    p_cln.add_argument("source", type=Path, help="源 v2.1 子集目录路径（只读）")
    p_cln.add_argument("-o", "--output", type=Path, required=True, help="输出的新 v2.1 子集目录路径")
    p_cln.add_argument("--format", choices=("v2.1",), default="v2.1", help="输出格式版本（当前固定 v2.1）")
    p_cln.add_argument("--exclude", type=Path, default=None, help="可选：整集剔除列表 JSON 文件路径")
    p_cln.add_argument("--from-report", type=Path, default=None, help="直接使用 verify 生成的 JSON 报告裁剪，不重复检测")
    p_cln.add_argument("--force", action="store_true", help="若输出目录已存在且为 LeRobot 数据集或空目录，删除后重新生成")
    _add_cleaning_override_args(p_cln)

    # 7. pipeline
    p_pip = subparsers.add_parser(
        "pipeline",
        help="一键全流程流水线：解压 (extract) -> 剔除深度 (remove-depth) -> 任务重命名 (rename-tasks) -> 清洗检测 (verify)",
    )
    p_pip.add_argument("--src", type=Path, default=Path("/mnt/dataset1/agibot_world_2026"), help="源归档根目录")
    p_pip.add_argument("--dst", type=Path, default=Path("/mnt/nas_platform/agibot_world_2026"), help="目标根目录")
    p_pip.add_argument("--skip-extract", action="store_true", help="跳过第一步解压（当数据已解压好时使用）")
    p_pip.add_argument("--skip-depth", action="store_true", help="跳过第二步深度剔除")
    p_pip.add_argument("--skip-rename", action="store_true", help="跳过第三步 task_<ID> 重命名")
    p_pip.add_argument("--with-verify", action="store_true", help="在前三步完成后继续运行第四步三层清洗检测")
    p_pip.add_argument(
        "--rename-mode",
        choices=("conflict-id", "always-id", "merge"),
        default="conflict-id",
        help="第三步任务重命名模式（默认：conflict-id）",
    )
    p_pip.add_argument("--no-spaces", action="store_true", help="第三步任务重命名将空格转为下划线 _")
    p_pip.add_argument("--apply", action="store_true", help="实际执行写入/改名/永久删深度（默认全流程只读预览）")
    _add_cleaning_override_args(p_pip)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    reporter = EventReporter(args.events)

    try:
        if args.command == "info":
            return run_info(args.target)

        if args.command == "extract":
            return run_extract(
                args.src,
                args.dst,
                categories=args.category,
                skip_depth_patch=args.skip_depth_patch,
                skip_depth=args.skip_depth,
                dry_run=args.dry_run,
                skip_mount_check=args.skip_mount_check,
                reporter=reporter,
            )

        if args.command == "remove-depth":
            if ((args.purge or args.skip_blocked) and not args.batch) or (args.batch and args.restore):
                parser.error("--purge 和 --skip-blocked 需要 --batch；--restore 只能指定单个子集")
            if args.confirm_permanent and not args.purge:
                parser.error("--confirm-permanent 只能和 --purge 一起使用")
            return run_remove_depth(
                args.root.resolve(),
                batch=args.batch,
                skip_blocked=args.skip_blocked,
                apply=args.apply,
                restore=args.restore,
                purge=args.purge,
                confirm_permanent=args.confirm_permanent,
                remove_backup_dir=args.remove_backup_dir,
                reporter=reporter,
            )

        if args.command == "rename-tasks":
            return run_rename_tasks(
                args.root,
                mode=args.mode,
                no_spaces=args.no_spaces,
                apply=args.apply,
                reporter=reporter,
            )

        if args.command == "verify":
            cfg = apply_cli_overrides(load_cleaning_config(args.config), args)
            return run_verify(
                args.target,
                cfg,
                verbosity=args.verbose,
                result_path=args.result,
                contact_sheet_dir=args.export_contact_sheets,
                max_episodes=args.max_episodes,
                reporter=reporter,
            )

        if args.command == "clean":
            cfg = apply_cli_overrides(load_cleaning_config(args.config), args)
            return run_clean(
                args.source,
                args.output,
                cfg,
                from_report=args.from_report,
                exclude_path=args.exclude,
                force=args.force,
                reporter=reporter,
            )

        if args.command == "pipeline":
            dst = args.dst.resolve()
            if not args.skip_extract:
                print("=== [阶段 1/4] 归档解压 ===", flush=True)
                rc = run_extract(
                    args.src,
                    dst,
                    skip_depth_patch=not args.skip_depth,
                    skip_depth=not args.skip_depth,
                    dry_run=not args.apply,
                    reporter=reporter,
                )
                if rc != 0:
                    return rc
            if not args.skip_depth:
                print("\n=== [阶段 2/4] 深度视频剔除与元数据同步 ===", flush=True)
                rc = run_remove_depth(
                    dst,
                    batch=True,
                    skip_blocked=True,
                    apply=args.apply,
                    reporter=reporter,
                )
                if rc not in (0, 2):
                    return rc
                if args.apply:
                    rc = run_remove_depth(
                        dst,
                        batch=True,
                        skip_blocked=True,
                        purge=True,
                        confirm_permanent=True,
                        remove_backup_dir=True,
                        reporter=reporter,
                    )
                    if rc not in (0, 2):
                        return rc
            if not args.skip_rename:
                print("\n=== [阶段 3/4] 按 tasks.jsonl 共有名重命名 task_<ID> ===", flush=True)
                rc = run_rename_tasks(
                    dst,
                    mode=args.rename_mode,
                    no_spaces=args.no_spaces,
                    apply=args.apply,
                    reporter=reporter,
                )
                if rc != 0:
                    return rc
            if args.with_verify:
                print("\n=== [阶段 4/4] 双模型共识三层漏斗清洗检测 ===", flush=True)
                cfg = apply_cli_overrides(load_cleaning_config(args.config), args)
                return run_verify(dst, cfg, verbosity=1, reporter=reporter)
            return 0

        parser.error(f"未知子命令：{args.command}")
        return 2
    except (*DEPTH_ERRORS, ToolError, KeyboardInterrupt) as exc:
        msg = str(exc) or "用户中断"
        print(f"已停止：{msg}", file=sys.stderr, flush=True)
        reporter.result(args.command, ok=False, exit_code=1, error=msg)
        return 1
