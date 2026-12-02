"""命令行入口：python -m agibot2lerobot <子命令> ...

子命令：
  inspect   查看每个任务的现状（解压了多少、RGB 是否齐全、能转多少）
  preview   清洗预览：逐集体检 + 数值检查（只读，给数据中心出报告用）
  extract   解压所选任务的归档（默认只提取 RGB 视频，跳过深度图）
  convert   原生格式 → LeRobot v2.1（默认）或 v3.0
  verify    校验产物（结构、与原生数据比对、LeRobot 加载）
  publish   复制到目标位置（如 NAS）并校验
  run       一条龙：按任务依次 解压 → 转换 → 校验 → 发布 → 清理

给数据中心调用的入口（输入是一个任务目录或若干 episode 目录，参数来自配置文件）：
  preview --task-dir <raw>/observations/<任务> --rules 规则.toml
  check-episodes   -c 配置.toml <episode 目录>...
  convert-episodes -c 配置.toml -o 产物目录 [--format v2.1|v3.0] <episode 目录>...
退出码：0 成功；1 失败；2 参数错误。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from . import __version__, fsio
from .layout import Layout
from .report import Reporter, ToolError


def _add_source(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--raw-root", required=True, help="AgiBot World 数据集根目录（含 task_info/、observations/、proprio_stats/）")
    parser.add_argument("--extracted-root", help="解压后的数据放哪里；默认就在 --raw-root 里")
    parser.add_argument("--task-id", nargs="+", required=True, metavar="ID", help="一个或多个任务 ID，或 all")
    parser.add_argument("--index-cache", help="共用本体感知归档的索引缓存目录；默认 <extracted-root>/.agibot2lerobot/tar_index")
    parser.add_argument("--no-archive-proprio", action="store_true",
                        help="本体感知只用解压出来的文件，不直接读共用归档")


def _add_convert_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--output-root", help="本地输出目录；数据集默认按 task_name（重名任务自动带 __task_<ID>）命名")
    parser.add_argument("--work-root", help="暂存目录；默认 <output-root>/.agibot2lerobot_work（同盘可免一次复制）")
    parser.add_argument("-c", "--config", help="机器人映射配置 TOML；默认按任务自动选择 configs/agibot_g1.toml 或 agibot_g1_dexhand.toml(475)")
    # 下面几项不给时取配置 [output] 段的值
    parser.add_argument("--format", choices=["v2.1", "v3.0"], default=None,
                        help="输出 LeRobot 版本：默认 v2.1（也可设 v3.0）")
    parser.add_argument("--naming-mode", choices=["conflict-id", "always-id", "plain"], default=None,
                        help="目录命名策略：conflict-id（默认，对齐 2026，唯一任务只用 task_name，重名任务加 __task_<ID>）、"
                             "always-id（全部带 __task_<ID>）、plain（全部只用 task_name）")
    subtask_group = parser.add_mutually_exclusive_group()
    subtask_group.add_argument("--with-subtask-index", dest="with_subtask_index", action="store_true", default=None,
                               help="保留 task_index 指向整集任务描述，同时新增 subtask_index 列与 meta/subtasks.jsonl（默认开启）")
    subtask_group.add_argument("--no-subtask-index", dest="with_subtask_index", action="store_false",
                               help="不写入 subtask_index 列与 meta/subtasks.jsonl")
    trim_group = parser.add_mutually_exclusive_group()
    trim_group.add_argument("--trim-scope", choices=["none", "head-tail", "all"], default=None,
                            help="三层静止帧裁剪范围（对齐 agibot_world_2026 共识）：默认 head-tail（只裁首尾）、all（含段中）、none（关闭）")
    trim_group.add_argument("--no-trim", dest="trim_scope", action="store_const", const="none",
                            help="关闭静止帧裁剪（等价于 --trim-scope none）")
    parser.add_argument("--long-static-s", type=float, default=None,
                        help="第一/二层连续静止最短候选时长（秒，默认 3.0）")
    parser.add_argument("--min-delete-s", type=float, default=None,
                        help="第三层扣除安全缓冲后的净删除最短时长（秒，默认 3.0）")
    parser.add_argument("--buffer-frames", type=int, default=None,
                        help="动作/交互侧安全缓冲帧数（默认 15 帧 = 0.5s @ 30fps）")
    parser.add_argument("--visual-global-threshold", type=float, default=None,
                        help="第二层三路工作区相机全局平均像素差阈值（0~255，默认 2.0）")
    parser.add_argument("--visual-patch-threshold", type=float, default=None,
                        help="第二层 8×8 局部网格最大块平均像素差阈值（0~255，默认 6.0）")
    parser.add_argument("--visual-confirm-steps", type=int, default=None,
                        help="第二层视觉运动连续确认步数，抗单步闪烁（默认 2）")
    parser.add_argument("--workers", type=int, help="并行进程数")
    parser.add_argument("--stats-frames", type=int, help="每集抽多少帧算图像统计")
    depth_group = parser.add_mutually_exclusive_group()
    depth_group.add_argument("--skip-depth", dest="skip_depth", action="store_true", default=None,
                             help="不转深度图，只保留 RGB 视频（默认开启）")
    depth_group.add_argument("--with-depth", dest="skip_depth", action="store_false",
                             help="同时转换并保留深度图")
    parser.add_argument("--data-file-size-in-mb", type=int, help="v3.0 数据分片大小上限（MB）")
    parser.add_argument("--video-file-size-in-mb", type=int, help="v3.0 视频分片大小上限（MB）")
    parser.add_argument("--max-episodes", type=int, help="每个任务只转前 N 集（试跑用）")


def _options(args, task_id: str | None = None):
    from . import robot
    from .convert import options_from_config

    episodes = None
    if getattr(args, "episodes_file", None):
        listed = fsio.read_json(args.episodes_file)
        if not isinstance(listed, list) or not listed or not all(isinstance(e, (str, int)) for e in listed):
            raise ToolError("--episodes-file 必须是非空的 JSON 数组，元素是 episode ID")
        episodes = tuple(str(e) for e in listed)
        if len(set(episodes)) != len(episodes):
            raise ToolError("--episodes-file 里有重复的 episode ID")
    return options_from_config(
        robot.load(args.config, task_id=task_id),
        output_format=getattr(args, "format", None),
        naming_mode=getattr(args, "naming_mode", None),
        with_subtask_index=getattr(args, "with_subtask_index", None),
        trim_scope=getattr(args, "trim_scope", None),
        long_static_s=getattr(args, "long_static_s", None),
        min_delete_s=getattr(args, "min_delete_s", None),
        buffer_frames=getattr(args, "buffer_frames", None),
        visual_global_threshold=getattr(args, "visual_global_threshold", None),
        visual_patch_threshold=getattr(args, "visual_patch_threshold", None),
        visual_confirm_steps=getattr(args, "visual_confirm_steps", None),
        skip_depth=args.skip_depth,
        stats_frames=args.stats_frames,
        data_file_mb=args.data_file_size_in_mb,
        video_file_mb=args.video_file_size_in_mb,
        workers=args.workers,
        max_episodes=args.max_episodes,
        episodes=episodes,
    )


def _task_from_dir(path: str) -> tuple[Path, str]:
    """<raw>/observations/<任务> → (raw, 任务)。不解析符号链接，按给出的路径算。"""
    folder = Path(os.path.abspath(path))
    if folder.parent.name != "observations" or not folder.name.isdigit():
        raise ToolError(f"不是 <数据集根>/observations/<任务ID> 形式的目录：{path}")
    return folder.parent.parent, folder.name


def _episodes_from_dirs(paths: list[str]) -> tuple[Path, str, tuple[str, ...]]:
    """若干 <raw>/observations/<任务>/<episode> → (raw, 任务, episode 列表)，必须同一任务、不重复。"""
    if not paths:
        raise ToolError("至少要给一个 episode 目录")
    found = []
    for path in paths:
        folder = Path(os.path.abspath(path))
        if not folder.name.isdigit():
            raise ToolError(f"不是 episode 目录（目录名应为数字）：{path}")
        found.append((*_task_from_dir(str(folder.parent)), folder.name))
    roots = {(raw_root, task_id) for raw_root, task_id, _ in found}
    if len(roots) != 1:
        raise ToolError("所有 episode 目录必须属于同一个任务")
    episodes = tuple(episode for _, _, episode in found)
    if len(set(episodes)) != len(episodes):
        raise ToolError("episode 目录有重复")
    raw_root, task_id = roots.pop()
    return raw_root, task_id, episodes


def _add_platform_inputs(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-c", "--config", required=True, help="机器人映射配置 TOML（见 configs/agibot_g1.toml）")
    parser.add_argument("--index-cache", help="共用本体感知归档的索引缓存目录（要可写）")
    parser.add_argument("episode_dirs", nargs="+", metavar="EPISODE_DIR",
                        help="<数据集根>/observations/<任务>/<episode>，同一任务，按给出的顺序无关（产物按 ID 升序）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agibot2lerobot", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--events", metavar="文件", help="把进度和结果事件按行写成 JSON；写 - 表示标准输出")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("inspect", help="查看每个任务的现状")
    _add_source(p)
    p.add_argument("--read-archives", action="store_true",
                   help="也统计共用归档里的本体感知（第一次要扫一遍几十 GB 的包头）")

    p = sub.add_parser("preview", help="清洗预览：逐集体检 + 数值检查（只读）")
    p.add_argument("--task-dir", help="<数据集根>/observations/<任务>；给了就不用 --raw-root / --task-id")
    p.add_argument("--raw-root")
    p.add_argument("--extracted-root")
    p.add_argument("--task-id", nargs="+", metavar="ID")
    p.add_argument("--index-cache", help="共用本体感知归档的索引缓存目录")
    p.add_argument("--no-archive-proprio", action="store_true")
    p.add_argument("--rules", required=True, help="清洗规则 TOML（阈值由调用方给，见 README）")
    p.add_argument("-c", "--config", help="机器人映射配置 TOML；默认工具自带的 configs/agibot_g1.toml")
    p.add_argument("--workers", type=int)
    p.add_argument("--result", help="把预览结果（JSON）写到这个文件；给了就不再放进 result 事件（结果可能有几 MB）")

    p = sub.add_parser("extract", help="解压所选任务的归档")
    _add_source(p)
    p.add_argument("--component", nargs="+", choices=["observations", "proprio_stats"],
                   default=["observations"],
                   help="要解压的组件；默认只解压 observations（proprio_stats 可直接按偏移从归档读取）")
    ext_depth = p.add_mutually_exclusive_group()
    ext_depth.add_argument("--skip-depth", dest="skip_depth", action="store_true", default=True,
                           help="只从观测归档提取 RGB 视频，跳过 depth/*.png（默认开启）")
    ext_depth.add_argument("--with-depth", dest="skip_depth", action="store_false",
                           help="同时解压 depth/*.png")
    p.add_argument("--dry-run", action="store_true", help="只列计划和空间，不写文件")
    p.add_argument("--overwrite", action="store_true", help="已存在的文件也重新解压")

    p = sub.add_parser("convert", help="原生格式 → LeRobot v2.1（默认）或 v3.0")
    _add_source(p)
    _add_convert_options(p)
    p.add_argument("--dataset-dir", help="产物的确切目录（只能配一个任务；目录不能已存在）。给了就不用 --output-root")
    p.add_argument("--episodes-file", help="JSON 数组：只转这些 episode；其中任何一集不能转就整体失败")

    p = sub.add_parser("check-episodes", help="（给数据中心）转换前快速核对 episode 目录")
    _add_platform_inputs(p)

    p = sub.add_parser("convert-episodes", help="（给数据中心）只转给定的 episode，任何一集不能转就整体失败")
    _add_platform_inputs(p)
    p.add_argument("-o", "--output", required=True, help="产物目录（不能已存在）")
    p.add_argument("--format", choices=["v2.1", "v3.0"], default="v2.1", help="输出版本：默认 v2.1（也支持 v3.0）")

    p = sub.add_parser("verify", help="校验产物")
    p.add_argument("--dataset", required=True, help="LeRobot v2.1 或 v3.0 数据集目录")
    p.add_argument("--raw-root", help="给了就抽样与原生数据逐值比对")
    p.add_argument("--extracted-root")
    p.add_argument("--index-cache", help="同 convert：共用本体感知归档的索引缓存目录")
    p.add_argument("--episodes", type=int, default=3, help="除首尾两集外再随机抽几集比对")
    p.add_argument("--no-load", action="store_true", help="不做 LeRobot 加载检查")

    p = sub.add_parser("publish", help="复制到目标位置并校验")
    p.add_argument("--dataset", required=True)
    p.add_argument("--publish-root", required=True, help="目标目录，例如 NAS 挂载点下的目录")
    p.add_argument("--no-verify-hash", action="store_true", help="只核对文件大小，不读回校验内容")

    p = sub.add_parser("run", help="解压 → 转换 → 校验 → 发布 → 清理，逐个任务做")
    _add_source(p)
    _add_convert_options(p)
    p.add_argument("--no-extract", action="store_true", help="不解压，只用已经解压好的数据")
    p.add_argument("--extract-proprio", action="store_true",
                   help="除观测归档外，也把 proprio_stats/*.tar 解压到磁盘（默认直接按偏移读取不解压）")
    p.add_argument("--publish-root", help="发布目标（如 NAS 目录）；不给就只留在 --output-root")
    p.add_argument("--no-verify-hash", action="store_true")
    p.add_argument("--remove-local-after-publish", action="store_true", help="发布并校验成功后删除本地产物")
    p.add_argument("--cleanup-extracted", action="store_true",
                   help="任务完成后删除本工具为它解压出的观测目录（归档还在时才删）")
    p.add_argument("--stop-on-error", action="store_true", help="某个任务失败就停；默认记下失败继续做下一个")

    p = sub.add_parser("stream", help="逐 episode 本地解压转换 → 实时上传 NAS → 立即释放本地空间（LeRobot v2.1）")
    _add_source(p)
    _add_convert_options(p)
    p.add_argument("--publish-root", required=True, help="NAS 最终输出根目录（需已存在且已挂载）")
    p.add_argument("--no-verify-hash", action="store_true", help="上传后只核对文件大小，不读回校验 SHA-256")
    p.add_argument("--stop-on-error", action="store_true", help="某个任务失败就停；默认记下失败继续做下一个")
    return parser


def _check_batch_naming_collisions(layout: Layout, tasks: list[str], naming_mode: str | None) -> None:
    """当批量转换多个任务时，提前检查输出目录名是否会撞名（例如 plain 模式下选中了同名任务）。"""
    if len(tasks) <= 1:
        return
    mode = naming_mode or "conflict-id"
    seen: dict[str, str] = {}
    for tid in tasks:
        name = layout.dataset_name(tid, naming_mode=mode)
        if name in seen:
            raise ToolError(
                f"任务 {seen[name]} 和 {tid} 在 --naming-mode {mode} 下输出目录同名（{name}），"
                "请改用 --naming-mode conflict-id 或 always-id。"
            )
        seen[name] = tid


def _run_pipeline(args, layout: Layout, tasks: list[str], reporter: Reporter) -> list[dict]:
    from . import convert, extract, publish, verify

    _check_batch_naming_collisions(layout, tasks, getattr(args, "naming_mode", None))
    output_root = Path(args.output_root)
    output_root.mkdir(parents=True, exist_ok=True)
    components = ["observations", "proprio_stats"] if getattr(args, "extract_proprio", False) else ["observations"]
    results = []
    for number, task_id in enumerate(tasks, 1):
        reporter.log(f"===== 任务 {task_id}（{number}/{len(tasks)}）=====")
        result = {"task_id": task_id, "status": "failed"}
        try:
            options = _options(args, task_id=task_id)
            published = None
            if args.publish_root:
                name = layout.dataset_name(task_id, naming_mode=options.naming_mode)
                if (Path(args.publish_root) / name / "meta/info.json").is_file():
                    published = Path(args.publish_root) / name
            if published is not None:
                reporter.log(f"任务 {task_id} 已经发布在 {published}，跳过。")
                result.update(status="already_published", dataset=str(published))
            else:
                if not args.no_extract:
                    extract.run(layout, [task_id], components, reporter, skip_depth=options.skip_depth)
                converted = convert.convert_task(layout, task_id, output_root, options, reporter,
                                                 Path(args.work_root) if args.work_root else None)
                result.update(converted)
                report = verify.run(converted["dataset"], layout, reporter)
                result["verify"] = report
                if not report["ok"]:
                    raise ToolError(f"任务 {task_id} 校验没通过，产物留在 {converted['dataset']}，没有发布。")
                if args.publish_root:
                    result["publish"] = publish.publish(converted["dataset"], args.publish_root, reporter,
                                                        verify_hash=not args.no_verify_hash)
                    if args.remove_local_after_publish:
                        shutil.rmtree(converted["dataset"])
                        reporter.log(f"已删除本地产物 {converted['dataset']}")
                result["status"] = "ok"
            if args.cleanup_extracted:
                extract.cleanup(layout, task_id, reporter)
        except ToolError as error:
            result["error"] = str(error)
            reporter.log(f"任务 {task_id} 失败：{error}")
            if args.stop_on_error:
                results.append(result)
                break
        results.append(result)
        reporter.event("task_done", **{k: v for k, v in result.items() if k != "verify"})
    ok = sum(r["status"] in ("ok", "already_published") for r in results)
    reporter.log(f"===== 完成：{ok}/{len(tasks)} 个任务成功 =====")
    for r in results:
        skipped = len(r.get("skipped", []))
        reporter.log(f"  任务 {r['task_id']}：{r['status']}"
                     + (f"，{r['episodes']} 集" if "episodes" in r else "")
                     + (f"，跳过 {skipped} 集" if skipped else "")
                     + (f"，{r['error']}" if "error" in r else ""))
    return results


def _run_stream(args, layout: Layout, tasks: list[str], reporter: Reporter) -> list[dict]:
    from . import stream

    _check_batch_naming_collisions(layout, tasks, getattr(args, "naming_mode", None))
    publish_root = Path(args.publish_root)
    if not fsio.retry_nfs(lambda: publish_root.is_dir()):
        raise ToolError(f"NAS 输出目录不存在：{publish_root}。请先创建该目录并确认 NAS 已挂载。")
    work_root = (
        Path(args.work_root) if args.work_root
        else Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "agibot2lerobot" / "stream_work"
    )
    work_root.mkdir(parents=True, exist_ok=True)
    # 若未显式指定 --index-cache，则把共用 proprio_stats.tar 索引放在本地 work_root，避免写入源盘或 NAS
    if layout.index_cache is None:
        layout = Layout(layout.raw_root, layout.extracted_root, work_root.resolve() / "tar_index", layout.read_archives)

    results = []
    for number, task_id in enumerate(tasks, 1):
        reporter.log(f"===== 流式任务 {task_id}（{number}/{len(tasks)}）=====")
        result = {"task_id": task_id, "status": "failed"}
        try:
            options = _options(args, task_id=task_id)
            result = stream.stream_task(
                layout=layout,
                task_id=task_id,
                publish_root=publish_root,
                options=options,
                reporter=reporter,
                work_root=work_root,
                verify_hash=not args.no_verify_hash,
            )
        except (ToolError, OSError) as error:
            result["error"] = str(error)
            reporter.log(f"任务 {task_id} 失败（已保留 NAS 与本地断点，重跑可续跑）：{error}")
            if args.stop_on_error:
                results.append(result)
                break
        results.append(result)
        reporter.event("task_done", **result)
    ok = sum(r["status"] in ("ok", "already_published") for r in results)
    reporter.log(f"===== 流式完成：{ok}/{len(tasks)} 个任务成功 =====")
    for r in results:
        skipped = len(r.get("skipped", []))
        reporter.log(
            f"  任务 {r['task_id']}：{r['status']}"
            + (f"，{r['episodes']} 集" if "episodes" in r else "")
            + (f"，跳过 {skipped} 集" if skipped else "")
            + (f"，{r['error']}" if "error" in r else "")
        )
    return results


def _platform_command(args, reporter: Reporter) -> dict:
    from . import convert, robot

    raw_root, task_id, episodes = _episodes_from_dirs(args.episode_dirs)
    fmt = getattr(args, "format", "v2.1")
    if fmt not in ("v2.1", "v3.0"):
        raise ToolError(f"只支持输出 v2.1 或 v3.0，收到 {fmt}")
    options = convert.options_from_config(robot.load(args.config, task_id=task_id),
                                          output_format=fmt, episodes=episodes)
    layout = Layout.create(raw_root, None, args.index_cache, True)
    if task_id not in layout.task_ids():
        raise ToolError(f"task_info/ 里没有任务 {task_id}")
    if args.command == "check-episodes":
        info = {str(entry["episode_id"]) for entry in layout.task_info(task_id)}
        observed = layout.observation_episode_ids(task_id)
        proprio = layout.proprio_episode_ids(task_id, reporter)
        problems = []
        for episode_id in episodes:
            reasons = [text for missing, text in ((episode_id not in info, "task_info 里没有这一集"),
                                                  (episode_id not in observed, "没有观测目录"),
                                                  (episode_id not in proprio, "没有本体感知文件")) if missing]
            if reasons:
                problems.append(f"{episode_id}：{'；'.join(reasons)}")
        if problems:
            raise ToolError(f"{len(problems)} 集不能转，例如 " + "；".join(problems[:3]))
        reporter.log(f"任务 {task_id}：{len(episodes)} 集的输入齐全。")
        return {"task_id": task_id, "episodes": len(episodes)}
    output = Path(args.output)
    if output.exists():
        raise ToolError(f"产物目录已存在：{output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    return convert.convert_task(layout, task_id, None, options, reporter, None, output)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    reporter = Reporter(args.events)
    try:
        if args.command == "verify":
            from . import verify

            layout = Layout.create(args.raw_root, args.extracted_root, args.index_cache) if args.raw_root else None
            result = verify.run(args.dataset, layout, reporter, args.episodes, load=not args.no_load)
            ok = result["ok"]
        elif args.command == "publish":
            from . import publish

            result = publish.publish(args.dataset, args.publish_root, reporter, verify_hash=not args.no_verify_hash)
            ok = True
        elif args.command in ("check-episodes", "convert-episodes"):
            result = _platform_command(args, reporter)
            ok = True
        else:
            if args.command == "preview":
                if args.task_dir:
                    if args.raw_root or args.task_id:
                        raise ToolError("--task-dir 和 --raw-root / --task-id 只能二选一")
                    raw_root, task_id = _task_from_dir(args.task_dir)
                    args.raw_root, args.task_id = str(raw_root), [task_id]
                elif not (args.raw_root and args.task_id):
                    raise ToolError("preview 要给 --task-dir，或者 --raw-root 加 --task-id")
            read_archives = not args.no_archive_proprio and (args.command != "inspect" or args.read_archives)
            layout = Layout.create(args.raw_root, args.extracted_root, args.index_cache, read_archives)
            tasks = layout.resolve_tasks(args.task_id)
            if args.command in ("preview",) or getattr(args, "dataset_dir", None):
                if len(tasks) != 1:
                    raise ToolError(f"{args.command} 的这种用法一次只能给一个任务")
            if args.command not in ("inspect", "preview", "extract", "stream") and not args.output_root \
                    and not getattr(args, "dataset_dir", None):
                raise ToolError("要给 --output-root（或 convert 的 --dataset-dir）")
            if args.command == "inspect":
                from . import survey

                result, ok = survey.inspect(layout, tasks, reporter), True
            elif args.command == "preview":
                import tomllib

                from . import preview

                try:
                    rules = tomllib.loads(fsio.read_bytes(args.rules).decode("utf-8"))
                except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
                    raise ToolError(f"读不了清洗规则 {args.rules}：{error}") from error
                from . import robot
                from .convert import options_from_config

                options = options_from_config(robot.load(args.config, task_id=tasks[0]), workers=args.workers)
                result = preview.preview_task(layout, tasks[0], rules, options.robot, options.workers, reporter)
                ok = True
                if args.result:
                    if Path(args.result).exists():
                        raise ToolError(f"--result 已存在：{args.result}")
                    fsio.write_json(args.result, result, indent=None)
                    result = {"task_id": result["task_id"], "episodes": len(result["episodes"]),
                              "result_file": str(args.result)}
            elif args.command == "extract":
                from . import extract

                result = extract.run(layout, tasks, args.component, reporter, args.dry_run, args.overwrite,
                                     skip_depth=args.skip_depth)
                ok = True
            elif args.command == "convert":
                from . import convert

                if getattr(args, "episodes_file", None) and len(tasks) != 1:
                    raise ToolError("--episodes-file 一次只能配一个任务")
                if not args.dataset_dir:
                    _check_batch_naming_collisions(layout, tasks, getattr(args, "naming_mode", None))
                if args.dataset_dir:
                    if Path(args.dataset_dir).exists():
                        raise ToolError(f"--dataset-dir 已存在：{args.dataset_dir}")
                    Path(args.dataset_dir).parent.mkdir(parents=True, exist_ok=True)
                else:
                    Path(args.output_root).mkdir(parents=True, exist_ok=True)
                result = [convert.convert_task(layout, task_id, Path(args.output_root) if args.output_root else None,
                                               _options(args, task_id=task_id), reporter,
                                               Path(args.work_root) if args.work_root else None,
                                               Path(args.dataset_dir) if args.dataset_dir else None)
                          for task_id in tasks]
                ok = True
            elif args.command == "stream":
                result = _run_stream(args, layout, tasks, reporter)
                ok = all(r["status"] in ("ok", "already_published") for r in result)
            else:
                result = _run_pipeline(args, layout, tasks, reporter)
                ok = all(r["status"] in ("ok", "already_published") for r in result)
        reporter.event("result", command=args.command, ok=ok, result=result)
        return 0 if ok else 1
    except ToolError as error:
        reporter.log(f"错误：{error}")
        reporter.event("result", command=args.command, ok=False, error=str(error))
        return 1
    except KeyboardInterrupt:
        reporter.log("已中断。重跑同一条命令会从做完的地方继续。")
        return 1


if __name__ == "__main__":
    sys.exit(main())
