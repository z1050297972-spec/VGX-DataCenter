"""官方 EgoProDemo（LeRobot v3.0）数据契约、零拷贝 Arrow 封装与统计计算。"""

from __future__ import annotations

import json
from typing import Any

import numpy as np
import pyarrow as pa

LEFT_HAND_JOINTS: list[str] = [
    "leftWrist",
    "leftThumbMCP",
    "leftThumbPIP",
    "leftThumbDIP",
    "leftThumbTip",
    "leftIndexMCP",
    "leftIndexPIP",
    "leftIndexDIP",
    "leftIndexTip",
    "leftMiddleMCP",
    "leftMiddlePIP",
    "leftMiddleDIP",
    "leftMiddleTip",
    "leftRingMCP",
    "leftRingPIP",
    "leftRingDIP",
    "leftRingTip",
    "leftLittleMCP",
    "leftLittlePIP",
    "leftLittleDIP",
    "leftLittleTip",
]

RIGHT_HAND_JOINTS: list[str] = [
    "rightWrist",
    "rightThumbMCP",
    "rightThumbPIP",
    "rightThumbDIP",
    "rightThumbTip",
    "rightIndexMCP",
    "rightIndexPIP",
    "rightIndexDIP",
    "rightIndexTip",
    "rightMiddleMCP",
    "rightMiddlePIP",
    "rightMiddleDIP",
    "rightMiddleTip",
    "rightRingMCP",
    "rightRingPIP",
    "rightRingDIP",
    "rightRingTip",
    "rightLittleMCP",
    "rightLittlePIP",
    "rightLittleDIP",
    "rightLittleTip",
]

BODY_JOINTS: list[str] = [
    "Pelvis",
    "leftHip",
    "rightHip",
    "Spine1",
    "leftKnee",
    "rightKnee",
    "Spine2",
    "leftAnkle",
    "rightAnkle",
    "Spine3",
    "leftFoot",
    "rightFoot",
    "Neck",
    "leftCollar",
    "rightCollar",
    "Head",
    "leftShoulder",
    "rightShoulder",
    "leftElbow",
    "rightElbow",
    "leftWrist",
    "rightWrist",
]

HEAD_JOINTS: list[str] = ["Head"]
XYZ_NAMES: list[str] = ["x", "y", "z"]
QUAT_WXYZ_NAMES: list[str] = ["qw", "qx", "qy", "qz"]

# 4 路固定相机及 MCAP topic 映射（顺序严格对齐官方 meta/info.json 与 meta/episodes）
CAMERA_SPECS: tuple[tuple[str, str, str, str], ...] = (
    (
        "head_left",
        "observation.images.head_left",
        "/sensor/camera/head_left/video",
        "/sensor/camera/head_left/intrinsic",
    ),
    (
        "head_right",
        "observation.images.head_right",
        "/sensor/camera/head_right/video",
        "/sensor/camera/head_right/intrinsic",
    ),
    (
        "left_wrist",
        "observation.images.left_wrist",
        "/sensor/camera/left_wrist/video",
        "/sensor/camera/left_wrist/intrinsic",
    ),
    (
        "right_wrist",
        "observation.images.right_wrist",
        "/sensor/camera/right_wrist/video",
        "/sensor/camera/right_wrist/intrinsic",
    ),
)

CORE_POSE_TOPICS: tuple[str, ...] = (
    "/pose/left_hand",
    "/pose/right_hand",
    "/pose/head",
    "/pose/headcam",
    "/pose/right_eye_cam",
)

INDEX_FEATURE_KEYS: tuple[str, ...] = (
    "timestamp",
    "frame_index",
    "episode_index",
    "index",
    "task_index",
)

STATS_INDEX_ORDER: tuple[str, ...] = (
    "timestamp",
    "index",
    "episode_index",
    "frame_index",
    "task_index",
)


