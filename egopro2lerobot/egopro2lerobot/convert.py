"""单条 EgoSuite MCAP -> 官方 LeRobot v3.0 单 episode 目录的无损转换引擎。

核心设计：
- 对源 MCAP 只读，单遍流式扫描（open_ro_seq + 读完驱逐页缓存），绝不改动源盘。
- 4 路 H.264 通过 ffmpeg `-c:v copy -threads 1` 无损 remux，显式写入精确有理数 FPS 与 timescale
  以绕过源 H.264 VUI 的 2x tick_rate 偏差；ffmpeg stderr 写暂存小文件防管道死锁，成功即删。
- 状态张量按 4,096 帧分批零拷贝封装为 fixed_size_list Arrow 数组写入 Parquet，压低峰值内存。
- 输出目录严格只包含官方 EgoProDemo 文件，不写入多余溯源或指纹 sidecar。
"""

from __future__ import annotations

import fractions
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from mcap.reader import make_reader
from mcap_protobuf.decoder import DecoderFactory

from . import fsio, schema

# 按 4,096 帧分批写 Parquet row group，兼顾压缩率与超长 episode 内存上限
_PARQUET_BATCH_FRAMES = 4096


@dataclass(frozen=True)
class ConvertResult:
    """单条 MCAP 转换结果摘要。

    Attributes:
        source_mcap: 源 MCAP 绝对路径。
        output_dir: 产物目录路径（可能为最终目录或暂存目录）。
        task_dir_name: 输出路径使用的任务目录名（默认沿用源 MCAP 父目录名）。
        task_name: 写入 meta/tasks.parquet 与 meta/episodes 的任务名。
        file_uuid: 源 MCAP 文件名 stem（用作 episode 目录名）。
        episode_uuid: 写入 meta/episodes 的 episode_uuid（来自 /session/metadata，缺省回退 file_uuid）。
        has_body_pose: 是否包含 /pose/body（EgoProStandard-body 为 True，EgoProStandard 为 False）。
        fps: 写入 meta/info.json 和视频时间基的帧率（Hz）。
        total_frames: 总帧数。
        hand_bad_frame_count: 手部坏帧去重帧数。
        hand_bad_reason_counts: 按原因汇总的手部坏帧计次（左右手分别计次，与官方一致）。
        hand_bad_max_streak: 最长连续手部坏帧段长度。
        elapsed_s: 本条转换耗时（秒，monotonic）。
        source_bytes: 源 MCAP 字节数。
        output_bytes: 输出目录总字节数。
        skipped_reason: 若命中可选坏帧过滤阈值则记录跳过原因，否则为 None。
    """

    source_mcap: Path
    output_dir: Path
    task_dir_name: str
    task_name: str
    file_uuid: str
    episode_uuid: str
    has_body_pose: bool
    fps: float
    total_frames: int
    hand_bad_frame_count: int
    hand_bad_reason_counts: dict[str, int]
    hand_bad_max_streak: int
    elapsed_s: float
    source_bytes: int
    output_bytes: int
    skipped_reason: str | None = None


def _clean_json_number(value: float) -> int | float:
    """整值浮点数转为 int，保持与官方 annotation.json 表现一致。"""
    fval = float(value)
    return int(fval) if fval.is_integer() else fval


def _parse_fps(meta_msg: Any | None, total_frames: int, start_ns: int, end_ns: int) -> float:
    """优先取 /session/metadata 中 RGB 相机的官方声明帧率，缺失时按起止时间戳推算。"""
    if meta_msg is not None:
        for dev in getattr(meta_msg, "devices", []):
            if getattr(dev, "modality", "") == "rgb" and getattr(dev, "fps", ""):
                try:
                    val = float(dev.fps)
                    if val > 0:
                        return val
                except ValueError:
                    pass
    dur_s = (end_ns - start_ns) / 1e9
    if dur_s > 0 and total_frames > 1:
        return round((total_frames - 1) / dur_s, 3)
    return 30.0


def fps_to_fraction(fps: float) -> fractions.Fraction:
    """将浮点帧率精确转为有理数分数（如 24.999 -> 24999/1000，30.0 -> 30/1）。"""
    text = f"{fps:.6f}".rstrip("0").rstrip(".") or str(fps)
    frac = fractions.Fraction(text)
    if frac.numerator > 1_000_000:
        frac = frac.limit_denominator(10_000)
    return frac


