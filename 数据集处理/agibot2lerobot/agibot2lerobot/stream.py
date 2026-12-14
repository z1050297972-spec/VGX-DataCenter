"""逐 episode 流式解压 → 本地转换 → 逐集上传 NAS → 立即释放本地空间（LeRobot v2.1）。

设计边界与职责：
1. 源盘（raw_root）严格只读；所有临时解压视频、裁剪重编码、parquet 构建与断点记录都在本地 work_root 完成。
2. NAS（publish_root）只接收最终 LeRobot v2.1 文件：任务进行中写入隐藏目录 .<任务名>.streaming/，
   每完成一集即原子上传该集的 data/chunk-XXX/episode_XXXXXX.parquet 与各路 videos/.../episode_XXXXXX.mp4，
   校验通过并记录本地断点后立即删除本地该集的解压目录与暂存目录，常驻本地占用仅几百 MB～数 GB。
3. 任务全部 episode 跑完后，统一将任务级 meta/（info.json、episodes.jsonl、episodes_stats.jsonl、
   stats.json 及 agibot 可追溯 sidecar、agibot_manifest.sha256）原子写入 NAS，自检通过后原子改名为正式 <任务名>/。
4. 中断（Ctrl+C / NAS 抖动）绝不删 .<任务名>.streaming/ 与本地断点文件；重跑同一命令自动清理未提交残留并续跑。
"""

from __future__ import annotations

import collections
import hashlib
import json
import math
import os
import re
import shutil
import threading
from collections.abc import Iterator
from concurrent.futures import Future, ProcessPoolExecutor
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path, PurePosixPath

import numpy as np

from . import __version__, archive, convert, extract, fsio, publish, raw, trim, verify
from .layout import Layout, ProprioRef
from .report import Reporter, ToolError
from .robot import RobotConfig

_LOCAL_SPACE_MARGIN = 2 * 1024**3  # 本地 NVMe 至少保留 2 GiB 余量才允许继续解压下一集
_NAS_SPACE_MARGIN = 1 * 1024**3    # NAS 至少保留 1 GiB 余量才允许继续上传下一集
_COPY_CHUNK = 8 * 1024 * 1024      # 8 MiB 分块对齐 Synology NFS 顺序写与 SHA-256 流式校验
_STATE_VERSION = 1
_STREAM_SUFFIX = ".streaming"
_DEEP_VERIFY_MAX_EPISODES = 200    # 不超过 200 集全量重开视频头校验；超大任务已在上传时逐文件校验 SHA-256，收尾改用抽样头校验
_WORKER_MAX_TASKS = 20             # 每个 worker 最多处理 20 集即轮换退出，彻底归还 PyAV/SVT-AV1/glibc arena C 堆内存
_EPISODE_FILE_RE = re.compile(r"episode_(\d+)\.(?:parquet|mp4)$")


@dataclass
class _PendingEpisode:
    episode_id: str
    future: Future
    stage_dir: Path
    cleanup_obs_dir: Path | None


# --------------------------------------------------------------------------- NAS 原子上传与校验


def _upload_file(src: Path, dst: Path, verify_hash: bool) -> tuple[str, int]:
    """把本地单个文件原子上传到 NAS（.tmp + fsync + replace + NFS 重试），返回 (sha256, 字节数)。"""
    expected_size = src.stat().st_size

    def _copy_atomic() -> str:
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        digest = hashlib.sha256()
        try:
            with fsio.open_ro(src) as source, tmp.open("wb") as output:
                while chunk := source.read(_COPY_CHUNK):
                    digest.update(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            tmp.replace(dst)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return digest.hexdigest()

    digest = fsio.retry_nfs(_copy_atomic, refresh_path=dst)
    got_size = fsio.retry_nfs(lambda: dst.stat().st_size, refresh_path=dst)
    if got_size != expected_size:
        raise ToolError(f"上传到 NAS 后大小不一致：{dst}（本地 {expected_size}，远端 {got_size}）")
    if verify_hash and publish._hash(dst) != digest:
        raise ToolError(f"上传到 NAS 后 SHA-256 校验不一致：{dst}")
    return digest, expected_size


def _write_bytes_to_nas(payload: bytes, dst: Path, verify_hash: bool) -> str:
    """把内存中的元数据字节流原子写入 NAS 并校验，返回 sha256。"""
    expected_digest = hashlib.sha256(payload).hexdigest()
    expected_size = len(payload)

    def _write_atomic() -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with tmp.open("wb") as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            tmp.replace(dst)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    fsio.retry_nfs(_write_atomic, refresh_path=dst)
    got_size = fsio.retry_nfs(lambda: dst.stat().st_size, refresh_path=dst)
    if got_size != expected_size:
        raise ToolError(f"写入 NAS 后大小不一致：{dst}（期望 {expected_size}，实际 {got_size}）")
    if verify_hash and publish._hash(dst) != expected_digest:
        raise ToolError(f"写入 NAS 后 SHA-256 校验不一致：{dst}")
    return expected_digest


def _jsonl_bytes(rows: list[dict]) -> bytes:
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8")


def _json_bytes(obj, indent: int | None = 2) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=indent) + "\n").encode("utf-8")


# --------------------------------------------------------------------------- 子进程单集重计算（与序号无关）