def state_order_for(has_body_pose: bool) -> list[str]:
    """返回与官方一致的状态列顺序（含 body 为 12 列，不含 body 为 10 列）。"""
    cols = [
        "observation.state.hand_left_world",
        "observation.state.hand_left_world_rotation",
        "observation.state.hand_right_world",
        "observation.state.hand_right_world_rotation",
    ]
    if has_body_pose:
        cols.extend(
            [
                "observation.state.body_world",
                "observation.state.body_world_rotation",
            ]
        )
    cols.extend(
        [
            "observation.state.head_world",
            "observation.state.head_world_rotation",
            "observation.state.head_left_camera_position",
            "observation.state.head_left_camera_rotation",
            "observation.state.head_right_camera_position",
            "observation.state.head_right_camera_rotation",
        ]
    )
    return cols


def data_arrow_schema(has_body_pose: bool) -> pa.Schema:
    """构造与官方 EgoProDemo data/chunk-000/file-000.parquet 完全一致的 Arrow Schema。"""
    f32 = pa.float32()
    vec3 = pa.list_(pa.field("element", f32), 3)
    vec4 = pa.list_(pa.field("element", f32), 4)
    fields = [
        pa.field("timestamp", f32),
        pa.field("frame_index", pa.int64()),
        pa.field("episode_index", pa.int64()),
        pa.field("index", pa.int64()),
        pa.field("task_index", pa.int64()),
        pa.field("observation.state.hand_left_world", pa.list_(pa.field("element", vec3), 21)),
        pa.field("observation.state.hand_left_world_rotation", pa.list_(pa.field("element", vec4), 21)),
        pa.field("observation.state.hand_right_world", pa.list_(pa.field("element", vec3), 21)),
        pa.field("observation.state.hand_right_world_rotation", pa.list_(pa.field("element", vec4), 21)),
    ]
    if has_body_pose:
        fields.extend(
            [
                pa.field("observation.state.body_world", pa.list_(pa.field("element", vec3), 22)),
                pa.field("observation.state.body_world_rotation", pa.list_(pa.field("element", vec4), 22)),
            ]
        )
    fields.extend(
        [
            pa.field("observation.state.head_world", pa.list_(pa.field("element", vec3), 1)),
            pa.field("observation.state.head_world_rotation", pa.list_(pa.field("element", vec4), 1)),
            pa.field("observation.state.head_left_camera_position", vec3),
            pa.field("observation.state.head_left_camera_rotation", vec4),
            pa.field("observation.state.head_right_camera_position", vec3),
            pa.field("observation.state.head_right_camera_rotation", vec4),
        ]
    )
    return pa.schema(fields)


def make_fixed_size_array(arr: np.ndarray) -> pa.Array:
    """零拷贝将连续 float32 numpy 数组封装为 fixed_size_list Arrow 数组，避免 Python list 内存膨胀。"""
    if arr.dtype != np.float32:
        arr = arr.astype(np.float32, copy=False)
    arr = np.ascontiguousarray(arr)
    if arr.ndim == 2:
        d0 = arr.shape[1]
        flat = pa.array(arr.reshape(-1), type=pa.float32())
        return pa.FixedSizeListArray.from_arrays(
            flat, type=pa.list_(pa.field("element", pa.float32()), d0)
        )
    if arr.ndim == 3:
        k_dim, d_dim = arr.shape[1], arr.shape[2]
        flat = pa.array(arr.reshape(-1), type=pa.float32())
        inner_type = pa.list_(pa.field("element", pa.float32()), d_dim)
        inner = pa.FixedSizeListArray.from_arrays(flat, type=inner_type)
        outer_type = pa.list_(pa.field("element", inner_type), k_dim)
        return pa.FixedSizeListArray.from_arrays(inner, type=outer_type)
    raise ValueError(f"不支持的状态数组维度：{arr.shape}")