def _extract_transforms(proto_msg: Any, expected_joints: int) -> tuple[np.ndarray, np.ndarray]:
    """提取多关节位姿的位置 (K, 3) 和四元数 (K, 4)（顺序 [qw, qx, qy, qz]）。"""
    transforms = proto_msg.transforms
    if len(transforms) != expected_joints:
        raise ValueError(f"姿态关节数不匹配：期望 {expected_joints}，实际 {len(transforms)}")
    pos = np.empty((expected_joints, 3), dtype=np.float32)
    quat = np.empty((expected_joints, 4), dtype=np.float32)
    for j, tf in enumerate(transforms):
        p = tf.pos
        q = tf.quat
        pos[j, 0] = p.x
        pos[j, 1] = p.y
        pos[j, 2] = p.z
        quat[j, 0] = q.w
        quat[j, 1] = q.x
        quat[j, 2] = q.y
        quat[j, 3] = q.z
    return pos, quat


def _extract_single_pose(proto_msg: Any) -> tuple[np.ndarray, np.ndarray]:
    """提取单刚体姿态位置 (3,) 与四元数 (4,)（顺序 [qw, qx, qy, qz]）。"""
    transforms = proto_msg.transforms
    if len(transforms) != 1:
        raise ValueError(f"单刚体姿态长度应为 1，实际 {len(transforms)}")
    tf = transforms[0]
    pos = np.array([tf.pos.x, tf.pos.y, tf.pos.z], dtype=np.float32)
    quat = np.array([tf.quat.w, tf.quat.x, tf.quat.y, tf.quat.z], dtype=np.float32)
    return pos, quat


def _extract_intrinsics_vec8(cal_msg: Any) -> list[float]:
    """从 CameraCalibration 提取 8 维 float32 内参 [fx, fy, cx, cy, k1, k2, p1, p2]。"""
    k_mat = list(cal_msg.K)
    if len(k_mat) < 9:
        raise ValueError(f"相机内参矩阵 K 长度不足 9：实际 {len(k_mat)}")
    fx, fy, cx, cy = float(k_mat[0]), float(k_mat[4]), float(k_mat[2]), float(k_mat[5])
    d_raw = [float(x) for x in list(cal_msg.D)[:4]]
    while len(d_raw) < 4:
        d_raw.append(0.0)
    arr = np.array([fx, fy, cx, cy, *d_raw], dtype=np.float32)
    return [float(x) for x in arr]


def _spawn_h264_remuxer(
    out_mp4: Path, fps: float, stderr_log: Path
) -> tuple[subprocess.Popen[bytes], IO[bytes]]:
    """启动单线程 ffmpeg 无损封装进程；stderr 写临时文件防管道死锁。"""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    frac = fps_to_fraction(fps)
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-threads",
        "1",
        "-fflags",
        "+genpts",
        "-r",
        f"{frac.numerator}/{frac.denominator}",
        "-f",
        "h264",
        "-i",
        "pipe:0",
        "-c:v",
        "copy",
        "-video_track_timescale",
        str(frac.numerator),
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]
    err_fp = stderr_log.open("wb")
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err_fp)
    except BaseException:
        err_fp.close()
        raise
    return proc, err_fp


def _terminate_remuxers(
    remuxers: dict[str, tuple[subprocess.Popen[bytes], IO[bytes], Path]],
) -> None:
    """确保异常/中断时所有 ffmpeg 子进程彻底退出并关闭文件句柄，绝不留僵尸进程。"""
    for proc, _, _ in remuxers.values():
        if proc.stdin is not None and not proc.stdin.closed:
            with suppress(OSError):
                proc.stdin.close()
        if proc.poll() is None:
            with suppress(OSError):
                proc.terminate()
    for proc, err_fp, log_path in remuxers.values():
        if proc.poll() is None:
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                with suppress(OSError):
                    proc.kill()
                with suppress(OSError):
                    proc.wait(timeout=2.0)
        with suppress(OSError):
            err_fp.close()
        with suppress(OSError):
            log_path.unlink(missing_ok=True)