def _prepare_episode_worker(job: dict) -> dict:
    """子进程执行单集重计算：体检、三层静止帧裁剪、裁剪重编码、向量与图像统计。

    不依赖全局 episode_index/index_from，因此可由多进程并发跑满 CPU；
    最终含全局序号列的 data.parquet 由主进程按严格顺序快速写盘并上传 NAS。
    """
    import pyarrow as pa
    import pyarrow.parquet as pq
    from lerobot.datasets.compute_stats import get_feature_stats

    ep_id = str(job["episode_id"])
    obs_dir = Path(job["obs_dir"])
    stage_dir = Path(job["stage_dir"])
    robot: RobotConfig = job["robot"]
    with_depth = bool(job["with_depth"])
    trim_cfg = job["trim"]
    stats_frames = int(job["stats_frames"])
    proprio_ref = ProprioRef(**job["proprio"]) if job["proprio"] is not None else None

    def _work_once() -> dict:
        shutil.rmtree(stage_dir, ignore_errors=True)
        probe = raw.probe_paths(ep_id, proprio_ref, obs_dir, robot, with_depth=with_depth).to_dict()
        if probe["problems"]:
            return {"ok": False, "episode_id": ep_id, "infra_error": False, "problems": probe["problems"]}

        raw_length = int(probe["length"])
        vectors = raw.load_vectors(probe["proprio"], robot)
        if len(next(iter(vectors.values()))) != raw_length:
            return {"ok": False, "episode_id": ep_id, "infra_error": False, "problems": ["向量帧数与体检不一致"]}
        raw_ts = raw.load_raw_timestamps_ns(probe["proprio"])
        if len(raw_ts) != raw_length:
            return {"ok": False, "episode_id": ep_id, "infra_error": False,
                    "problems": [f"h5 timestamp 长度 {len(raw_ts)} 与帧数 {raw_length} 不一致"]}

        if trim_cfg.trim_scope != "none":
            video_paths = {k: Path(v["path"]) for k, v in probe["videos"].items()}
            tplan = trim.plan_episode_trim(probe["proprio"], vectors, video_paths, robot, trim_cfg)
            length = int(tplan["length"])
            trimmed = bool(tplan["trimmed"])
            kept_indices = tplan["kept_indices"]
            deleted_ranges = tplan["deleted_ranges"]
            reported_static_ranges = tplan["reported_static_ranges"]
        else:
            length = raw_length
            trimmed = False
            kept_indices = None
            deleted_ranges = []
            reported_static_ranges = []

        if trimmed and kept_indices is not None:
            kept_arr = np.asarray(kept_indices, dtype=np.int64)
            vectors = {k: v[kept_arr] for k, v in vectors.items()}
            raw_ts = raw_ts[kept_arr]
            source_frame_idx = kept_arr
        else:
            source_frame_idx = np.arange(length, dtype=np.int64)

        stage_dir.mkdir(parents=True, exist_ok=True)
        np.savez(stage_dir / "vectors.npz", **vectors)
        np.save(stage_dir / "raw_timestamps.npy", raw_ts)
        np.save(stage_dir / "source_frame_index.npy", source_frame_idx)

        sample = np.unique(np.round(np.linspace(0, length - 1, min(stats_frames, length))).astype(int))
        sampled = set(sample.tolist())

        timestamp_arr = (np.arange(length) / robot.fps).astype(np.float32)
        frame_idx_arr = np.arange(length, dtype=np.int64)
        partial_stats: dict[str, dict] = {
            key: get_feature_stats(values.astype(np.float64), axis=0, keepdims=values.ndim == 1)
            for key, values in {**vectors, "timestamp": timestamp_arr, "frame_index": frame_idx_arr}.items()
        }

        depth_cfg = robot.depth
        if with_depth and depth_cfg is not None:
            depth_paths = raw.depth_files(obs_dir / depth_cfg.dir, depth_cfg, raw_length)
            depth_schema = convert._arrow_schema({
                depth_cfg.name: {"dtype": "image", "shape": [*probe["depth_shape"], 1],
                                 "names": ["height", "width", "channels"]},
            })
            depth_samples = []
            with pq.ParquetWriter(stage_dir / "depth_only.parquet", depth_schema, compression="snappy") as writer:
                for start in range(0, length, convert._BATCH):
                    stop = min(start + convert._BATCH, length)
                    cells = []
                    for frame in range(start, stop):
                        src_frame = int(source_frame_idx[frame])
                        depth = raw.read_depth_m(depth_paths[src_frame], depth_cfg.unit_m)
                        if list(depth.shape) != probe["depth_shape"]:
                            raise ValueError(f"第 {src_frame} 帧深度图尺寸是 {depth.shape}")
                        if frame in sampled:
                            depth_samples.append(convert._downsample(depth[None, None])[0])
                        cells.append({"bytes": convert._encode_depth(depth), "path": None})
                    writer.write_table(pa.Table.from_pydict({depth_cfg.name: cells}, schema=depth_schema))
            partial_stats[depth_cfg.name] = convert._image_stats(np.stack(depth_samples), scale=1.0, channels=1)

        video_sources: dict[str, str] = {}
        for key, video in probe["videos"].items():
            if trimmed and kept_indices is not None:
                dst_video = stage_dir / "videos" / f"{key}.mp4"
                trim.reencode_trimmed_video(Path(video["path"]), dst_video, kept_indices, robot.fps)
                video_sources[key] = str(dst_video)
                frames = raw.decode_frames(dst_video, sample.tolist())
            else:
                src_video = Path(video["path"])
                video_sources[key] = str(src_video)
                frames = raw.decode_frames(src_video, sample.tolist())
            partial_stats[key] = convert._image_stats(convert._downsample(frames.transpose(0, 3, 1, 2)), scale=255.0)

        fsio.write_json(stage_dir / "partial_stats.json", convert._to_lists(partial_stats), indent=None)
        video_formats = {
            k: {f: v[f] for f in ("height", "width", "codec", "pix_fmt", "has_audio")}
            for k, v in probe["videos"].items()
        }
        return {
            "ok": True,
            "episode_id": ep_id,
            "raw_length": raw_length,
            "length": length,
            "trimmed": trimmed,
            "kept_indices": kept_indices,
            "deleted_ranges": deleted_ranges,
            "reported_static_ranges": reported_static_ranges,
            "signature": convert._signature(probe),
            "depth_shape": probe["depth_shape"],
            "video_formats": video_formats,
            "videos": video_sources,
        }

    try:
        return fsio.retry_nfs(_work_once)
    except Exception as error:  # noqa: BLE001  坏集记录跳过，存储/NFS 故障必须向上中断
        shutil.rmtree(stage_dir, ignore_errors=True)
        if fsio.is_infra_io_error(error):
            return {"ok": False, "episode_id": ep_id, "infra_error": True, "error": f"{type(error).__name__}: {error}"}
        return {"ok": False, "episode_id": ep_id, "infra_error": False, "problems": [f"{type(error).__name__}: {error}"]}


# --------------------------------------------------------------------------- 断点状态与残留清理


def _empty_state(task_id: str, dataset_name: str, fingerprint: str) -> dict:
    return {
        "version": _STATE_VERSION,
        "task_id": task_id,
        "dataset_name": dataset_name,
        "fingerprint": fingerprint,
        "next_episode_index": 0,
        "next_frame_index": 0,
        "signature": None,
        "depth_shape": [],
        "video_formats": None,
        "tasks": [],
        "subtasks": [],
        "completed": [],
        "skipped": [],
        "completed_tars": [],
        "file_hashes": {},
    }


def _prune_uncommitted_nas_files(streaming_dir: Path, next_episode_index: int) -> int:
    """断点续跑前清理 NAS 隐藏目录中尚未提交的临时文件、meta 目录和 >= next_episode_index 的孤儿文件。"""
    def _prune() -> int:
        removed = 0
        meta_dir = streaming_dir / "meta"
        if meta_dir.exists():
            shutil.rmtree(meta_dir)
            removed += 1

        for dirpath, _, filenames in os.walk(streaming_dir):
            for fname in filenames:
                fpath = Path(dirpath) / fname
                if fname.endswith(".tmp"):
                    fpath.unlink(missing_ok=True)
                    removed += 1
                    continue
                match = _EPISODE_FILE_RE.fullmatch(fname)
                if match and int(match.group(1)) >= next_episode_index:
                    fpath.unlink(missing_ok=True)
                    removed += 1
        return removed

    return fsio.retry_nfs(_prune)


