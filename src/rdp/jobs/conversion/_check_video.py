"""入库视频检查（M4-04）；ffprobe只读编码头，不逐帧解码，按引用帧数比较时长。"""

import errno
import json
import math
import shutil
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from rdp.jobs.conversion import _check_data as data
from rdp.jobs.conversion.check_models import FeatureInfo, LeRobotInfo
from rdp.jobs.datasets._readonly import open_file, refresh_directory_cache

# 单文件探测最多15秒；ffprobe的秒文本有舍入，1微秒以内不作为业务警告。
PROBE_TIMEOUT_S = 15.0
DURATION_ROUNDING_S = 0.000001
# G2 的旧 LeRobot 声明记录 AV1 解码器 libdav1d，ffprobe 返回编码名 av1。
# 只接受已确认的这一项对应关系，不把未知 lib* 名称猜成编码。
_CODEC_ALIASES = {"libdav1d": "av1"}
# 并发探测线程上限：大子集（如 425 集 * 6 路 = 2550 个 MP4）避免串行 fork ffprobe 超过 300s 预算。
_PROBE_WORKERS = 8
# 绿联 NAS NFSv3 冷 LOOKUP 偶发 EACCES/ESTALE 时的短暂退避序列（秒）。
_NFS_RETRY_DELAYS = (0.05, 0.2, 0.5)
_PROVENANCE_MAX_BYTES = 16 * 1024 * 1024


def _refresh_dir(directory: Path) -> None:
    """驱逐目录页缓存后再 scandir+lstat，强制全页 NFSv3 READDIRPLUS 刷新绿联 NAS 缓存的权限位。"""
    refresh_directory_cache(directory)


def _episode_provenance(root: Path) -> dict[int, tuple[int | None, bool]]:
    """从 G2 清洗溯源清单提取输出集号到 (源集号, 是否裁剪重编码) 的映射；非清洗产物返回空映射。"""
    provenance = data.safe(root, "meta/cleaning_provenance.json")
    if not provenance.is_file():
        return {}
    with open_file(provenance) as stream:
        raw = stream.read(_PROVENANCE_MAX_BYTES + 1)
    if len(raw) > _PROVENANCE_MAX_BYTES:
        raise ValueError("meta/cleaning_provenance.json超过16MiB")
    payload = cast(object, json.loads(raw))
    if not isinstance(payload, dict):
        return {}
    entries = cast(dict[str, object], payload).get("episodes")
    if not isinstance(entries, list):
        return {}
    result: dict[int, tuple[int | None, bool]] = {}
    for item in cast(list[object], entries):
        if not isinstance(item, dict):
            continue
        record = cast(dict[str, object], item)
        ep = record.get("output_episode_index")
        if type(ep) is not int:
            continue
        src_ep = record.get("source_episode_index")
        deleted = record.get("delete_ranges")
        trimmed = isinstance(deleted, list) and len(cast(list[object], deleted)) > 0
        result[ep] = (src_ep if type(src_ep) is int else None, trimmed)
    return result


def _load_source_info(source_root: Path | None) -> LeRobotInfo | None:
    """读取冻结源子集的 v2.1 元信息，供未裁视频编码失配时核对是否上游固有混编。"""
    if source_root is None:
        return None
    with open_file(data.safe(source_root, "meta/info.json")) as stream:
        raw = stream.read(data.MAX_INFO_BYTES + 1)
    if len(raw) > data.MAX_INFO_BYTES:
        raise ValueError("源子集meta/info.json超过4MiB")
    source_info = LeRobotInfo.model_validate_json(raw)
    return source_info if source_info.codebase_version == "v2.1" else None


def _reference(root: Path, info: LeRobotInfo, key: str, row: dict[str, Any]) -> Path:
    """按版本解释视频引用；模板不能指向暂存产物之外。"""
    index = int(row["episode_index"])
    values: dict[str, str | int] = {
        "video_key": key,
        "episode_index": index,
        "episode_chunk": index // info.chunks_size,
    }
    if info.codebase_version == "v3.0":
        values.update(
            chunk_index=int(row[f"videos/{key}/chunk_index"]),
            file_index=int(row[f"videos/{key}/file_index"]),
        )
    if info.video_path is None:
        raise ValueError("视频特征缺少video_path模板")
    return data.safe(root, info.video_path.format_map(values))


