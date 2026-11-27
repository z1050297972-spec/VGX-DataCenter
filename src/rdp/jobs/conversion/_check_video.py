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


def _trimmed_episodes(root: Path) -> frozenset[int]:
    """从 G2 清洗溯源清单提取真正裁剪重编码过的输出集号；非清洗产物返回空集。"""
    provenance = data.safe(root, "meta/cleaning_provenance.json")
    if not provenance.is_file():
        return frozenset()
    with open_file(provenance) as stream:
        raw = stream.read(_PROVENANCE_MAX_BYTES + 1)
    if len(raw) > _PROVENANCE_MAX_BYTES:
        raise ValueError("meta/cleaning_provenance.json超过16MiB")
    payload = cast(object, json.loads(raw))
    if not isinstance(payload, dict):
        return frozenset()
    entries = cast(dict[str, object], payload).get("episodes")
    if not isinstance(entries, list):
        return frozenset()
    trimmed: set[int] = set()
    for item in cast(list[object], entries):
        if not isinstance(item, dict):
            continue
        record = cast(dict[str, object], item)
        ep = record.get("output_episode_index")
        deleted = record.get("delete_ranges")
        if type(ep) is int and isinstance(deleted, list) and len(cast(list[object], deleted)) > 0:
            trimmed.add(ep)
    return frozenset(trimmed)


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


def _probe(
    path: Path,
    feature: FeatureInfo,
    frames: int,
    fps: float,
    *,
    trimmed_reencoded: bool = False,
) -> str | None:
    """核对单文件编码、尺寸和时长，失败由视频层统一变成诊断。"""
    payload = json.loads(_run_ffprobe(path))
    stream = payload["streams"][0]
    expected_codec = feature.info.get("video.codec")
    if isinstance(expected_codec, str):
        expected_codec = _CODEC_ALIASES.get(expected_codec, expected_codec)
    # G2 清洗工具对裁剪集统一使用 h264_nvenc/libx264 重编码为 h264，同子集未裁集保持原编码。
    codec_ok = stream["codec_name"] == expected_codec or (
        trimmed_reencoded and expected_codec is not None and stream["codec_name"] == "h264"
    )
    if not codec_ok or (stream["height"], stream["width"]) != feature.shape[:2]:
        raise ValueError(f"视频编码或尺寸与info不一致：{path.name}")
    duration = float(stream.get("duration", payload["format"]["duration"]))
    difference = abs(duration - frames / fps)
    if not math.isfinite(duration) or difference > 1 / fps + DURATION_ROUNDING_S:
        raise ValueError(f"视频时长不一致：{path.name}，实际{duration}s，预期{frames / fps}s")
    return (
        f"视频时长偏差{difference}s（不超过一帧）：{path.name}"
        if difference > DURATION_ROUNDING_S
        else None
    )


def videos(root: Path, info: LeRobotInfo, scratch: Path) -> list[str]:
    """用临时磁盘索引累计每个视频的引用帧数，不依赖元数据分片的枚举顺序。"""
    warnings: list[str] = []
    trimmed_eps: frozenset[int] = (
        _trimmed_episodes(root) if info.codebase_version == "v2.1" else frozenset()
    )
    # 同一个v3视频可被多个元数据分片引用；不能把相邻行分组当成完整文件。
    # 标准库SQLite负责磁盘聚合，内存不随episode或视频文件数增长；父进程管理临时目录。
    with closing(sqlite3.connect(scratch / "videos.sqlite", timeout=1.0)) as index:
        index.execute(
            "CREATE TABLE videos (path TEXT PRIMARY KEY, feature TEXT, frames INTEGER, trimmed INTEGER)"
        )
        for row in data.episodes(root, info):
            ep_idx = int(row["episode_index"])
            for key, feature in info.features.items():
                if feature.dtype == "video":
                    path = _reference(root, info, key, row)
                    is_trimmed = int(
                        ep_idx in trimmed_eps and not bool(feature.info.get("video.is_depth_map"))
                    )
                    index.execute(
                        "INSERT INTO videos VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(path) DO UPDATE SET frames=frames+excluded.frames,"
                        " trimmed=MIN(trimmed, excluded.trimmed)",
                        (str(path), key, int(row["length"]), is_trimmed),
                    )
        items = [
            (Path(path), key, frames, bool(trimmed))
            for path, key, frames, trimmed in index.execute(
                "SELECT path, feature, frames, trimmed FROM videos"
            )
        ]
    for parent in dict.fromkeys(item[0].parent for item in items):
        _refresh_dir(parent)
    if len(items) <= 2:
        for path, key, frames, trimmed in items:
            _append_warning(
                warnings,
                _probe(path, info.features[key], frames, info.fps, trimmed_reencoded=trimmed),
            )
        return warnings
    with ThreadPoolExecutor(max_workers=min(_PROBE_WORKERS, len(items))) as pool:
        futures = [
            pool.submit(
                _probe, path, info.features[key], frames, info.fps, trimmed_reencoded=trimmed
            )
            for path, key, frames, trimmed in items
        ]
        for future in futures:
            _append_warning(warnings, future.result())
    return warnings


def _append_warning(warnings: list[str], warning: str | None) -> None:
    """警告只保留首个样例，避免随文件数量增长；结论仍需要人工确认。"""
    if warning is not None and not warnings:
        warnings.append(warning)