def _append_journal(journal_path: Path, record: dict) -> None:
    """O(1) 追加单条 JSONL 断点并 fsync，避免超大任务每集重写十几 MB 状态文件。"""
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with journal_path.open("a", encoding="utf-8") as file:
        file.write(line)
        file.flush()
        os.fsync(file.fileno())


def _replay_journal(journal_path: Path, state: dict) -> int:
    """回放 JSONL 断点日志重建内存状态；自动截断掉电导致的半截尾行，返回丢弃的半截行数。"""
    if not journal_path.is_file():
        return 0
    raw_bytes = journal_path.read_bytes()
    if not raw_bytes:
        return 0
    lines = raw_bytes.splitlines(keepends=True)
    valid_end = 0
    truncated = 0
    for idx, raw_line in enumerate(lines):
        is_last = idx == len(lines) - 1
        if not raw_line.endswith(b"\n"):
            if is_last:
                truncated += 1
                break
        try:
            rec = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            if is_last:
                truncated += 1
                break
            raise ToolError(f"断点日志中间行损坏（{journal_path} 第 {idx + 1} 行）：{error}") from error
        op = rec.get("op")
        if op == "complete":
            for task_text in rec.get("new_tasks", []):
                if task_text not in state["tasks"]:
                    state["tasks"].append(task_text)
            for item in rec.get("new_subtasks", []):
                state["subtasks"].append(item)
            ep = rec["episode"]
            state["completed"].append(ep)
            state["file_hashes"].update(rec.get("file_hashes", {}))
            state["next_episode_index"] = int(ep["episode_index"]) + 1
            state["next_frame_index"] = int(ep["index_from"]) + int(ep["length"])
        elif op == "skip":
            state["skipped"].append(rec["item"])
        elif op == "tar_done":
            name = str(rec["name"])
            if name not in state["completed_tars"]:
                state["completed_tars"].append(name)
        valid_end += len(raw_line)
    if truncated:
        with journal_path.open("r+b") as file:
            file.truncate(valid_end)
            file.flush()
            os.fsync(file.fileno())
    return truncated


def _write_meta(meta_path: Path, state: dict) -> None:
    fsio.write_json(meta_path, {
        "version": _STATE_VERSION,
        "task_id": state["task_id"],
        "dataset_name": state["dataset_name"],
        "fingerprint": state["fingerprint"],
        "signature": state["signature"],
        "depth_shape": state["depth_shape"],
        "video_formats": state["video_formats"],
    }, indent=2)


def _load_or_init_state(
    task_id: str,
    name: str,
    options: convert.Options,
    work_dir: Path,
    streaming_dir: Path,
    reporter: Reporter,
) -> dict:
    meta_path = work_dir / "stream_meta.json"
    journal_path = work_dir / "stream_journal.jsonl"
    fingerprint = options.fingerprint()
    nas_exists = fsio.retry_nfs(lambda: streaming_dir.exists())

    if meta_path.is_file() and nas_exists:
        meta = fsio.read_json(meta_path)
        if meta.get("version") != _STATE_VERSION or meta.get("task_id") != task_id:
            raise ToolError(f"断点元数据不匹配或已损坏：{meta_path}")
        if meta.get("fingerprint") != fingerprint:
            raise ToolError(
                f"任务 {task_id} 的转换参数与上次中断时不一致（{meta.get('fingerprint')} vs {fingerprint}）。"
                f"请恢复原参数续跑，或确认后手动删除 {streaming_dir} 与 {work_dir} 重新开始。"
            )
        state = _empty_state(task_id, name, fingerprint)
        state["signature"] = meta.get("signature")
        state["depth_shape"] = meta.get("depth_shape") or []
        state["video_formats"] = meta.get("video_formats")
        dropped = _replay_journal(journal_path, state)
        # 校验本地每集轻量元数据是否完整（防止本地 work_dir 被误删了一部分）
        for ep in state["completed"]:
            ep_meta = work_dir / "ep_meta" / str(ep["episode_id"])
            for req in ("stats.json", "raw_timestamps.npy", "source_frame_index.npy"):
                if not (ep_meta / req).is_file():
                    raise ToolError(
                        f"任务 {task_id} 续跑失败：本地断点缺少 {ep_meta / req}。"
                        f"请使用原 --work-root，或手动删除 {streaming_dir} 后重跑。"
                    )
        shutil.rmtree(work_dir / "tmp_extract", ignore_errors=True)
        shutil.rmtree(work_dir / "tmp_stage", ignore_errors=True)
        pruned = _prune_uncommitted_nas_files(streaming_dir, int(state["next_episode_index"]))
        notes = []
        if pruned:
            notes.append(f"清理 {pruned} 个未提交 NAS 残留")
        if dropped:
            notes.append(f"截断 {dropped} 条半截断点尾行")
        extra = f"（{'，'.join(notes)}）" if notes else ""
        reporter.log(
            f"任务 {task_id}：断点续跑{extra}——NAS 已有 {len(state['completed'])} 集，"
            f"已跳过 {len(state['skipped'])} 集，已完成归档 {len(state['completed_tars'])} 个。"
        )
        return state

    if nas_exists and not meta_path.is_file():
        raise ToolError(
            f"NAS 上存在未完成的流式目录 {streaming_dir}，但本地缺少断点文件 {meta_path}。"
            "请指定原来的 --work-root 续跑，或确认无用后手动删除该隐藏目录再重跑。"
        )

    if meta_path.is_file() and not nas_exists:
        reporter.log(f"任务 {task_id}：NAS 隐藏目录不存在，重置本地旧断点重新开始。")
    shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    fsio.retry_nfs(lambda: streaming_dir.mkdir(parents=True, exist_ok=True))
    state = _empty_state(task_id, name, fingerprint)
    _write_meta(meta_path, state)
    journal_path.touch()
    return state


# --------------------------------------------------------------------------- 逐集解压生成器


def _raw_dir_complete(obs_dir: Path, robot: RobotConfig, with_depth: bool) -> bool:
    """检查 raw_root 中已展开的 episode 目录是否已含全部必需视频（及深度目录），完整则免解压复用。"""
    if not obs_dir.is_dir():
        return False
    for video in robot.videos:
        path = obs_dir / video.file
        try:
            if os.lstat(path).st_size <= 0:
                return False
        except OSError:
            return False
    if with_depth and robot.depth is not None:
        if not (obs_dir / robot.depth.dir).is_dir():
            return False
    return True