def _is_nfs_perm_error(stderr: bytes | str | None) -> bool:
    """识别 ffprobe 在绿联 NAS NFSv3 冷 LOOKUP 下因权限/句柄缓存报出的瞬时失败。"""
    text = stderr.decode(errors="replace") if isinstance(stderr, bytes) else (stderr or "")
    return "Permission denied" in text or "Stale file handle" in text


def _run_ffprobe(path: Path) -> bytes:
    """执行只读 ffprobe，遇绿联 NAS NFSv3 瞬时权限错误先刷新父目录再有界重试。"""
    command = (
        shutil.which("ffprobe") or "/usr/bin/ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=codec_name,width,height,duration:format=duration",
        "-of",
        "json",
        str(path),
    )
    for attempt in range(len(_NFS_RETRY_DELAYS) + 1):
        try:
            result = subprocess.run(  # noqa: S603 # 理由：固定ffprobe只读命令和受控产物路径，无shell。
                command,
                capture_output=True,
                check=True,
                timeout=PROBE_TIMEOUT_S,
            )
            return result.stdout
        except subprocess.CalledProcessError as error:
            if attempt >= len(_NFS_RETRY_DELAYS) or not _is_nfs_perm_error(error.stderr):
                raise
        except OSError as error:
            if attempt >= len(_NFS_RETRY_DELAYS) or error.errno not in {errno.EACCES, errno.ESTALE}:
                raise
        _refresh_dir(path.parent)
        time.sleep(_NFS_RETRY_DELAYS[attempt])
    raise AssertionError("unreachable")  # pragma: no cover


@dataclass(frozen=True)
class _VideoItem:
    """单个视频探测项及其可选冻结源对应路径。

    Attributes:
        path: 产物视频的绝对路径。
        feature: meta/info.json 中对应的视频特征声明。
        frames: 该视频被引用的累计帧数，≥ 1。
        trimmed_reencoded: 是否属于 G2 清洗裁剪重编码的非深度集。
        source_path: 可选冻结源对应视频路径；仅未裁非深度集提供。
    """

    path: Path
    feature: FeatureInfo
    frames: int
    trimmed_reencoded: bool = False
    source_path: Path | None = None


def _probe(item: _VideoItem, fps: float) -> str | None:
    """核对单文件编码、尺寸和时长，失败由视频层统一变成诊断。"""
    path = item.path
    feature = item.feature
    payload = json.loads(_run_ffprobe(path))
    stream = payload["streams"][0]
    expected_codec = feature.info.get("video.codec")
    if isinstance(expected_codec, str):
        expected_codec = _CODEC_ALIASES.get(expected_codec, expected_codec)
    actual_codec = stream["codec_name"]
    # G2 清洗工具对裁剪集统一使用 h264_nvenc/libx264 重编码为 h264，同子集未裁集保持原编码。
    codec_ok = actual_codec == expected_codec or (
        item.trimmed_reencoded and expected_codec is not None and actual_codec == "h264"
    )
    codec_warning: str | None = None
    # AgiBot 2026 部分官方原始子集存在单子集混编（如 info 声明 libdav1d 但少数未裁集原文件为 hevc）；
    # 仅在提供冻结源且未裁非深度视频与对应冻结源视频编码完全一致时降级为警告放行，
    # 若输出编码相对源发生意外变化仍严格拒绝。
    if (
        not codec_ok
        and not item.trimmed_reencoded
        and expected_codec is not None
        and item.source_path is not None
        and not bool(feature.info.get("video.is_depth_map"))
        and item.source_path.is_file()
    ):
        source_payload = json.loads(_run_ffprobe(item.source_path))
        source_codec = source_payload["streams"][0].get("codec_name")
        if isinstance(actual_codec, str) and actual_codec != "" and actual_codec == source_codec:
            codec_ok = True
            codec_warning = (
                f"视频编码与info声明不一致但与冻结源一致：{path.name}"
                f"（实际{actual_codec}，info声明{expected_codec}）"
            )
    if not codec_ok or (stream["height"], stream["width"]) != feature.shape[:2]:
        raise ValueError(f"视频编码或尺寸与info不一致：{path.name}")
    duration = float(stream.get("duration", payload["format"]["duration"]))
    difference = abs(duration - item.frames / fps)
    if not math.isfinite(duration) or difference > 1 / fps + DURATION_ROUNDING_S:
        raise ValueError(f"视频时长不一致：{path.name}，实际{duration}s，预期{item.frames / fps}s")
    if difference > DURATION_ROUNDING_S:
        return f"视频时长偏差{difference}s（不超过一帧）：{path.name}"
    return codec_warning