def probe_video_stream(mp4_path: Path) -> dict[str, Any]:
    """用 ffprobe 读取封装后 MP4 的视频流元信息。"""
    raw = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_streams",
            "-of",
            "json",
            str(mp4_path),
        ]
    ).decode("utf-8")
    streams = json.loads(raw).get("streams", [])
    if not streams:
        raise RuntimeError(f"remux 产物缺少视频流：{mp4_path}")
    return streams[0]


def convert_episode_into_staging(
    mcap_path: Path,
    staging_dir: Path,
    *,
    task_dir_name: str | None = None,
    max_hand_bad_ratio: float | None = None,
    max_hand_bad_streak: int | None = None,
) -> ConvertResult:
    """将单条 MCAP 直接转换并校验写入已创建的本地暂存目录 staging_dir。

    staging_dir 内最终只保留官方 LeRobot v3.0 文件（无任何 .log 或 .tmp 残留）。
    如命中可选坏帧过滤阈值，返回 skipped_reason 非空的 ConvertResult 并清空 staging_dir。
    """
    t0 = time.monotonic()
    mcap_path = mcap_path.resolve()
    if not mcap_path.is_file():
        raise FileNotFoundError(f"源 MCAP 文件不存在：{mcap_path}")

    source_bytes = fsio.retry_nfs(lambda: mcap_path.stat().st_size, refresh_path=mcap_path)
    if source_bytes <= 0:
        raise ValueError(f"源 MCAP 为空文件（0 字节）：{mcap_path}")

    # 1. 读 MCAP 尾部 summary 索引与单条 /session/metadata（毫秒级，只读 1 个 chunk）
    with fsio.open_ro_seq(mcap_path, buffer_size=1024 * 1024, evict_on_close=False) as f:
        reader = make_reader(f, decoder_factories=[DecoderFactory()])
        summary = reader.get_summary()
        if summary is None or summary.statistics is None:
            raise ValueError(f"MCAP 缺少 summary/statistics 索引（可能未写完整）：{mcap_path}")

        topic_counts: dict[str, int] = {
            ch.topic: summary.statistics.channel_message_counts.get(cid, 0)
            for cid, ch in summary.channels.items()
        }

        required_topics = [
            *(spec[2] for spec in schema.CAMERA_SPECS),
            *(spec[3] for spec in schema.CAMERA_SPECS),
            *schema.CORE_POSE_TOPICS,
            "/annotation/bad_frame/pose/hand",
        ]
        missing = [t for t in required_topics if topic_counts.get(t, 0) <= 0]
        if missing:
            raise ValueError(f"MCAP 缺少必要主题 {missing}：{mcap_path}")

        has_body_pose = topic_counts.get("/pose/body", 0) > 0
        has_upper_bad = topic_counts.get("/annotation/bad_frame/pose/upper_body", 0) > 0
        has_lower_bad = topic_counts.get("/annotation/bad_frame/pose/lower_body", 0) > 0

        aligned_topics = [
            *(spec[2] for spec in schema.CAMERA_SPECS),
            *schema.CORE_POSE_TOPICS,
            "/annotation/bad_frame/pose/hand",
        ]
        if has_body_pose:
            aligned_topics.append("/pose/body")
        if has_upper_bad:
            aligned_topics.append("/annotation/bad_frame/pose/upper_body")
        if has_lower_bad:
            aligned_topics.append("/annotation/bad_frame/pose/lower_body")

        frame_counts = {t: topic_counts[t] for t in aligned_topics}
        unique_counts = set(frame_counts.values())
        if len(unique_counts) != 1:
            raise ValueError(f"MCAP 核心流帧数不一致：{frame_counts}")
        total_frames = next(iter(unique_counts))

        meta_msg = None
        if topic_counts.get("/session/metadata", 0) > 0:
            for _, _, _, pm in reader.iter_decoded_messages(topics=["/session/metadata"]):
                meta_msg = pm
                break

    fps = _parse_fps(
        meta_msg,
        total_frames,
        summary.statistics.message_start_time,
        summary.statistics.message_end_time,
    )
    task_info = getattr(meta_msg, "task_info", None) if meta_msg is not None else None
    operator_msg = getattr(meta_msg, "operator", None) if meta_msg is not None else None

    resolved_task_dir = task_dir_name or mcap_path.parent.name
    task_name = (
        (getattr(task_info, "task_name", "") if task_info is not None else "") or resolved_task_dir
    )
    meta_task_desc = getattr(task_info, "task_description", "") if task_info is not None else ""
    file_uuid = mcap_path.stem
    episode_uuid = (
        getattr(task_info, "episode_uuid", "") if task_info is not None else ""
    ) or file_uuid
    environment_id = getattr(task_info, "environment_id", "") if task_info is not None else ""
    scene_id = getattr(task_info, "scene_id", "") if task_info is not None else ""
    operator_id = getattr(operator_msg, "operator_id", "") if operator_msg is not None else ""

    staging_dir.mkdir(parents=True, exist_ok=True)
    remuxers: dict[str, tuple[subprocess.Popen[bytes], IO[bytes], Path]] = {}

    try:
        video_out_paths: dict[str, Path] = {}
        video_topic_to_cam: dict[str, str] = {}
        intr_topic_to_cam: dict[str, str] = {}

        for cam_name, video_key, vid_topic, intr_topic in schema.CAMERA_SPECS:
            vp = staging_dir / "videos" / video_key / "chunk-000" / "file-000.mp4"
            err_log = staging_dir / f".ffmpeg_{cam_name}.log"
            proc, err_fp = _spawn_h264_remuxer(vp, fps, err_log)
            remuxers[cam_name] = (proc, err_fp, err_log)
            video_out_paths[cam_name] = vp
            video_topic_to_cam[vid_topic] = cam_name
            intr_topic_to_cam[intr_topic] = cam_name

        # 预分配全部 float32 状态缓冲（每帧约 1.26 KB，3600 帧仅 ~4.5 MB）
        hand_left_pos = np.empty((total_frames, 21, 3), dtype=np.float32)
        hand_left_rot = np.empty((total_frames, 21, 4), dtype=np.float32)
        hand_right_pos = np.empty((total_frames, 21, 3), dtype=np.float32)
        hand_right_rot = np.empty((total_frames, 21, 4), dtype=np.float32)
        body_pos = np.empty((total_frames, 22, 3), dtype=np.float32) if has_body_pose else None
        body_rot = np.empty((total_frames, 22, 4), dtype=np.float32) if has_body_pose else None
        head_pos = np.empty((total_frames, 1, 3), dtype=np.float32)
        head_rot = np.empty((total_frames, 1, 4), dtype=np.float32)
        head_lcam_pos = np.empty((total_frames, 3), dtype=np.float32)
        head_lcam_rot = np.empty((total_frames, 4), dtype=np.float32)
        head_rcam_pos = np.empty((total_frames, 3), dtype=np.float32)
        head_rcam_rot = np.empty((total_frames, 4), dtype=np.float32)

        cursors: dict[str, int] = {t: 0 for t in aligned_topics}
        cam_resolutions: dict[str, tuple[int, int]] = {}
        cam_intrinsics: dict[str, list[float]] = {}
        hand_bad_details: list[dict[str, Any]] = []
        upper_bad_details: list[dict[str, Any]] = []
        lower_bad_details: list[dict[str, Any]] = []
        semantic_segments_raw: list[tuple[int, str, dict[str, Any]]] = []

        read_topics = list(aligned_topics) + list(intr_topic_to_cam.keys())
        if topic_counts.get("/annotation/semantic_segments", 0) > 0:
            read_topics.append("/annotation/semantic_segments")

        # 2. 单遍顺序流式读取（结束后自动驱逐源 MCAP 的 Linux 页缓存）
        with fsio.open_ro_seq(mcap_path, evict_on_close=True) as f:
            reader = make_reader(f, decoder_factories=[DecoderFactory()])
            for _, channel, _, proto_msg in reader.iter_decoded_messages(topics=read_topics):
                topic = channel.topic

                if topic in video_topic_to_cam:
                    cam_name = video_topic_to_cam[topic]
                    proc, _, _ = remuxers[cam_name]
                    assert proc.stdin is not None
                    proc.stdin.write(proto_msg.data)
                    cursors[topic] += 1
                    continue

                if topic in intr_topic_to_cam:
                    cam_name = intr_topic_to_cam[topic]
                    if cam_name not in cam_intrinsics:
                        cam_intrinsics[cam_name] = _extract_intrinsics_vec8(proto_msg)
                        cam_resolutions[cam_name] = (int(proto_msg.height), int(proto_msg.width))
                    continue

                if topic == "/pose/left_hand":
                    idx = cursors[topic]
                    hand_left_pos[idx], hand_left_rot[idx] = _extract_transforms(proto_msg, 21)
                    cursors[topic] = idx + 1
                elif topic == "/pose/right_hand":
                    idx = cursors[topic]
                    hand_right_pos[idx], hand_right_rot[idx] = _extract_transforms(proto_msg, 21)
                    cursors[topic] = idx + 1
                elif topic == "/pose/body":
                    idx = cursors[topic]
                    assert body_pos is not None and body_rot is not None
                    body_pos[idx], body_rot[idx] = _extract_transforms(proto_msg, 22)
                    cursors[topic] = idx + 1
                elif topic == "/pose/head":
                    idx = cursors[topic]
                    head_pos[idx], head_rot[idx] = _extract_transforms(proto_msg, 1)
                    cursors[topic] = idx + 1
                elif topic == "/pose/headcam":
                    idx = cursors[topic]
                    head_lcam_pos[idx], head_lcam_rot[idx] = _extract_single_pose(proto_msg)
                    cursors[topic] = idx + 1
                elif topic == "/pose/right_eye_cam":
                    idx = cursors[topic]
                    head_rcam_pos[idx], head_rcam_rot[idx] = _extract_single_pose(proto_msg)
                    cursors[topic] = idx + 1
                elif topic == "/annotation/bad_frame/pose/hand":
                    idx = cursors[topic]
                    entry = schema.parse_hand_bad_frame(idx, proto_msg)
                    if entry is not None:
                        hand_bad_details.append(entry)
                    cursors[topic] = idx + 1
                elif topic == "/annotation/bad_frame/pose/upper_body":
                    idx = cursors[topic]
                    if getattr(proto_msg, "is_bad", False):
                        upper_bad_details.append(
                            {"frame": int(idx), "bad_reason": [str(x) for x in proto_msg.problem_type]}
                        )
                    cursors[topic] = idx + 1
                elif topic == "/annotation/bad_frame/pose/lower_body":
                    idx = cursors[topic]
                    if getattr(proto_msg, "is_bad", False):
                        lower_bad_details.append(
                            {"frame": int(idx), "bad_reason": [str(x) for x in proto_msg.problem_type]}
                        )
                    cursors[topic] = idx + 1
                elif topic == "/annotation/semantic_segments":
                    seg = proto_msg.segment
                    order_key = int(getattr(proto_msg.header, "count", len(semantic_segments_raw)))
                    semantic_segments_raw.append(
                        (
                            order_key,
                            str(getattr(proto_msg, "task_description", "")),
                            {
                                "description": str(seg.subtask_description),
                                "end_time": _clean_json_number(seg.end_time),
                                "start_time": _clean_json_number(seg.start_time),
                            },
                        )
                    )

        # 3. 关闭 4 路 ffmpeg stdin、等待封装落盘并删除临时日志 + ffprobe 校验
        for proc, _, _ in remuxers.values():
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()

        expected_frac = fps_to_fraction(fps)
        expected_rate_str = f"{expected_frac.numerator}/{expected_frac.denominator}"
        for cam_name, (proc, err_fp, err_log) in remuxers.items():
            rc = proc.wait()
            err_fp.close()
            err_text = err_log.read_text(encoding="utf-8", errors="replace").strip() if err_log.exists() else ""
            err_log.unlink(missing_ok=True)
            if rc != 0:
                raise RuntimeError(f"ffmpeg remux 失败（{cam_name}, rc={rc}）：{err_text}")
            vstream = probe_video_stream(video_out_paths[cam_name])
            nb_frames = int(vstream.get("nb_frames", -1))
            if nb_frames != total_frames:
                raise RuntimeError(
                    f"视频帧数不一致（{cam_name}）：期望 {total_frames}，实际 {nb_frames}"
                )
            if vstream.get("r_frame_rate") != expected_rate_str:
                raise RuntimeError(
                    f"视频帧率不一致（{cam_name}）：期望 {expected_rate_str}，实际 {vstream.get('r_frame_rate')}"
                )
            if int(vstream.get("has_b_frames", 0)) != 0:
                raise RuntimeError(f"无损 remux 产物出现非零 B 帧（{cam_name}）")
            if cam_name not in cam_resolutions:
                cam_resolutions[cam_name] = (int(vstream["height"]), int(vstream["width"]))
        remuxers.clear()

        bad_cursors = {t: c for t, c in cursors.items() if c != total_frames}
        if bad_cursors:
            raise ValueError(f"流式读取帧数与 summary 不符：{bad_cursors}（期望 {total_frames}）")

        # 可选坏帧阈值检查（默认关闭；命中时放弃本次暂存并返回跳过摘要）
        reason_counter: Counter[str] = Counter()
        for item in hand_bad_details:
            if item["left_bad_reason"]:
                reason_counter[item["left_bad_reason"]] += 1
            if item["right_bad_reason"]:
                reason_counter[item["right_bad_reason"]] += 1
        hand_bad_reason_counts = dict(sorted(reason_counter.items()))
        hand_bad_frame_count = len(hand_bad_details)
        max_streak = schema.longest_bad_streak(hand_bad_details)
        bad_ratio = hand_bad_frame_count / total_frames

        skip_reasons: list[str] = []
        if max_hand_bad_ratio is not None and bad_ratio > max_hand_bad_ratio:
            skip_reasons.append(f"手部坏帧占比 {bad_ratio:.4f} > 阈值 {max_hand_bad_ratio:.4f}")
        if max_hand_bad_streak is not None and max_streak > max_hand_bad_streak:
            skip_reasons.append(f"最长连续手部坏帧 {max_streak} > 阈值 {max_hand_bad_streak}")
        if skip_reasons:
            shutil.rmtree(staging_dir, ignore_errors=True)
            return ConvertResult(
                source_mcap=mcap_path,
                output_dir=staging_dir,
                task_dir_name=resolved_task_dir,
                task_name=task_name,
                file_uuid=file_uuid,
                episode_uuid=episode_uuid,
                has_body_pose=has_body_pose,
                fps=fps,
                total_frames=total_frames,
                hand_bad_frame_count=hand_bad_frame_count,
                hand_bad_reason_counts=hand_bad_reason_counts,
                hand_bad_max_streak=max_streak,
                elapsed_s=time.monotonic() - t0,
                source_bytes=source_bytes,
                output_bytes=0,
                skipped_reason="；".join(skip_reasons),
            )

        # 4. 校验数值有限性并按 4,096 帧分批零拷贝写出 data/chunk-000/file-000.parquet
        frame_indices = np.arange(total_frames, dtype=np.int64)
        timestamps = (frame_indices.astype(np.float64) / float(fps)).astype(np.float32)
        episode_indices = np.zeros(total_frames, dtype=np.int64)
        task_indices = np.zeros(total_frames, dtype=np.int64)

        scalar_arrays: dict[str, np.ndarray] = {
            "timestamp": timestamps,
            "frame_index": frame_indices,
            "episode_index": episode_indices,
            "index": frame_indices,
            "task_index": task_indices,
        }
        state_order = schema.state_order_for(has_body_pose)
        state_arrays: dict[str, np.ndarray] = {
            "observation.state.hand_left_world": hand_left_pos,
            "observation.state.hand_left_world_rotation": hand_left_rot,
            "observation.state.hand_right_world": hand_right_pos,
            "observation.state.hand_right_world_rotation": hand_right_rot,
            "observation.state.head_world": head_pos,
            "observation.state.head_world_rotation": head_rot,
            "observation.state.head_left_camera_position": head_lcam_pos,
            "observation.state.head_left_camera_rotation": head_lcam_rot,
            "observation.state.head_right_camera_position": head_rcam_pos,
            "observation.state.head_right_camera_rotation": head_rcam_rot,
        }
        if has_body_pose:
            assert body_pos is not None and body_rot is not None
            state_arrays["observation.state.body_world"] = body_pos
            state_arrays["observation.state.body_world_rotation"] = body_rot

        for sk in state_order:
            if not np.all(np.isfinite(state_arrays[sk])):
                raise ValueError(f"状态列 {sk} 包含 NaN/Inf：{mcap_path}")

        data_schema = schema.data_arrow_schema(has_body_pose)
        data_parquet_path = staging_dir / "data" / "chunk-000" / "file-000.parquet"
        data_parquet_path.parent.mkdir(parents=True, exist_ok=True)
        with pq.ParquetWriter(data_parquet_path, data_schema, compression="snappy") as writer:
            for start in range(0, total_frames, _PARQUET_BATCH_FRAMES):
                stop = min(start + _PARQUET_BATCH_FRAMES, total_frames)
                cols: list[pa.Array] = [
                    pa.array(timestamps[start:stop], type=pa.float32()),
                    pa.array(frame_indices[start:stop], type=pa.int64()),
                    pa.array(episode_indices[start:stop], type=pa.int64()),
                    pa.array(frame_indices[start:stop], type=pa.int64()),
                    pa.array(task_indices[start:stop], type=pa.int64()),
                ]
                for sk in state_order:
                    cols.append(schema.make_fixed_size_array(state_arrays[sk][start:stop]))
                writer.write_table(pa.Table.from_arrays(cols, schema=data_schema))

        # 5. 写出 meta/info.json、meta/tasks.parquet、meta/stats.json、meta/episodes/chunk-000/file-000.parquet
        meta_dir = staging_dir / "meta"
        meta_dir.mkdir(parents=True, exist_ok=True)

        info_obj: dict[str, Any] = {
            "codebase_version": "v3.0",
            "robot_type": None,
            "total_episodes": 1,
            "total_frames": int(total_frames),
            "total_tasks": 1,
            "chunks_size": 1000,
            "data_files_size_in_mb": 100,
            "video_files_size_in_mb": 200,
            "fps": float(fps),
            "splits": {"train": "0:1"},
            "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
            "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
            "features": schema.build_features_dict(has_body_pose, fps, cam_resolutions),
        }
        (meta_dir / "info.json").write_text(
            json.dumps(info_obj, indent=4, ensure_ascii=False), encoding="utf-8"
        )

        tasks_df = pd.DataFrame({"task_index": [0]}, index=pd.Index([task_name], name="task"))
        tasks_df.to_parquet(meta_dir / "tasks.parquet")

        stats = schema.compute_official_stats(scalar_arrays, state_arrays, state_order, total_frames)
        (meta_dir / "stats.json").write_text(
            json.dumps(stats, indent=4, ensure_ascii=False), encoding="utf-8"
        )

        episodes_table = schema.build_episodes_table(
            task_name=task_name,
            total_frames=total_frames,
            fps=fps,
            hand_bad_frame_count=hand_bad_frame_count,
            hand_bad_reason_counts=hand_bad_reason_counts,
            stats=stats,
            state_order=state_order,
            camera_intrinsics=cam_intrinsics,
            episode_uuid=episode_uuid,
            environment_id=environment_id,
            scene_id=scene_id,
            operator_id=operator_id,
        )
        ep_parquet_path = meta_dir / "episodes" / "chunk-000" / "file-000.parquet"
        ep_parquet_path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(episodes_table, ep_parquet_path)

        # 6. 写出官方附属 JSON：annotation.json、bad_frame_ratio.json（不写任何额外溯源文件）
        semantic_segments_raw.sort(key=lambda x: x[0])
        ep_desc = ""
        subtask_annotations: list[dict[str, Any]] = []
        for idx_1, (_, tdesc, seg_dict) in enumerate(semantic_segments_raw, start=1):
            if not ep_desc and tdesc:
                ep_desc = tdesc
            subtask_annotations.append(
                {
                    "description": seg_dict["description"],
                    "end_time": seg_dict["end_time"],
                    "start_time": seg_dict["start_time"],
                    "subtask_id": f"ST_{idx_1:02d}",
                }
            )
        if not ep_desc:
            ep_desc = meta_task_desc

        (staging_dir / "annotation.json").write_text(
            json.dumps(
                {"episode_description": ep_desc, "subtask_annotations": subtask_annotations},
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        fullbody_map: dict[int, list[str]] = {}
        for src_list in (upper_bad_details, lower_bad_details):
            for entry in src_list:
                f_idx = entry["frame"]
                bucket = fullbody_map.setdefault(f_idx, [])
                for reason in entry["bad_reason"]:
                    if reason not in bucket:
                        bucket.append(reason)
        fullbody_bad_details = [
            {"frame": f_idx, "bad_reason": fullbody_map[f_idx]}
            for f_idx in sorted(fullbody_map.keys())
        ]

        (staging_dir / "bad_frame_ratio.json").write_text(
            json.dumps(
                {
                    "total_frames": int(total_frames),
                    "hand_bad_frame_details": hand_bad_details,
                    "upperbody_bad_frame_details": upper_bad_details,
                    "lowerbody_bad_frame_details": lower_bad_details,
                    "fullbody_bad_frame_details": fullbody_bad_details,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        return ConvertResult(
            source_mcap=mcap_path,
            output_dir=staging_dir,
            task_dir_name=resolved_task_dir,
            task_name=task_name,
            file_uuid=file_uuid,
            episode_uuid=episode_uuid,
            has_body_pose=has_body_pose,
            fps=fps,
            total_frames=total_frames,
            hand_bad_frame_count=hand_bad_frame_count,
            hand_bad_reason_counts=hand_bad_reason_counts,
            hand_bad_max_streak=max_streak,
            elapsed_s=time.monotonic() - t0,
            source_bytes=source_bytes,
            output_bytes=fsio.tree_size(staging_dir),
        )
    except BaseException:
        _terminate_remuxers(remuxers)
        raise
    finally:
        # 归还 PyArrow/glibc 堆内存，压低常驻 RSS
        fsio.trim_process_memory()


def convert_episode(
    mcap_path: Path,
    output_root: Path,
    *,
    overwrite: bool = False,
    task_dir_name: str | None = None,
    max_hand_bad_ratio: float | None = None,
    max_hand_bad_streak: int | None = None,
) -> ConvertResult:
    """将单条 MCAP 原子转换到 `<output_root>/<原任务目录名>/<mcap文件名>/`。"""
    mcap_path = mcap_path.resolve()
    resolved_task_dir = task_dir_name or mcap_path.parent.name
    file_uuid = mcap_path.stem
    task_out = output_root / resolved_task_dir
    final_dir = task_out / file_uuid

    if fsio.retry_nfs(lambda: final_dir.exists(), refresh_path=final_dir) and not overwrite:
        raise FileExistsError(f"目标目录已存在（如需覆盖请传 --overwrite）：{final_dir}")

    fsio.retry_nfs(lambda: task_out.mkdir(parents=True, exist_ok=True), refresh_path=task_out)
    staging_dir = Path(tempfile.mkdtemp(prefix=f".{file_uuid}.partial-", dir=str(task_out)))
    try:
        res = convert_episode_into_staging(
            mcap_path,
            staging_dir,
            task_dir_name=resolved_task_dir,
            max_hand_bad_ratio=max_hand_bad_ratio,
            max_hand_bad_streak=max_hand_bad_streak,
        )
        if res.skipped_reason is not None:
            return res
        if overwrite and fsio.retry_nfs(lambda: final_dir.exists(), refresh_path=final_dir):
            shutil.rmtree(final_dir)
        fsio.atomic_publish_dir(staging_dir, final_dir)
        return ConvertResult(
            source_mcap=res.source_mcap,
            output_dir=final_dir,
            task_dir_name=res.task_dir_name,
            task_name=res.task_name,
            file_uuid=res.file_uuid,
            episode_uuid=res.episode_uuid,
            has_body_pose=res.has_body_pose,
            fps=res.fps,
            total_frames=res.total_frames,
            hand_bad_frame_count=res.hand_bad_frame_count,
            hand_bad_reason_counts=res.hand_bad_reason_counts,
            hand_bad_max_streak=res.hand_bad_max_streak,
            elapsed_s=res.elapsed_s,
            source_bytes=res.source_bytes,
            output_bytes=res.output_bytes,
        )
    except BaseException:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