def _extract_member_to_local(archive_obj, member, target: Path) -> None:
    """将单个 tar 成员安全原子解到本地 NVMe。"""
    source = archive_obj.extractfile(member)
    if source is None:
        return
    if member.size <= extract._INLINE_MEMBER_MAX_BYTES:
        with source:
            payload = source.read()
        if len(payload) != member.size:
            raise ToolError(f"归档成员不完整（归档可能损坏或没下载完）：{member.name}")
        extract._write_bytes_atomic(target, payload, member.mtime)
    else:
        extract._stream_member_atomic(source, target, member.size, member.mtime)


def _iter_tar_episodes(
    tar_path: Path,
    raw_obs_task_dir: Path,
    extract_root: Path,
    skip_depth: bool,
    robot: RobotConfig,
    processed_ids: set[str],
    yielded_ids: set[str],
    eligible_ids: set[str],
    ineligible_cb,
) -> Iterator[tuple[str, Path, bool]]:
    """顺序流式遍历一个 observation tar，每次只把单集（跳过 depth）解到本地 NVMe，齐一集吐一集。"""
    archive_obj, raw_file = archive.open_tar(tar_path)
    current_ep: str | None = None
    current_mode = ""
    emitted_in_tar: set[str] = set()

    def _finish_current() -> tuple[str, Path, bool] | None:
        if current_ep is None:
            return None
        emitted_in_tar.add(current_ep)
        if current_mode == "extract":
            return (current_ep, extract_root / current_ep, True)
        if current_mode == "raw":
            return (current_ep, raw_obs_task_dir / current_ep, False)
        return None

    with raw_file, archive_obj:
        for member in archive.iter_members(archive_obj):
            if not archive.safe_member(member):
                raise ToolError(f"归档里有不安全的成员，已停止：{tar_path} :: {member.name}")
            parts = PurePosixPath(member.name).parts
            if not parts or not parts[0].isdigit():
                continue
            ep = parts[0]
            if ep != current_ep:
                ready = _finish_current()
                if ready is not None:
                    yield ready
                current_ep = ep
                if ep in emitted_in_tar:
                    raise ToolError(f"归档 {tar_path.name} 中 episode {ep} 的成员不连续，无法逐集流式解压。")
                if ep in processed_ids or ep in yielded_ids:
                    current_mode = "skip"
                elif ep not in eligible_ids:
                    current_mode = "skip"
                    ineligible_cb(ep)
                elif _raw_dir_complete(raw_obs_task_dir / ep, robot, with_depth=not skip_depth):
                    current_mode = "raw"
                else:
                    free_local = fsio.free_bytes(extract_root)
                    if free_local < _LOCAL_SPACE_MARGIN:
                        raise ToolError(
                            f"本地工作盘空间不足：仅剩 {fsio.human(free_local)}（需至少保留 {fsio.human(_LOCAL_SPACE_MARGIN)}）"
                        )
                    ep_dir = extract_root / ep
                    shutil.rmtree(ep_dir, ignore_errors=True)
                    ep_dir.mkdir(parents=True, exist_ok=True)
                    current_mode = "extract"

            if current_mode != "extract" or member.isdir():
                continue
            if skip_depth and len(parts) >= 2 and parts[1] == "depth":
                continue
            _extract_member_to_local(archive_obj, member, extract_root.joinpath(*parts))

        ready = _finish_current()
        if ready is not None:
            yield ready


# --------------------------------------------------------------------------- 主进程按序提交与收尾