def videos(
    root: Path,
    info: LeRobotInfo,
    scratch: Path,
    *,
    source_root: Path | None = None,
) -> list[str]:
    """用临时磁盘索引累计每个视频的引用帧数，不依赖元数据分片的枚举顺序。"""
    warnings: list[str] = []
    provenance: dict[int, tuple[int | None, bool]] = (
        _episode_provenance(root) if info.codebase_version == "v2.1" else {}
    )
    source_info = _load_source_info(source_root) if info.codebase_version == "v2.1" else None
    # 同一个v3视频可被多个元数据分片引用；不能把相邻行分组当成完整文件。
    # 标准库SQLite负责磁盘聚合，内存不随episode或视频文件数增长；父进程管理临时目录。
    with closing(sqlite3.connect(scratch / "videos.sqlite", timeout=1.0)) as index:
        index.execute(
            "CREATE TABLE videos ("
            "path TEXT PRIMARY KEY, feature TEXT, frames INTEGER, trimmed INTEGER, source_path TEXT"
            ")"
        )
        for row in data.episodes(root, info):
            ep_idx = int(row["episode_index"])
            src_ep, ep_trimmed = provenance.get(ep_idx, (None, False))
            for key, feature in info.features.items():
                if feature.dtype == "video":
                    path = _reference(root, info, key, row)
                    is_depth = bool(feature.info.get("video.is_depth_map"))
                    is_trimmed = int(ep_trimmed and not is_depth)
                    source_path_str: str | None = None
                    if (
                        not is_trimmed
                        and not is_depth
                        and source_root is not None
                        and source_info is not None
                        and src_ep is not None
                        and key in source_info.features
                    ):
                        source_path_str = str(
                            _reference(source_root, source_info, key, {"episode_index": src_ep})
                        )
                    index.execute(
                        "INSERT INTO videos VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(path) DO UPDATE SET frames=frames+excluded.frames,"
                        " trimmed=MIN(trimmed, excluded.trimmed),"
                        " source_path=CASE WHEN videos.source_path = excluded.source_path "
                        "THEN videos.source_path ELSE NULL END",
                        (str(path), key, int(row["length"]), is_trimmed, source_path_str),
                    )
        items = [
            _VideoItem(
                path=Path(path),
                feature=info.features[key],
                frames=frames,
                trimmed_reencoded=bool(trimmed),
                source_path=Path(src_p) if src_p is not None else None,
            )
            for path, key, frames, trimmed, src_p in index.execute(
                "SELECT path, feature, frames, trimmed, source_path FROM videos"
            )
        ]
    for parent in dict.fromkeys(item.path.parent for item in items):
        _refresh_dir(parent)
    if len(items) <= 2:
        for item in items:
            _append_warning(warnings, _probe(item, info.fps))
        return warnings
    with ThreadPoolExecutor(max_workers=min(_PROBE_WORKERS, len(items))) as pool:
        futures = [pool.submit(_probe, item, info.fps) for item in items]
        for future in futures:
            _append_warning(warnings, future.result())
    return warnings


def _append_warning(warnings: list[str], warning: str | None) -> None:
    """警告只保留首个样例，避免随文件数量增长；结论仍需要人工确认。"""
    if warning is not None and not warnings:
        warnings.append(warning)