def build_features_dict(
    has_body_pose: bool,
    fps: float,
    cam_resolutions: dict[str, tuple[int, int]],
) -> dict[str, Any]:
    """构造与官方 EgoProDemo meta/info.json 键序与结构完全一致的 features 字典。"""
    features: dict[str, Any] = {
        "observation.state.hand_left_world": {
            "dtype": "float32",
            "shape": [21, 3],
            "names": [LEFT_HAND_JOINTS, XYZ_NAMES],
        },
        "observation.state.hand_left_world_rotation": {
            "dtype": "float32",
            "shape": [21, 4],
            "names": [LEFT_HAND_JOINTS, QUAT_WXYZ_NAMES],
        },
        "observation.state.hand_right_world": {
            "dtype": "float32",
            "shape": [21, 3],
            "names": [RIGHT_HAND_JOINTS, XYZ_NAMES],
        },
        "observation.state.hand_right_world_rotation": {
            "dtype": "float32",
            "shape": [21, 4],
            "names": [RIGHT_HAND_JOINTS, QUAT_WXYZ_NAMES],
        },
    }
    if has_body_pose:
        features["observation.state.body_world"] = {
            "dtype": "float32",
            "shape": [22, 3],
            "names": [BODY_JOINTS, XYZ_NAMES],
        }
        features["observation.state.body_world_rotation"] = {
            "dtype": "float32",
            "shape": [22, 4],
            "names": [BODY_JOINTS, QUAT_WXYZ_NAMES],
        }
    features.update(
        {
            "observation.state.head_world": {
                "dtype": "float32",
                "shape": [1, 3],
                "names": [HEAD_JOINTS, XYZ_NAMES],
            },
            "observation.state.head_world_rotation": {
                "dtype": "float32",
                "shape": [1, 4],
                "names": [HEAD_JOINTS, QUAT_WXYZ_NAMES],
            },
            "observation.state.head_left_camera_position": {
                "dtype": "float32",
                "shape": [3],
                "names": XYZ_NAMES,
            },
            "observation.state.head_left_camera_rotation": {
                "dtype": "float32",
                "shape": [4],
                "names": QUAT_WXYZ_NAMES,
            },
            "observation.state.head_right_camera_position": {
                "dtype": "float32",
                "shape": [3],
                "names": XYZ_NAMES,
            },
            "observation.state.head_right_camera_rotation": {
                "dtype": "float32",
                "shape": [4],
                "names": QUAT_WXYZ_NAMES,
            },
        }
    )

    for cam_name, video_key, _, _ in CAMERA_SPECS:
        height, width = cam_resolutions[cam_name]
        features[video_key] = {
            "dtype": "video",
            "shape": [height, width, 3],
            "names": ["height", "width", "rgb"],
            "info": {
                "video.fps": float(fps),
                "video.height": height,
                "video.width": width,
                "video.codec": "h264",
                "video.pix_fmt": "yuv420p",
                "video.is_depth_map": False,
                "has_audio": False,
            },
        }

    for idx_key, dtype_str in (
        ("timestamp", "float32"),
        ("frame_index", "int64"),
        ("episode_index", "int64"),
        ("index", "int64"),
        ("task_index", "int64"),
    ):
        features[idx_key] = {"dtype": dtype_str, "shape": [1], "names": None}

    return features


def compute_official_stats(
    scalar_arrays: dict[str, np.ndarray],
    state_arrays: dict[str, np.ndarray],
    state_order: list[str],
    total_frames: int,
) -> dict[str, dict[str, Any]]:
    """按官方 EgoProDemo 统计口径计算 meta/stats.json（仅标量与状态，不含视频）。"""
    stats: dict[str, dict[str, Any]] = {}
    for key in STATS_INDEX_ORDER:
        arr = scalar_arrays[key].astype(np.float64)
        stats[key] = {
            "min": [float(np.min(arr))],
            "max": [float(np.max(arr))],
            "mean": [float(np.mean(arr))],
            "std": [float(np.std(arr))],
            "count": [int(total_frames)],
        }
    for key in state_order:
        arr = state_arrays[key]
        stats[key] = {
            "min": np.min(arr, axis=0).astype(np.float64).tolist(),
            "max": np.max(arr, axis=0).astype(np.float64).tolist(),
            "mean": np.mean(arr, axis=0).astype(np.float64).tolist(),
            "std": np.std(arr, axis=0).astype(np.float64).tolist(),
            "count": [int(total_frames)],
        }
    return stats