def _build_and_upload_episode(
    result: dict,
    state: dict,
    info: dict[str, dict],
    options: convert.Options,
    stage_dir: Path,
    work_dir: Path,
    streaming_dir: Path,
    publish_root: Path,
    verify_hash: bool,
    schema_cache: dict,
) -> tuple[int, int, dict]:
    """写该集含全局序号的 data.parquet，将 parquet 与全部 RGB 视频原子传到 NAS，更新 state。

    返回 (episode_index, 本集上传总字节数, 待追加的 WAL journal 记录)。
    """
    import pyarrow as pa
    import pyarrow.parquet as pq
    from lerobot.datasets.compute_stats import get_feature_stats

    ep_id = str(result["episode_id"])
    ep_idx = int(state["next_episode_index"])
    ep_chunk = ep_idx // options.chunks_size
    index_from = int(state["next_frame_index"])
    length = int(result["length"])
    raw_length = int(result["raw_length"])
    trimmed = bool(result["trimmed"])
    kept_indices = result.get("kept_indices")

    if "features" not in schema_cache:
        features = convert.build_features(
            {"video_formats": state["video_formats"], "depth_shape": state["depth_shape"]},
            options,
        )
        schema_cache["features"] = features
        schema_cache["schema"] = convert._arrow_schema(features)
    features = schema_cache["features"]
    schema = schema_cache["schema"]

    entry = info[ep_id]
    task_text = options.robot.instruction(entry)
    new_tasks: list[str] = []
    if task_text not in state["tasks"]:
        task_index = len(state["tasks"])
        new_tasks.append(task_text)
    else:
        task_index = state["tasks"].index(task_text)

    raw_ac = (entry.get("label_info") or entry.get("lable_info") or {}).get("action_config") or []
    subtask_map = {item["subtask"]: int(item["subtask_index"]) for item in state["subtasks"]}
    new_subtasks: list[dict] = []
    for seg in raw_ac:
        text = str(seg.get("action_text", "")).strip()
        skill = str(seg.get("skill", "")).strip()
        if text and text not in subtask_map:
            idx = len(state["subtasks"]) + len(new_subtasks)
            subtask_map[text] = idx
            new_subtasks.append({"subtask_index": idx, "subtask": text, "skill": skill})
    subtask_col, remapped_ac = trim.remap_action_config(
        raw_ac, raw_length, kept_indices if trimmed else None, subtask_map
    )
    ep_subtasks: list[str] = []
    for seg in remapped_ac:
        if seg["action_text"] and seg["action_text"] not in ep_subtasks:
            ep_subtasks.append(seg["action_text"])

    with np.load(stage_dir / "vectors.npz") as npz:
        vectors = {k: npz[k] for k in npz.files}

    columns: dict[str, np.ndarray] = {
        **vectors,
        "timestamp": (np.arange(length) / options.robot.fps).astype(np.float32),
        "frame_index": np.arange(length, dtype=np.int64),
        "episode_index": np.full(length, ep_idx, dtype=np.int64),
        "index": np.arange(index_from, index_from + length, dtype=np.int64),
        "task_index": np.full(length, task_index, dtype=np.int64),
    }
    if "subtask_index" in features:
        columns["subtask_index"] = subtask_col

    depth_cfg = options.robot.depth
    with_depth = depth_cfg is not None and depth_cfg.name in features
    depth_table = pq.read_table(stage_dir / "depth_only.parquet") if with_depth else None

    local_parquet = stage_dir / "data.parquet"
    with pq.ParquetWriter(local_parquet, schema, compression="snappy") as writer:
        for start in range(0, length, convert._BATCH):
            stop = min(start + convert._BATCH, length)
            batch = {key: values[start:stop].tolist() for key, values in columns.items()}
            if with_depth and depth_table is not None:
                batch[depth_cfg.name] = depth_table[depth_cfg.name][start:stop].to_pylist()
            writer.write_table(pa.Table.from_pydict(batch, schema=schema))

    partial_stats = fsio.read_json(stage_dir / "partial_stats.json")
    for scalar_key in ("episode_index", "index", "task_index", *(("subtask_index",) if "subtask_index" in features else ())):
        arr = columns[scalar_key]
        partial_stats[scalar_key] = convert._to_lists(
            {scalar_key: get_feature_stats(arr.astype(np.float64), axis=0, keepdims=True)}
        )[scalar_key]
    ordered_stats = {key: partial_stats[key] for key in features if key in partial_stats}

    video_keys = sorted(state["video_formats"])
    upload_items: list[tuple[Path, str]] = [
        (local_parquet, convert.V21_DATA_PATH.format(episode_chunk=ep_chunk, episode_index=ep_idx))
    ]
    for key in video_keys:
        src_video = Path(result["videos"][key])
        rel_video = convert.V21_VIDEO_PATH.format(episode_chunk=ep_chunk, video_key=key, episode_index=ep_idx)
        upload_items.append((src_video, rel_video))

    ep_bytes = sum(src.stat().st_size for src, _ in upload_items)
    nas_free = fsio.free_bytes(publish_root)
    if ep_bytes + _NAS_SPACE_MARGIN > nas_free:
        raise ToolError(
            f"NAS 空间不足：本集需要 {fsio.human(ep_bytes)}（另留 {fsio.human(_NAS_SPACE_MARGIN)}），"
            f"{publish_root} 只剩 {fsio.human(nas_free)}"
        )

    ep_hashes: dict[str, str] = {}
    uploaded_bytes = 0
    for src, rel in upload_items:
        digest, size = _upload_file(src, streaming_dir / rel, verify_hash=verify_hash)
        ep_hashes[rel] = digest
        uploaded_bytes += size

    # 仅在本地保留该集的极小元数据（stats + 原始时间戳，约几十 KB），用于任务收尾汇总 meta/
    ep_meta_dir = work_dir / "ep_meta" / ep_id
    ep_meta_dir.mkdir(parents=True, exist_ok=True)
    shutil.move(str(stage_dir / "raw_timestamps.npy"), str(ep_meta_dir / "raw_timestamps.npy"))
    shutil.move(str(stage_dir / "source_frame_index.npy"), str(ep_meta_dir / "source_frame_index.npy"))
    fsio.write_json(ep_meta_dir / "stats.json", ordered_stats, indent=None)

    ep_record = {
        "episode_id": ep_id,
        "episode_index": ep_idx,
        "index_from": index_from,
        "raw_length": raw_length,
        "length": length,
        "trimmed": trimmed,
        "deleted_ranges": result.get("deleted_ranges", []),
        "reported_static_ranges": result.get("reported_static_ranges", []),
        "task": task_text,
        "task_index": task_index,
        "task_name": str(entry.get("task_name", "")),
        "init_scene_text": str(entry.get("init_scene_text", "")),
        "subtasks": ep_subtasks,
        "action_config": remapped_ac,
        "bytes": uploaded_bytes,
    }
    state["tasks"].extend(new_tasks)
    state["subtasks"].extend(new_subtasks)
    state["next_episode_index"] = ep_idx + 1
    state["next_frame_index"] = index_from + length
    state["file_hashes"].update(ep_hashes)
    state["completed"].append(ep_record)
    journal_rec = {
        "op": "complete",
        "episode": ep_record,
        "file_hashes": ep_hashes,
        "new_tasks": new_tasks,
        "new_subtasks": new_subtasks,
    }
    return ep_idx, uploaded_bytes, journal_rec


