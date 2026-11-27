"""连接托管 Pika 合约与持久化清洗报告；不读取原生数据或操作暂存。"""

import hashlib
import json
import re
from dataclasses import asdict
from pathlib import Path

from rdp.infra.config import ToolsConfig
from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import DefectError, InputError
from rdp.jobs.cleaning.models import CleaningReport, CleaningSummary, EpisodeReport, FileReport
from rdp.jobs.pika import PikaEpisodeSnapshot, PikaPreviewSnapshot, PikaSource, PikaTool
from rdp.tools.pika_managed._io import open_regular
from rdp.tools.pika_managed._spec import FPS, MAX_EPISODES
from rdp.tools.registry import RegisteredTool


def load_tool(registered: RegisteredTool, settings: ToolsConfig, model: str) -> PikaTool:
    """只使用通过执行期登记校验的启动器、脚本和型号配置。"""
    manifest, launcher = registered.manifest, registered.program_path
    if manifest is None or launcher is None or registered.status != "可用":
        raise DefectError()
    program, templates = manifest.program, manifest.command
    if program.tree is None or program.tree_sha256 is None or templates.preview is None:
        raise DefectError()
    configuration = next(
        (item for item in registered.configurations if item.robot_model == model), None
    )
    if configuration is None:
        raise InputError(invalid_field("robot_model", "已登记的 Pika YAML").diagnostics)
    tree = settings.library_root / manifest.tool.directory / program.tree
    try:
        config = (settings.registry_dir / registered.name / configuration.filename).resolve(
            strict=True
        )
        with open_regular(tree.resolve(strict=True), "hdf5_to_lerobot_v30.py") as stream:
            converter_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    except (OSError, ValueError) as error:
        raise InputError(
            invalid_field("tool", "可读取的登记 Pika 脚本和配置").diagnostics
        ) from error
    return PikaTool(
        launcher,
        config,
        program.sha256,
        registered.actual_tree_sha256 or program.tree_sha256,
        converter_sha256,
        configuration.sha256,
        templates.preview,
        templates.convert,
    )


def rules_sha256(tree: str, config: str) -> str:
    """使用原规则指纹列，但不为非 MCAP 预检伪造清洗配置文件。"""
    return hashlib.sha256(f"pika-preflight-v1:{tree}:{config}".encode("ascii")).hexdigest()


def _tool_identity(tool: PikaTool) -> str:
    """同时绑定实际路径、四个文件指纹及两个模板，不把内部命令字段暴露到 API。"""
    raw = json.dumps(asdict(tool), default=str, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def report_for(snapshot: PikaPreviewSnapshot) -> CleaningReport:
    """一集一行，只有完整合格的集才产生可用的 EpisodeReport。"""
    files: list[FileReport] = []
    episodes: list[EpisodeReport] = []
    for index, item in enumerate(snapshot.episodes):
        episode = f"episode{item.episode_number}"
        frames = item.frame_count or 0
        usable = not item.fatal_issues
        files.append(
            FileReport(
                file_index=index,
                source_id=snapshot.source.source_id,
                path=str(snapshot.source.root / episode),
                size_bytes=item.input_bytes,
                mtime_ns=None,
                fatal_issues=item.fatal_issues,
                warnings=(),
                reference_frames=frames,
                kept_frames=frames if usable else 0,
                bad_frames=0,
                gaps=0,
                short_segments=0,
                short_frames=0,
                topics=(),
                default_excluded=not usable,
                episode_id=episode,
                pika_hdf5_sha256=item.hdf5_sha256,
                pika_snapshot_sha256=item.snapshot_sha256,
            )
        )
        if usable:
            episodes.append(
                EpisodeReport(
                    file_index=index,
                    segment_index=0,
                    start_frame=0,
                    end_frame=frames,
                    frame_count=frames,
                    duration_s=frames / FPS,
                    stamp_span_s=None,
                    start_time_s=None,
                    issues=(),
                    default_action="keep",
                )
            )
    tool = snapshot.tool
    return CleaningReport(
        source_format="pika_native",
        tool_config_sha256=tool.config_sha256,
        rules_sha256=rules_sha256(tool.source_tree_sha256, tool.config_sha256),
        fps=FPS,
        reference_topic=None,
        rules=None,
        pika_tool_sha256=_tool_identity(tool),
        files=tuple(files),
        episodes=tuple(episodes),
        summary=CleaningSummary(
            files=len(files),
            excluded_files=len(files) - len(episodes),
            episodes=len(episodes),
            excluded_episodes=0,
            reference_frames=sum(item.reference_frames for item in files),
            kept_frames=sum(item.kept_frames for item in files),
        ),
    )


def frozen(
    report: CleaningReport, source: PikaSource, tool: PikaTool, kept: tuple[FileReport, ...]
) -> PikaPreviewSnapshot:
    """恢复数据库中的保留证据，不用磁盘最新值覆盖预览事实。"""
    if (
        report.source_format != "pika_native"
        or report.pika_tool_sha256 != _tool_identity(tool)
        or report.fps != FPS
        or not 1 <= len(kept) <= MAX_EPISODES
    ):
        raise InputError(invalid_field("preview", "同一个 Pika 登记工具，请重新预览").diagnostics)
    rows: list[PikaEpisodeSnapshot] = []
    for item in kept:
        path = Path(item.path)
        match = re.fullmatch(r"episode(0|[1-9][0-9]{0,9})", path.name)
        if (
            path.parent != source.root
            or item.source_id != source.source_id
            or (match is None or item.episode_id != path.name)
        ):
            raise InputError(
                invalid_field("source_ids", "与预览一致的原生目录，请重新预览").diagnostics
            )
        rows.append(
            PikaEpisodeSnapshot(
                int(match[1]),
                item.kept_frames,
                item.size_bytes,
                item.pika_hdf5_sha256,
                item.pika_snapshot_sha256,
                item.fatal_issues,
            )
        )
    return PikaPreviewSnapshot(source, tool, tuple(rows))