def build_episodes_table(
    *,
    task_name: str,
    total_frames: int,
    fps: float,
    hand_bad_frame_count: int,
    hand_bad_reason_counts: dict[str, int],
    stats: dict[str, dict[str, Any]],
    state_order: list[str],
    camera_intrinsics: dict[str, list[float]],
    episode_uuid: str,
    environment_id: str,
    scene_id: str,
    operator_id: str,
) -> pa.Table:
    """构造与官方 EgoProDemo meta/episodes/chunk-000/file-000.parquet 类型与列序一致的 Arrow 表。"""
    to_ts = float(total_frames) / float(fps)
    fields: list[pa.Field] = []
    arrays: list[pa.Array] = []

    def add_col(name: str, value: Any, arrow_type: pa.DataType) -> None:
        fields.append(pa.field(name, arrow_type))
        arrays.append(pa.array([value], type=arrow_type))

    add_col("episode_index", 0, pa.int64())
    add_col("tasks", [task_name], pa.list_(pa.field("element", pa.string())))
    add_col("length", total_frames, pa.int64())
    add_col("data/chunk_index", 0, pa.int64())
    add_col("data/file_index", 0, pa.int64())
    add_col("quality/hand_bad_frame_count", hand_bad_frame_count, pa.int64())
    add_col(
        "quality/hand_bad_reason_counts",
        json.dumps(hand_bad_reason_counts, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        pa.string(),
    )

    for _, video_key, _, _ in CAMERA_SPECS:
        add_col(f"videos/{video_key}/chunk_index", 0, pa.int64())
        add_col(f"videos/{video_key}/file_index", 0, pa.int64())
        add_col(f"videos/{video_key}/from_timestamp", 0.0, pa.float64())
        add_col(f"videos/{video_key}/to_timestamp", to_ts, pa.float64())

    list_f64 = pa.list_(pa.field("element", pa.float64()))
    list_list_f64 = pa.list_(pa.field("element", list_f64))
    list_i64 = pa.list_(pa.field("element", pa.int64()))

    for key in [*STATS_INDEX_ORDER, *state_order]:
        st = stats[key]
        is_2d = isinstance(st["min"][0], list)
        stat_type = list_list_f64 if is_2d else list_f64
        for stat_name in ("min", "max", "mean", "std"):
            add_col(f"stats/{key}/{stat_name}", st[stat_name], stat_type)
        add_col(f"stats/{key}/count", st["count"], list_i64)

    add_col("dataset_from_index", 0, pa.int64())
    add_col("dataset_to_index", total_frames, pa.int64())
    add_col("meta/episodes/chunk_index", 0, pa.int64())
    add_col("meta/episodes/file_index", 0, pa.int64())

    intr_type = pa.list_(pa.field("element", pa.float32()), 8)
    for cam_name, _, _, _ in CAMERA_SPECS:
        add_col(f"camera_intrinsics/{cam_name}", camera_intrinsics[cam_name], intr_type)

    add_col("episode_uuid", episode_uuid, pa.string())
    add_col("environment_id", environment_id, pa.string())
    add_col("scene_id", scene_id, pa.string())
    add_col("operator_id", operator_id, pa.string())

    return pa.Table.from_arrays(arrays, schema=pa.schema(fields))


def parse_hand_bad_frame(frame_idx: int, proto_msg: Any) -> dict[str, Any] | None:
    """解析单帧 /annotation/bad_frame/pose/hand 为官方 hand_bad_frame_details 条目。"""
    if not getattr(proto_msg, "is_bad", False):
        return None
    left_reasons: list[str] = []
    right_reasons: list[str] = []
    for raw_item in getattr(proto_msg, "problem_type", []):
        item = str(raw_item).strip()
        if not item:
            continue
        if ":" in item:
            side, reason = item.split(":", 1)
            side_norm = side.strip().lower()
            reason_norm = reason.strip()
            if side_norm == "left":
                left_reasons.append(reason_norm)
            elif side_norm == "right":
                right_reasons.append(reason_norm)
            else:
                left_reasons.append(item)
        else:
            left_reasons.append(item)
    return {
        "frame": int(frame_idx),
        "left_bad_reason": "; ".join(left_reasons) if left_reasons else None,
        "right_bad_reason": "; ".join(right_reasons) if right_reasons else None,
    }


def longest_bad_streak(details: list[dict[str, Any]]) -> int:
    """计算坏帧列表中连续坏帧的最大长度（供可选阈值过滤使用）。"""
    if not details:
        return 0
    best = 1
    cur = 1
    prev = int(details[0]["frame"])
    for item in details[1:]:
        f = int(item["frame"])
        if f == prev + 1:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 1
        prev = f
    return best