def _finalize_task(
    task_id: str,
    state: dict,
    options: convert.Options,
    work_dir: Path,
    streaming_dir: Path,
    final_dir: Path,
    reporter: Reporter,
    verify_hash: bool,
) -> dict:
    """所有 episode 完成后，写出任务级 meta/、自检并原子改名为正式目录。"""
    import pyarrow as pa
    import pyarrow.parquet as pq
    from lerobot.datasets.compute_stats import aggregate_stats

    completed = state["completed"]
    skipped = sorted(state["skipped"], key=lambda item: int(item["episode_id"]))
    if not completed:
        fsio.retry_nfs(lambda: shutil.rmtree(streaming_dir, ignore_errors=True))
        shutil.rmtree(work_dir, ignore_errors=True)
        raise ToolError(f"任务 {task_id} 没有可转换的合格 episode（跳过 {len(skipped)} 集）。")

    features = convert.build_features(
        {"video_formats": state["video_formats"], "depth_shape": state["depth_shape"]},
        options,
    )
    video_keys = sorted(state["video_formats"])
    chunks_size = options.chunks_size
    total_frames = int(state["next_frame_index"])
    trimmed_episodes = sum(1 for e in completed if e.get("trimmed"))
    deleted_frames = sum(int(e["raw_length"]) - int(e["length"]) for e in completed)

    episodes_jsonl = []
    episodes_stats_jsonl = []
    agibot_rows = []
    all_stats = []
    ts_schema = pa.schema([
        ("episode_index", pa.int64()),
        ("agibot_episode_id", pa.int64()),
        ("frame_index", pa.int64()),
        ("source_frame_index", pa.int64()),
        ("timestamp_ns", pa.int64()),
    ])
    local_ts_parquet = work_dir / "agibot_timestamps.parquet"

    with pq.ParquetWriter(local_ts_parquet, ts_schema, compression="snappy") as ts_writer:
        for ep in completed:
            ep_id = str(ep["episode_id"])
            ep_idx = int(ep["episode_index"])
            length = int(ep["length"])
            ep_meta_dir = work_dir / "ep_meta" / ep_id
            ordered_stats = fsio.read_json(ep_meta_dir / "stats.json")
            raw_ts = np.load(ep_meta_dir / "raw_timestamps.npy")
            src_idx = np.load(ep_meta_dir / "source_frame_index.npy")

            episodes_stats_jsonl.append({"episode_index": ep_idx, "stats": ordered_stats})
            all_stats.append({k: {n: np.array(v) for n, v in item.items()} for k, item in ordered_stats.items()})
            episodes_jsonl.append({
                "episode_index": ep_idx,
                "tasks": [ep["task"]],
                "length": length,
                "agibot_episode_id": int(ep_id),
                "task_name": ep.get("task_name", ""),
                "init_scene_text": ep.get("init_scene_text", ""),
                "subtasks": ep.get("subtasks", []),
                "action_config": ep.get("action_config", []),
            })
            ts_writer.write_table(pa.table(
                {
                    "episode_index": np.full(length, ep_idx, dtype=np.int64),
                    "agibot_episode_id": np.full(length, int(ep_id), dtype=np.int64),
                    "frame_index": np.arange(length, dtype=np.int64),
                    "source_frame_index": src_idx.astype(np.int64),
                    "timestamp_ns": raw_ts.astype(np.int64),
                },
                schema=ts_schema,
            ))
            agibot_rows.append({
                "episode_index": ep_idx,
                "agibot_episode_id": int(ep_id),
                "agibot_task_id": int(task_id),
                "task_name": ep.get("task_name", ""),
                "init_scene_text": ep.get("init_scene_text", ""),
                "raw_length": int(ep["raw_length"]),
                "length": length,
                "trimmed": bool(ep.get("trimmed", False)),
                "deleted_ranges": ep.get("deleted_ranges", []),
                "reported_static_ranges": ep.get("reported_static_ranges", []),
                "raw_timestamp_ns_start": int(raw_ts[0]),
                "raw_timestamp_ns_end": int(raw_ts[-1]),
                "subtasks": ep.get("subtasks", []),
                "action_config": ep.get("action_config", []),
            })

    reporter.log(f"任务 {task_id}：正在汇总 {len(completed)} 集的 meta/ 并写入 NAS ...")
    aggregated = aggregate_stats(all_stats)
    total_chunks = math.ceil(len(completed) / chunks_size) if completed else 0
    info_obj = {
        "codebase_version": "v2.1",
        "robot_type": options.robot.robot_type,
        "total_episodes": len(completed),
        "total_frames": total_frames,
        "total_tasks": len(state["tasks"]),
        "total_videos": len(completed) * len(video_keys),
        "total_chunks": total_chunks,
        "chunks_size": chunks_size,
        "fps": options.robot.fps,
        "splits": {"train": f"0:{len(completed)}"},
        "data_path": convert.V21_DATA_PATH,
        "video_path": convert.V21_VIDEO_PATH if video_keys else None,
        "features": features,
    }
    depth_note = (
        "已禁用（skip_depth=True），仅保留 RGB 视频与本体状态/动作"
        if options.skip_depth
        else "深度图为 float32，单位米；统计值按 LeRobot 要求复制成 3 通道"
    )
    conversion_obj = {
        "tool": "agibot2lerobot",
        "tool_version": __version__,
        "codebase_version": "v2.1",
        "agibot_task_id": int(task_id),
        "dataset_name": state["dataset_name"],
        "options": options.summary(),
        "converted_episodes": len(completed),
        "trimmed_episodes": trimmed_episodes,
        "deleted_frames": deleted_frames,
        "total_subtasks": len(state["subtasks"]),
        "skipped_episodes": skipped,
        "robot_config": {"path": options.robot.path, "sha256": options.robot.sha256, "text": options.robot.text},
        "notes": {
            "depth": depth_note,
            "image_stats": f"图像特征统计来自每集均匀抽取的最多 {options.stats_frames} 帧；数值特征是每集全量精确统计",
            "timestamp": (
                f"data parquet 内标准 timestamp 为 frame_index / {options.robot.fps}（与视频帧对齐）；"
                "原始 H5 int64 纳秒时间戳与 source_frame_index 另存于 meta/agibot_timestamps.parquet"
            ),
            "subtask_index": (
                "task_index 指向整集任务描述（meta/tasks.jsonl）；"
                "subtask_index 指向逐帧子任务阶段（meta/subtasks.jsonl，未覆盖帧为 -1）"
                if options.with_subtask_index else "已禁用（with_subtask_index=False）"
            ),
            "trim": (
                f"三层静止帧裁剪模式={options.trim.trim_scope}，"
                f"默认对齐 agibot_world_2026 共识规则（首尾静止+三路工作区相机ROI+15帧缓冲+净删≥{options.trim.min_delete_s}s）"
            ),
            "delivery": "逐 episode 本地解压转换后流式上传 NAS（LeRobot v2.1），最后汇总 meta/ 原子改名发布",
        },
    }

    hashes = dict(state["file_hashes"])
    meta_payloads: list[tuple[str, bytes]] = [
        ("meta/tasks.jsonl", _jsonl_bytes([{"task_index": i, "task": t} for i, t in enumerate(state["tasks"])])),
        ("meta/episodes.jsonl", _jsonl_bytes(episodes_jsonl)),
        ("meta/episodes_stats.jsonl", _jsonl_bytes(episodes_stats_jsonl)),
        ("meta/stats.json", _json_bytes(convert._to_lists({k: aggregated[k] for k in features if k in aggregated}), indent=4)),
        ("meta/info.json", _json_bytes(info_obj, indent=4)),
        ("meta/agibot_episodes.jsonl", _jsonl_bytes(agibot_rows)),
        ("meta/agibot_conversion.json", _json_bytes(conversion_obj, indent=2)),
    ]
    if options.with_subtask_index:
        meta_payloads.append(("meta/subtasks.jsonl", _jsonl_bytes(state["subtasks"])))

    for rel, payload in meta_payloads:
        hashes[rel] = _write_bytes_to_nas(payload, streaming_dir / rel, verify_hash=verify_hash)

    ts_digest, _ = _upload_file(local_ts_parquet, streaming_dir / "meta/agibot_timestamps.parquet", verify_hash=verify_hash)
    hashes["meta/agibot_timestamps.parquet"] = ts_digest
    local_ts_parquet.unlink(missing_ok=True)

    manifest_bytes = "".join(f"{digest}  {rel}\n" for rel, digest in sorted(hashes.items())).encode("utf-8")
    _write_bytes_to_nas(manifest_bytes, streaming_dir / publish.MANIFEST, verify_hash=verify_hash)

    header_mode = "all" if len(completed) <= _DEEP_VERIFY_MAX_EPISODES else "sample"
    problems = verify.check_structure(streaming_dir, video_header_check=header_mode)
    if problems:
        raise ToolError(
            f"任务 {task_id} 收尾结构自检未通过（已保留 {streaming_dir} 与断点供排查）：\n  "
            + "\n  ".join(problems[:20])
        )
    load_problems, lr_ver = verify.check_loadable(streaming_dir)
    if load_problems:
        raise ToolError(
            f"任务 {task_id} LeRobot {lr_ver} 加载自检未通过（已保留 {streaming_dir} 与断点供排查）：\n  "
            + "\n  ".join(load_problems[:10])
        )

    fsio.retry_nfs(lambda: streaming_dir.rename(final_dir))
    shutil.rmtree(work_dir, ignore_errors=True)
    try:
        work_dir.parent.rmdir()
    except OSError:
        pass

    total_bytes = sum(int(e.get("bytes", 0)) for e in completed)
    info_digest = hashes["meta/info.json"][:12]
    reporter.log(
        f"任务 {task_id} 流式发布完成：{final_dir}（{len(completed)} 集、{total_frames} 帧，"
        f"裁剪 {trimmed_episodes} 集删 {deleted_frames} 帧，跳过 {len(skipped)} 集，"
        f"{fsio.human(total_bytes)}，info {info_digest}）"
    )
    return {
        "task_id": task_id,
        "dataset": str(final_dir),
        "status": "ok",
        "episodes": len(completed),
        "frames": total_frames,
        "trimmed_episodes": trimmed_episodes,
        "deleted_frames": deleted_frames,
        "skipped": skipped,
        "bytes": total_bytes,
        "hash_verified": verify_hash,
    }


