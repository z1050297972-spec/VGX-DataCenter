"""rdp-dl 命令行入口：inspect / download / verify / cmd。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shlex
import sys
from typing import Any, Sequence
from urllib.parse import urlsplit

from rdp_dl import __version__
from rdp_dl.downloader import DownloadOptions, run_download, verify_directory
from rdp_dl.fs_utils import format_bytes
from rdp_dl.http_client import HttpClient, RateLimiter
from rdp_dl.hub import (
    DEFAULT_ENDPOINT,
    FilterSpec,
    RepoType,
    detect_lerobot_metadata,
    filter_files,
    list_repo_files,
    parse_repo_input,
    probe_gated_file_access,
    resolve_revision,
    resolve_token,
)


def _add_common_repo_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "repo",
        help="仓库名 (org/repo) 或完整 Hugging Face / hf-mirror 链接",
    )
    parser.add_argument(
        "--type",
        dest="repo_type",
        choices=("dataset", "model"),
        default=None,
        help="仓库类型；传入完整链接时自动识别，传入 org/repo 时默认为 dataset",
    )
    parser.add_argument("--revision", default=None, help="分支、标签或 commit SHA（默认 main）")
    parser.add_argument(
        "--endpoint",
        default=DEFAULT_ENDPOINT,
        help=f"镜像或官方站地址（默认 {DEFAULT_ENDPOINT}，可用 HF_ENDPOINT 覆盖）",
    )
    parser.add_argument(
        "--proxy",
        default="none",
        help="代理策略：none（直连，默认，彻底规避 all_proxy/socks 干扰）、auto（跟随环境变量）或显式 http://host:port",
    )
    parser.add_argument(
        "--allow-official-redirect",
        action="store_true",
        help="允许镜像站将请求重定向回 huggingface.co（默认拦截以防误耗 VPN 流量）",
    )
    parser.add_argument(
        "--token-file",
        default=None,
        help="HF Token 文件路径（显式传入空文件如 /dev/null 时禁用 Token 且不回退；不填时依次查找 HF_TOKEN、平台状态目录与 ~/.cache/huggingface/token）",
    )
    parser.add_argument(
        "--no-token",
        action="store_true",
        help="强制匿名访问（禁用所有 HF Token，确保公开仓走镜像直连零 VPN）",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="单次网络读写超时秒数（默认 30）")


def _add_filter_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--subdir",
        action="extend",
        nargs="+",
        default=[],
        help="仅下载指定子目录（可重复或空格分隔，如 --subdir full 或 --subdir r1lite_tissue_box_replace）",
    )
    parser.add_argument(
        "--strip-subdir",
        action="store_true",
        help="仅选定单个 --subdir 时，剥离顶层子目录前缀直接落盘为标准单根结构",
    )
    parser.add_argument(
        "--include",
        action="extend",
        nargs="+",
        default=[],
        help="包含 glob 模式（可重复或空格分隔，如 --include 'meta/*'）",
    )
    parser.add_argument(
        "--exclude",
        action="extend",
        nargs="+",
        default=[],
        help="排除 glob 模式（可重复或空格分隔，优先于 --include）",
    )
    parser.add_argument("--exclude-video", action="store_true", help="跳过全部 videos/ 下的视频文件")
    parser.add_argument(
        "--exclude-camera",
        action="extend",
        nargs="+",
        default=[],
        help="跳过指定相机视频（可重复或空格分隔，兼容 v3.0 / v2.1 与子目录布局）",
    )


def _build_client(args: argparse.Namespace, *, limit_bytes_per_s: int = 0) -> HttpClient:
    endpoint_host = (urlsplit(args.endpoint).hostname or "").lower()
    is_mirror = endpoint_host not in ("huggingface.co", "") and not endpoint_host.endswith(".huggingface.co")
    return HttpClient(
        proxy_mode=args.proxy,
        timeout_s=args.timeout,
        block_official_redirect_from_mirror=is_mirror and not args.allow_official_redirect,
        mirror_host=endpoint_host,
        rate_limiter=RateLimiter(limit_bytes_per_s),
    )


def _resolve_inputs(args: argparse.Namespace) -> tuple[RepoType, str, str, FilterSpec]:
    parsed = parse_repo_input(args.repo, explicit_type=args.repo_type)
    revision = args.revision or parsed.url_revision or "main"
    subdirs = list(args.subdir or [])
    if not subdirs and parsed.url_subdir:
        subdirs.append(parsed.url_subdir)
        print(f"[info] 从链接识别子目录: {parsed.url_subdir}", flush=True)
    filters = FilterSpec(
        subdirs=tuple(subdirs),
        strip_subdir=bool(args.strip_subdir),
        include=tuple(args.include or []),
        exclude=tuple(args.exclude or []),
        exclude_video=bool(args.exclude_video),
        exclude_cameras=tuple(args.exclude_camera or []),
    )
    return parsed.repo_type, parsed.repo_id, revision, filters


def _common_subdir_hint(subdirs: tuple[str, ...]) -> str | None:
    cleaned = [s.strip("/") for s in subdirs if s.strip("/")]
    if not cleaned:
        return None
    if len(cleaned) == 1:
        return cleaned[0]
    split_parts = [s.split("/") for s in cleaned]
    common: list[str] = []
    for parts in zip(*split_parts):
        if len(set(parts)) == 1:
            common.append(parts[0])
        else:
            break
    return "/".join(common) if common else None


def _cmd_inspect(args: argparse.Namespace) -> int:
    repo_type, repo_id, revision_input, filters = _resolve_inputs(args)
    token = resolve_token(args.token_file, no_token=args.no_token)
    client = _build_client(args)
    rev = resolve_revision(
        client, args.endpoint, repo_type, repo_id, revision_input, token=token, allow_gated_without_token=True
    )
    is_public = (rev.gated is False) and (not rev.private)
    api_token = None if is_public else token
    subdir_hint = _common_subdir_hint(filters.subdirs)
    all_files = list_repo_files(
        client, args.endpoint, repo_type, repo_id, rev.commit, token=api_token, subdir_hint=subdir_hint, subdirs=filters.subdirs
    )
    selected = filter_files(all_files, filters)
    summaries, all_meta_paths = detect_lerobot_metadata(
        client, args.endpoint, repo_type, repo_id, rev.commit, selected or all_files, token=api_token
    )
    gated_check: dict[str, Any] | None = None
    if rev.gated not in (False, None, ""):
        gated_check = probe_gated_file_access(
            client,
            args.endpoint,
            repo_type,
            repo_id,
            rev.commit,
            selected or all_files,
            token=token,
            gated=rev.gated,
        )
    total_bytes = sum(f.size_bytes for f in selected)
    lfs_count = sum(1 for f in selected if f.lfs_sha256 is not None)

    result: dict[str, Any] = {
        "repo_type": repo_type,
        "repo_id": repo_id,
        "revision": revision_input,
        "commit": rev.commit,
        "gated": rev.gated,
        "private": rev.private,
        "gated_access_check": gated_check,
        "endpoint": args.endpoint,
        "total_repo_files": len(all_files),
        "selected_files": len(selected),
        "selected_lfs_files": lfs_count,
        "selected_git_files": len(selected) - lfs_count,
        "selected_bytes": total_bytes,
        "selected_human": format_bytes(total_bytes),
        "lerobot_meta_paths": all_meta_paths,
        "lerobot_summaries": [
            {
                "meta_rel_path": m.meta_rel_path,
                "codebase_version": m.codebase_version,
                "robot_type": m.robot_type,
                "episodes": m.episodes,
                "frames": m.frames,
                "fps": m.fps,
                "cameras": list(m.cameras),
            }
            for m in summaries
        ],
    }

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print(f"仓库: {repo_type}:{repo_id}")
    print(f"版本: {revision_input} -> {rev.commit} (gated={rev.gated}, private={rev.private})")
    if gated_check is not None:
        tag = "PASS" if gated_check.get("ok") else "DENIED"
        print(f"授权预检: [{tag}] {gated_check.get('hint')}")
    print(f"镜像: {args.endpoint} (proxy={args.proxy})")
    print(
        f"文件: 已选 {len(selected)} / 树内共 {len(all_files)} "
        f"(LFS {lfs_count}, Git小文件 {len(selected) - lfs_count})"
    )
    print(f"体积: {format_bytes(total_bytes)} ({total_bytes:,} B)")
    if summaries:
        for m in summaries:
            print(
                f"LeRobot [{m.meta_rel_path}]: {m.codebase_version} | robot={m.robot_type or '未知'} "
                f"| {m.episodes} ep / {m.frames} frames @ {m.fps:g} FPS"
            )
            if m.cameras:
                print(f"  相机: {', '.join(m.cameras)}")
        if len(all_meta_paths) > len(summaries):
            print(f"  (共发现 {len(all_meta_paths)} 个子数据集 meta/info.json，可用 --subdir 精准单下)")
    elif repo_type == "dataset":
        print("LeRobot: 未在当前范围内发现 meta/info.json（非标准 LeRobot 或归档包，仍可直接下载）")
    return 0


def _cmd_download(args: argparse.Namespace) -> int:
    repo_type, repo_id, revision_input, filters = _resolve_inputs(args)
    token = resolve_token(args.token_file, no_token=args.no_token)
    limit_bps = int(max(0.0, args.limit_rate_mb) * 1024 * 1024)
    client = _build_client(args, limit_bytes_per_s=limit_bps)

    rev = resolve_revision(client, args.endpoint, repo_type, repo_id, revision_input, token=token)
    is_public = (rev.gated is False) and (not rev.private)
    api_token = None if is_public else token
    subdir_hint = _common_subdir_hint(filters.subdirs)
    all_files = list_repo_files(
        client, args.endpoint, repo_type, repo_id, rev.commit, token=api_token, subdir_hint=subdir_hint, subdirs=filters.subdirs
    )
    selected = filter_files(all_files, filters)
    if not selected:
        print("[error] 筛选后文件列表为空，请检查 --subdir / --include / --exclude 条件", file=sys.stderr)
        return 2

    summaries, _ = detect_lerobot_metadata(
        client, args.endpoint, repo_type, repo_id, rev.commit, selected, token=api_token, max_probe=1
    )

    if args.output:
        out_dir = Path(args.output).expanduser().resolve()
    else:
        safe_name = repo_id.split("/")[-1]
        if len(filters.subdirs) == 1 and filters.strip_subdir:
            safe_name = filters.subdirs[0].strip("/").split("/")[-1]
        out_dir = (Path.cwd() / safe_name).resolve()

    summary = run_download(
        client,
        selected,
        DownloadOptions(
            endpoint=args.endpoint,
            repo_type=repo_type,
            repo_id=repo_id,
            revision_input=revision_input,
            revision=rev,
            output_dir=out_dir,
            filters=filters,
            workers=args.workers,
            max_tries=args.max_tries,
            token=api_token,
            fallback_token=None if args.no_token else token,
            progress_interval_s=args.progress_interval,
        ),
        meta_summaries=summaries,
    )
    if summary.interrupted:
        return 130
    return 0 if not summary.failed_files else 1


def _cmd_verify(args: argparse.Namespace) -> int:
    target = Path(args.directory).expanduser().resolve()
    ok, report = verify_directory(target, check_hash=args.hash)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if "error" in report:
            print(f"[FAIL] {report['error']}", file=sys.stderr)
        else:
            tag = "OK" if ok else "FAIL"
            print(
                f"[{tag}] {report['repo_type']}:{report['repo_id']}@{str(report['commit'])[:12]} "
                f"| 通过 {report['checked_files']}/{report['expected_files']} "
                f"| {format_bytes(report['total_bytes'])} | hash_checked={report['hash_checked']}"
            )
            for item in report["missing"][:10]:
                print(f"  - 缺失: {item}", file=sys.stderr)
            for item, reason in report["mismatched"][:10]:
                print(f"  - 异常: {item} ({reason})", file=sys.stderr)
    return 0 if ok else 1


def _cmd_generate(args: argparse.Namespace) -> int:
    repo_type, repo_id, revision, filters = _resolve_inputs(args)
    parts = ["rdp-dl", "download", repo_id, "--type", repo_type]
    if revision != "main":
        parts.extend(["--revision", revision])
    if args.output:
        parts.extend(["-o", args.output])
    if args.endpoint != DEFAULT_ENDPOINT:
        parts.extend(["--endpoint", args.endpoint])
    if args.proxy != "none":
        parts.extend(["--proxy", args.proxy])
    if args.no_token:
        parts.append("--no-token")
    for sub in filters.subdirs:
        parts.extend(["--subdir", sub])
    if filters.strip_subdir:
        parts.append("--strip-subdir")
    for pat in filters.include:
        parts.extend(["--include", pat])
    for pat in filters.exclude:
        parts.extend(["--exclude", pat])
    if filters.exclude_video:
        parts.append("--exclude-video")
    for cam in filters.exclude_cameras:
        parts.extend(["--exclude-camera", cam])
    if args.workers != 8:
        parts.extend(["--workers", str(args.workers)])
    if args.limit_rate_mb > 0:
        parts.extend(["--limit-rate", f"{args.limit_rate_mb:g}"])

    cmd_str = shlex.join(parts)
    if args.systemd:
        unit_name = f"rdp-dl-{repo_id.replace('/', '-').lower()}"
        print(f"systemd-run --user --unit={shlex.quote(unit_name)} --collect {cmd_str}")
    else:
        print(cmd_str)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rdp-dl",
        description="面向机器人开源数据集与模型权重的独立终端下载工具（支持断点续传、流式校验、多子目录与相机筛选）",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_inspect = sub.add_parser("inspect", help="只读探测仓库版本、文件数、体积与 LeRobot 相机/元信息")
    _add_common_repo_args(p_inspect)
    _add_filter_args(p_inspect)
    p_inspect.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_inspect.set_defaults(func=_cmd_inspect)

    p_dl = sub.add_parser("download", help="并发断点续传下载并校验，成功后生成 .download_receipt.json")
    _add_common_repo_args(p_dl)
    _add_filter_args(p_dl)
    p_dl.add_argument("-o", "--output", default=None, help="目标落盘目录（默认当前目录下 <仓库名>）")
    p_dl.add_argument("-j", "--workers", type=int, default=8, help="并发下载文件数（1-32，默认 8）")
    p_dl.add_argument("--max-tries", type=int, default=6, help="单文件最大重试次数（默认 6）")
    p_dl.add_argument(
        "--limit-rate",
        dest="limit_rate_mb",
        type=float,
        default=0.0,
        help="全局限速（MiB/s，0 表示不限速）",
    )
    p_dl.add_argument(
        "--progress-interval",
        type=float,
        default=2.0,
        help="进度打印间隔秒数（默认 2.0）",
    )
    p_dl.set_defaults(func=_cmd_download)

    p_verify = sub.add_parser("verify", help="根据 .download_receipt.json 离线核验已下载目录完整性")
    p_verify.add_argument("directory", help="已下载的数据集或模型目录")
    p_verify.add_argument("--hash", action="store_true", help="复算全部文件的 SHA-256 / Git SHA-1")
    p_verify.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_verify.set_defaults(func=_cmd_verify)

    p_cmd = sub.add_parser("cmd", help="生成可直接复制运行的终端下载命令")
    _add_common_repo_args(p_cmd)
    _add_filter_args(p_cmd)
    p_cmd.add_argument("-o", "--output", default=None, help="目标落盘目录")
    p_cmd.add_argument("-j", "--workers", type=int, default=8, help="并发数")
    p_cmd.add_argument("--limit-rate", dest="limit_rate_mb", type=float, default=0.0, help="限速 MiB/s")
    p_cmd.add_argument("--systemd", action="store_true", help="包装为 systemd-run --user 后台命令")
    p_cmd.set_defaults(func=_cmd_generate)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\n[interrupted] 已中断，重新执行相同命令即可续传。", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