# --------------------------------------------------------------------------- 入口


def stream_task(
    layout: Layout,
    task_id: str,
    publish_root: str | Path,
    options: convert.Options,
    reporter: Reporter,
    work_root: str | Path,
    verify_hash: bool = True,
) -> dict:
    """以 episode 为最小单位流式解压、本地转换、逐集上传 NAS 并实时释放本地空间。"""
    if options.output_format != "v2.1":
        raise ToolError("流式逐集模式仅支持 LeRobot v2.1 格式（v3.0 需要跨集拼接视频分片）。")
    if options.episodes is not None:
        raise ToolError("流式逐集模式暂不与 --episodes-file 联用。")

    publish_root = Path(publish_root)
    if not fsio.retry_nfs(lambda: publish_root.is_dir()):
        raise ToolError(f"NAS 输出目录不存在：{publish_root}。请先创建该目录并确认 NAS 已挂载。")

    info_list = layout.task_info(task_id)
    info = {str(entry["episode_id"]): entry for entry in info_list}
    name = layout.dataset_name(task_id, naming_mode=options.naming_mode, task_name=info_list[0]["task_name"])
    final_dir = publish_root / name
    if fsio.retry_nfs(lambda: final_dir.exists()):
        if fsio.retry_nfs(lambda: (final_dir / "meta/info.json").is_file()):
            reporter.log(f"任务 {task_id} 已经发布在 {final_dir}，跳过。")
            return {"task_id": task_id, "dataset": str(final_dir), "status": "already_published"}
        raise ToolError(f"目标已存在但不是完整的数据集，拒绝覆盖：{final_dir}")

    work_dir = Path(work_root).resolve() / name
    streaming_dir = publish_root / f".{name}{_STREAM_SUFFIX}"
    state = _load_or_init_state(task_id, name, options, work_dir, streaming_dir, reporter)
    meta_path = work_dir / "stream_meta.json"
    journal_path = work_dir / "stream_journal.jsonl"

    # 预先读入共用 proprio_stats.tar 索引（整个过程只读一次，子进程直接按偏移读 h5）
    proprio_ids = layout.proprio_episode_ids(task_id, reporter)
    eligible_ids = set(info) & proprio_ids
    raw_obs_task_dir = layout.raw_root / "observations" / task_id
    raw_unpacked_ids = {n for n in fsio.listdir(raw_obs_task_dir) if n.isdigit()}
    obs_tars = sorted(layout.observation_tars(task_id))

    processed_ids: set[str] = (
        {str(e["episode_id"]) for e in state["completed"]}
        | {str(e["episode_id"]) for e in state["skipped"]}
    )
    skipped_ids: set[str] = {str(e["episode_id"]) for e in state["skipped"]}
    yielded_ids: set[str] = set()
    total_hint = max(len(eligible_ids), len(processed_ids))
    if options.max_episodes is not None:
        total_hint = min(total_hint, options.max_episodes)

    reporter.log(
        f"任务 {task_id} → {name}：归档 {len(obs_tars)} 个，源盘已展开 {len(raw_unpacked_ids)} 集，"
        f"task_info∩proprio 候选 {len(eligible_ids)} 集，本地并发 {options.workers}。"
    )

    def _record_skip(ep_id: str, reason: str) -> None:
        if ep_id in skipped_ids:
            return
        skipped_ids.add(ep_id)
        processed_ids.add(ep_id)
        item = {"episode_id": ep_id, "reason": reason}
        state["skipped"].append(item)
        _append_journal(journal_path, {"op": "skip", "item": item})

    def _record_ineligible(ep_id: str) -> None:
        reasons = []
        if ep_id not in info:
            reasons.append("task_info 里没有这一集")
        if ep_id not in proprio_ids:
            reasons.append("没有本体感知文件")
        if reasons:
            _record_skip(ep_id, "；".join(reasons))

    extract_root = work_dir / "tmp_extract"
    stage_root = work_dir / "tmp_stage"
    extract_root.mkdir(parents=True, exist_ok=True)
    stage_root.mkdir(parents=True, exist_ok=True)

    # 限制同时驻留本地 NVMe 与内存队列的集数（workers=1 时严格 1 集；多核时 workers+2 既喂满 CPU 又压低峰值内存）
    max_in_flight = 1 if options.workers <= 1 else options.workers + 2
    pending: collections.deque[_PendingEpisode] = collections.deque()
    schema_cache: dict = {}
    candidates_started = len(
        [e for e in state["completed"] if str(e["episode_id"]) in eligible_ids]
    ) + len([e for e in state["skipped"] if str(e["episode_id"]) in eligible_ids])

    def _cleanup_item(item: _PendingEpisode) -> None:
        shutil.rmtree(item.stage_dir, ignore_errors=True)
        if item.cleanup_obs_dir is not None:
            shutil.rmtree(item.cleanup_obs_dir, ignore_errors=True)

    def _commit_one(item: _PendingEpisode) -> None:
        try:
            result = item.future.result()
            ep_id = item.episode_id
            if result.get("infra_error"):
                raise ToolError(
                    f"任务 {task_id} episode {ep_id} 遇到存储/NFS I/O 异常：{result.get('error')}。"
                    "已保留 NAS 上已上传的进度，排查后直接重跑同一命令即可续跑。"
                )
            if not result["ok"]:
                reason = "；".join(result.get("problems") or ["未知错误"])
                _record_skip(ep_id, reason)
                reporter.log(f"  [任务 {task_id}] 跳过原集 {ep_id}：{reason}")
                reporter.progress("stream", len(state["completed"]) + len(state["skipped"]), total_hint, task_id=task_id)
                return

            if state["signature"] is None:
                state["signature"] = result["signature"]
                state["video_formats"] = result["video_formats"]
                state["depth_shape"] = result["depth_shape"]
                _write_meta(meta_path, state)
            elif result["signature"] != state["signature"]:
                _record_skip(ep_id, "维度、分辨率或视频编码与本任务首个合格 episode 不一致")
                reporter.log(f"  [任务 {task_id}] 跳过原集 {ep_id}：维度/分辨率/视频编码与前集不一致")
                reporter.progress("stream", len(state["completed"]) + len(state["skipped"]), total_hint, task_id=task_id)
                return

            ep_idx, ep_bytes, journal_rec = _build_and_upload_episode(
                result=result,
                state=state,
                info=info,
                options=options,
                stage_dir=item.stage_dir,
                work_dir=work_dir,
                streaming_dir=streaming_dir,
                publish_root=publish_root,
                verify_hash=verify_hash,
                schema_cache=schema_cache,
            )
            processed_ids.add(ep_id)
            _append_journal(journal_path, journal_rec)
            trim_note = (
                f"，裁剪 {int(result['raw_length']) - int(result['length'])} 帧"
                if result.get("trimmed") else ""
            )
            reporter.log(
                f"  [任务 {task_id}] 已传 NAS：ep {ep_idx}（原 {ep_id}，{result['length']} 帧{trim_note}，"
                f"{fsio.human(ep_bytes)}）| 累计 {len(state['completed'])} 合格 / {len(state['skipped'])} 跳过"
            )
            reporter.progress("stream", len(state["completed"]) + len(state["skipped"]), total_hint, task_id=task_id)
        finally:
            _cleanup_item(item)

    def _drain_ready() -> None:
        while pending and pending[0].future.done():
            _commit_one(pending.popleft())

    def _drain_all() -> None:
        while pending:
            _commit_one(pending.popleft())

    def _submit_episode(pool: ProcessPoolExecutor, ep_id: str, obs_dir: Path, cleanup_obs: bool) -> bool:
        nonlocal candidates_started
        if options.max_episodes is not None and candidates_started >= options.max_episodes:
            if cleanup_obs:
                shutil.rmtree(obs_dir, ignore_errors=True)
            return False
        yielded_ids.add(ep_id)
        candidates_started += 1
        _drain_ready()
        while len(pending) >= max_in_flight:
            _commit_one(pending.popleft())
        ref = layout.proprio_ref(task_id, ep_id)
        stage_dir = stage_root / ep_id
        job = {
            "episode_id": ep_id,
            "obs_dir": str(obs_dir),
            "proprio": ref.to_dict() if ref is not None else None,
            "robot": options.robot,
            "with_depth": not options.skip_depth,
            "trim": options.trim,
            "stats_frames": options.stats_frames,
            "stage_dir": str(stage_dir),
        }
        future = pool.submit(_prepare_episode_worker, job)
        pending.append(_PendingEpisode(ep_id, future, stage_dir, obs_dir if cleanup_obs else None))
        return True

    completed_tars = set(state["completed_tars"])
    capped = False
    try:
        with ProcessPoolExecutor(
            options.workers,
            mp_context=get_context("spawn"),
            max_tasks_per_child=_WORKER_MAX_TASKS,
        ) as pool:
            for tar_idx, tar_path in enumerate(obs_tars, 1):
                if capped:
                    break
                if tar_path.name in completed_tars:
                    continue
                reporter.log(f"任务 {task_id}：流式读取归档 {tar_idx}/{len(obs_tars)} {tar_path.name} ...")
                for ep_id, obs_dir, cleanup_obs in _iter_tar_episodes(
                    tar_path=tar_path,
                    raw_obs_task_dir=raw_obs_task_dir,
                    extract_root=extract_root,
                    skip_depth=options.skip_depth,
                    robot=options.robot,
                    processed_ids=processed_ids,
                    yielded_ids=yielded_ids,
                    eligible_ids=eligible_ids,
                    ineligible_cb=_record_ineligible,
                ):
                    if not _submit_episode(pool, ep_id, obs_dir, cleanup_obs):
                        capped = True
                        break
                # 必须排空本归档全部在途 episode 并落盘 NAS，才标记 completed_tars，防中断丢尾集
                _drain_all()
                if not capped:
                    state["completed_tars"].append(tar_path.name)
                    completed_tars.add(tar_path.name)
                    _append_journal(journal_path, {"op": "tar_done", "name": tar_path.name})

            if not capped:
                remaining_raw = sorted(raw_unpacked_ids - processed_ids - yielded_ids, key=int)
                if remaining_raw:
                    reporter.log(f"任务 {task_id}：处理源盘已展开目录（剩余 {len(remaining_raw)} 集）...")
                for ep_id in remaining_raw:
                    if ep_id not in eligible_ids:
                        _record_ineligible(ep_id)
                        continue
                    if not _submit_episode(pool, ep_id, raw_obs_task_dir / ep_id, cleanup_obs=False):
                        capped = True
                        break
                _drain_all()
    finally:
        # 无论成功、异常还是 Ctrl+C，都立即清空本地临时解压/暂存目录；保留 ep_meta 与断点用于续跑
        for item in pending:
            item.future.cancel()
            _cleanup_item(item)
        shutil.rmtree(extract_root, ignore_errors=True)
        shutil.rmtree(stage_root, ignore_errors=True)

    # 非 --max-episodes 截断时，把既不在归档也不在展开目录里的缺失集记入 skipped（与 convert 对齐）
    if not capped:
        for ep_id in sorted((set(info) | proprio_ids) - processed_ids, key=int):
            reasons = []
            if ep_id not in info:
                reasons.append("task_info 里没有这一集")
            reasons.append("没有观测目录")
            if ep_id not in proprio_ids:
                reasons.append("没有本体感知文件")
            _record_skip(ep_id, "；".join(reasons))

    return _finalize_task(
        task_id=task_id,
        state=state,
        options=options,
        work_dir=work_dir,
        streaming_dir=streaming_dir,
        final_dir=final_dir,
        reporter=reporter,
        verify_hash=verify_hash,
    )
