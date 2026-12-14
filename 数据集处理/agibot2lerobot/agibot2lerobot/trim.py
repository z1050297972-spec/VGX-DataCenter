"""三层漏斗通用无用静止帧裁剪（对齐 agibot_world_2026 多模态联审 v4 共识规则）。

三层漏斗架构：
1. 第一层（数值全自由度 + 窗口/段跨度 + 事件保护门）：
   - 保护优先：含 NaN/Inf 的异常集直接整集隔离，绝不自动裁帧；单帧 action_jump 只报不删。
   - 单步静止门（步 i: i → i+1）：
     全自由度 state 实测位姿与 action 目标指令相邻步差全部 < static_threshold（默认 0.001）：
     - 机械臂关节（14 维 rad）、头部（2 维 rad）、腰部（pitch rad / lift m）、夹爪/灵巧手 state 与 action
       （注：G1 夹爪 state/effector/position 在源 H5 中单位为 mm，自动按 0.001 折算为 m 后统一按 0.001 判定）；
     - 若 H5 含底盘位姿 state/robot/position（3 维 m）与 state/robot/orientation（四元数），
       同时要求底盘三维欧氏步长 < 0.001 m、合法单位四元数（0.9 <= ||q|| <= 1.1）最短旋转角 < 0.001 rad、
       以及底盘速度指令 |action/robot/velocity| < 0.001。
   - 1 秒（30 步）滑窗极差门与全段跨度门：
     在连续单步静止 ≥ long_static_s（默认 3.0s = 90 步）的区间内，进一步要求任意 1 秒（30 步）滑窗极差
     < window_range_threshold（默认 0.003）且候选段总跨度 < segment_span_threshold（默认 0.005），
     防止慢速蠕动（creeping drift）被误判为静止。
2. 第二层（多相机 0.1s 密集帧差 + 8×8 局部网格 ROI 视觉门）：
   - 仅检查工作区三路相机（top_head、hand_left、hand_right），排除拍到机身背后遥操员的背视鱼眼相机。
   - 在第一层数值候选段 [s_a, s_b] 内，按每 3 帧（0.1s @ 30fps）密集采样帧对 (f_k, f_{k+1})，
     缩放到 160×96 抑制单像素传感器散粒噪声并划分为 8×8 网格（每块 12×20×3）：
     - 全局平均像素差 global_mean < visual_global_threshold（默认 2.0 / 255）
     - 8×8 局部最大块平均像素差 max_patch < visual_patch_threshold（默认 6.0 / 255）
   - 三路工作区相机须在同一采样区间上全部通过两项阈值；缺相机或解码失败时只报告、不自动删。
   - 严格端点归属：只有采样比较 (f_k, f_{k+1}) 通过，才将闭区间 [f_k, f_{k+1}] 纳入视觉静默段 [v_a, v_b]，
     且要求净视觉静默步数 v_b - v_a >= 90 步（3.0s）。
3. 第三层（动作交互侧 15 帧安全缓冲 + 净删除步数二次核验）：
   - 在靠近动作/交互的一侧固定留出 buffer_frames（默认 15 帧 = 0.5s）：
     - 贴 episode 开头（v_a == 0）：净删除闭区间为 [0, v_b - 15]
     - 贴 episode 结尾（v_b == N - 1）：净删除闭区间为 [v_a + 15, N - 1]
     - 中段（0 < v_a 且 v_b < N - 1，仅当 trim_scope == "all" 时启用）：净删除闭区间为 [v_a + 15, v_b - 15]
   - 二次独立步数核验：留出缓冲后的净删除步数 d_b - d_a 必须仍然 >= min_delete_steps（默认 3.0s = 90 步），
     且默认 head-tail 模式下最终删除区间必须贴着 episode 首帧（d_a == 0）或末帧（d_b == N - 1）。
   - 裁剪后 episode 剩余帧数必须 >= min_episode_frames（默认 30 帧 = 1.0s），否则放弃裁剪。
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np

from . import fsio, raw
from .layout import ProprioRef
from .robot import RobotConfig

DEFAULT_WORKSPACE_CAMERAS = (
    "observation.images.top_head",
    "observation.images.hand_left",
    "observation.images.hand_right",
)


@dataclass(frozen=True)
class TrimConfig:
    """三层静止帧裁剪参数。"""

    trim_scope: str = "head-tail"  # "none" | "head-tail" | "all"
    long_static_s: float = 3.0
    static_threshold: float = 0.001
    window_s: float = 1.0
    window_range_threshold: float = 0.003
    segment_span_threshold: float = 0.005
    visual_sample_step: int = 3
    visual_global_threshold: float = 2.0
    visual_patch_threshold: float = 6.0
    visual_confirm_steps: int = 2
    workspace_cameras: tuple[str, ...] = DEFAULT_WORKSPACE_CAMERAS
    buffer_frames: int = 15
    min_delete_s: float = 3.0
    min_episode_frames: int = 30

    def to_dict(self) -> dict:
        data = asdict(self)
        data["workspace_cameras"] = list(self.workspace_cameras)
        return data


def _load_Scaled_dof_and_pose(
    source: Path | ProprioRef | dict | None,
    vectors: dict[str, np.ndarray],
    robot: RobotConfig,
) -> tuple[np.ndarray, np.ndarray | None, np.ndarray | None, np.ndarray | None]:
    """拼出统一量纲（rad / m / 0..1）的位置自由度矩阵、底盘速度矩阵，以及可选的底盘三维位置和四元数。"""
    pos_blocks = []
    vel_blocks = []
    for vec_cfg in robot.vectors:
        arr = np.asarray(vectors[vec_cfg.name], dtype=np.float64)
        col = 0
        for item in vec_cfg.sources:
            width = len(item.names)
            sub = arr[:, col : col + width]
            # G1 夹爪 state/effector/position 单位为 mm（35~120），折算为 m（*0.001）以与 rad/m 量纲一致
            if item.dataset == "state/effector/position" and width == 2:
                sub = sub * 0.001
            if item.dataset == "action/robot/velocity":
                vel_blocks.append(sub)
            else:
                pos_blocks.append(sub)
            col += width
    dof = np.hstack(pos_blocks) if pos_blocks else np.zeros((0, 0), dtype=np.float64)
    vel = np.hstack(vel_blocks) if vel_blocks else None

    robot_pos = None
    robot_ori = None
    if source is not None:
        try:
            with raw._h5(source) as file:
                if "state/robot/position" in file:
                    pos = np.asarray(file["state/robot/position"], dtype=np.float64)
                    if len(pos) == len(dof):
                        robot_pos = pos.reshape(len(dof), -1)
                if "state/robot/orientation" in file:
                    ori = np.asarray(file["state/robot/orientation"], dtype=np.float64)
                    if len(ori) == len(dof):
                        robot_ori = ori.reshape(len(dof), -1)
        except Exception as error:  # noqa: BLE001  可选位姿字段损坏可忽略，但 NFS/I/O 故障不得静默放过底盘运动
            if fsio.is_infra_io_error(error):
                raise
    return dof, vel, robot_pos, robot_ori


def _quat_angles(q_a: np.ndarray, q_b: np.ndarray) -> np.ndarray:
    """计算单位四元数序列之间的最短旋转角（rad）；非单位四元数（范数不在 [0.9, 1.1]）返回 0。"""
    n_a = np.linalg.norm(q_a, axis=-1)
    n_b = np.linalg.norm(q_b, axis=-1)
    valid = (n_a >= 0.9) & (n_a <= 1.1) & (n_b >= 0.9) & (n_b <= 1.1)
    q_an = np.divide(q_a, n_a[..., None], out=np.zeros_like(q_a), where=n_a[..., None] > 0)
    q_bn = np.divide(q_b, n_b[..., None], out=np.zeros_like(q_b), where=n_b[..., None] > 0)
    dots = np.clip(np.abs(np.sum(q_an * q_bn, axis=-1)), 0.0, 1.0)
    angles = 2.0 * np.arccos(dots)
    return np.where(valid, angles, 0.0)


def _segment_span(
    dof: np.ndarray,
    robot_pos: np.ndarray | None,
    robot_ori: np.ndarray | None,
    a: int,
    b: int,
) -> float:
    """计算闭区间 [a, b] 上的全自由度最大极差（含底盘位移与姿态旋转角跨度）。"""
    sub = dof[a : b + 1]
    span = float(np.max(sub.max(axis=0) - sub.min(axis=0))) if sub.size else 0.0
    if robot_pos is not None:
        pos_sub = robot_pos[a : b + 1]
        pos_span = float(np.max(np.linalg.norm(pos_sub - pos_sub[0], axis=-1)))
        span = max(span, pos_span)
    if robot_ori is not None and robot_ori.shape[1] == 4:
        ori_sub = robot_ori[a : b + 1]
        ori_span = float(np.max(_quat_angles(np.broadcast_to(ori_sub[0], ori_sub.shape), ori_sub)))
        span = max(span, ori_span)
    return span


def _refine_run_by_window_and_span(
    dof: np.ndarray,
    robot_pos: np.ndarray | None,
    robot_ori: np.ndarray | None,
    r_a: int,
    r_b: int,
    total_frames: int,
    min_steps: int,
    window_steps: int,
    window_threshold: float,
    span_threshold: float,
) -> list[tuple[int, int]]:
    """在单步静止区间 [r_a, r_b] 内执行 1s 滑窗极差门（<0.003）与全段跨度门（<0.005）。"""
    if r_b - r_a < min_steps:
        return []
    # 1. 标记每个 1s 窗口 [t, t + w] 是否满足滑窗极差 < window_threshold
    w = min(window_steps, r_b - r_a)
    valid_step = np.ones(r_b - r_a, dtype=bool)
    if w > 0:
        for t in range(r_a, r_b - w + 1):
            if _segment_span(dof, robot_pos, robot_ori, t, t + w) >= window_threshold:
                valid_step[t - r_a : t + w - r_a] = False

    # 切分成通过 1s 滑窗门的子区间
    window_clean: list[tuple[int, int]] = []
    start = None
    for idx, ok in enumerate(valid_step.tolist()):
        if ok and start is None:
            start = r_a + idx
        elif not ok and start is not None:
            end = r_a + idx
            if end - start >= min_steps:
                window_clean.append((start, end))
            start = None
    if start is not None:
        if r_b - start >= min_steps:
            window_clean.append((start, r_b))

    # 2. 对每个通过滑窗门的子区间检查全段跨度 < span_threshold；超限时按首/尾/中段收缩到最长合规子段
    refined: list[tuple[int, int]] = []
    for w_a, w_b in window_clean:
        if _segment_span(dof, robot_pos, robot_ori, w_a, w_b) < span_threshold:
            refined.append((w_a, w_b))
            continue
        if w_a == 0 and w_b < total_frames - 1:
            # 贴开头的候选段：保留从 0 开始的最长前缀 [0, b']
            hi = w_b
            while hi - w_a >= min_steps and _segment_span(dof, robot_pos, robot_ori, w_a, hi) >= span_threshold:
                hi -= 1
            if hi - w_a >= min_steps:
                refined.append((w_a, hi))
        elif w_b == total_frames - 1 and w_a > 0:
            # 贴结尾的候选段：保留到 N-1 结束的最长后缀 [a', N-1]
            lo = w_a
            while w_b - lo >= min_steps and _segment_span(dof, robot_pos, robot_ori, lo, w_b) >= span_threshold:
                lo += 1
            if w_b - lo >= min_steps:
                refined.append((lo, w_b))
        else:
            # 中段或整集：找最长满足 span < span_threshold 的子段
            best: tuple[int, int] | None = None
            for lo in range(w_a, w_b - min_steps + 1):
                if best is not None and (w_b - lo) <= (best[1] - best[0]):
                    break
                for hi in range(w_b, lo + min_steps - 1, -1):
                    if best is not None and (hi - lo) <= (best[1] - best[0]):
                        break
                    if _segment_span(dof, robot_pos, robot_ori, lo, hi) < span_threshold:
                        best = (lo, hi)
                        break
            if best is not None:
                refined.append(best)
    return refined


def numeric_static_runs(
    source: Path | ProprioRef | dict | None,
    vectors: dict[str, np.ndarray],
    robot: RobotConfig,
    config: TrimConfig,
) -> tuple[list[tuple[int, int]], bool]:
    """第一层数值漏斗：返回 (通过单步+滑窗+全段跨度门的候选闭区间列表 [(s_a, s_b)], 是否存在 NaN/Inf)。"""
    dof, vel, robot_pos, robot_ori = _load_Scaled_dof_and_pose(source, vectors, robot)
    total_frames = len(dof)
    if total_frames == 0:
        return [], False
    if (
        not np.isfinite(dof).all()
        or (vel is not None and not np.isfinite(vel).all())
        or (robot_pos is not None and not np.isfinite(robot_pos).all())
    ):
        return [], True
    min_steps = max(1, int(round(config.long_static_s * robot.fps)))
    window_steps = max(1, int(round(config.window_s * robot.fps)))
    if total_frames - 1 < min_steps:
        return [], False

    still = (np.abs(np.diff(dof, axis=0)) < config.static_threshold).all(axis=1)
    if vel is not None:
        v_mag = np.max(np.abs(vel), axis=1)
        still &= (v_mag[:-1] < config.static_threshold) & (v_mag[1:] < config.static_threshold)
    if robot_pos is not None:
        still &= np.linalg.norm(np.diff(robot_pos, axis=0), axis=1) < config.static_threshold
    if robot_ori is not None and robot_ori.shape[1] == 4:
        still &= _quat_angles(robot_ori[:-1], robot_ori[1:]) < config.static_threshold

    raw_runs: list[tuple[int, int]] = []
    run_start = 0
    for step_idx, is_still in enumerate(still.tolist(), 1):
        if not is_still:
            if step_idx - 1 - run_start >= min_steps:
                raw_runs.append((run_start, step_idx - 1))
            run_start = step_idx
    if total_frames - 1 - run_start >= min_steps:
        raw_runs.append((run_start, total_frames - 1))

    candidates: list[tuple[int, int]] = []
    for r_a, r_b in raw_runs:
        candidates.extend(
            _refine_run_by_window_and_span(
                dof,
                robot_pos,
                robot_ori,
                r_a,
                r_b,
                total_frames,
                min_steps,
                window_steps,
                config.window_range_threshold,
                config.segment_span_threshold,
            )
        )
    return candidates, False


def visual_still_subruns(
    s_a: int,
    s_b: int,
    video_paths: dict[str, Path],
    fps: int,
    config: TrimConfig,
) -> list[tuple[int, int]]:
    """第二层多相机密集 ROI 视觉门：在数值候选段 [s_a, s_b] 内返回通过三路工作区相机的视觉静默子段 [(v_a, v_b)]。"""
    min_steps = max(1, int(round(config.long_static_s * fps)))
    if s_b - s_a < min_steps:
        return []
    step = max(1, config.visual_sample_step)
    sample_indices = list(range(s_a, s_b + 1, step))
    if sample_indices[-1] != s_b:
        sample_indices.append(s_b)
    n_intervals = len(sample_indices) - 1
    if n_intervals <= 0:
        return []

    cameras = [cam for cam in config.workspace_cameras if cam in video_paths]
    if len(cameras) != len(config.workspace_cameras):
        # 工作区三路相机缺失时按共识只报告、不自动删
        return []

    max_global = np.zeros(n_intervals, dtype=np.float64)
    max_patch = np.zeros(n_intervals, dtype=np.float64)
    for cam in cameras:
        path = Path(video_paths[cam])
        try:
            resized = raw.decode_resized_frames(path, sample_indices, (160, 96))
        except Exception as error:  # noqa: BLE001  存储/权限故障不得静默跳过视觉门
            if fsio.is_infra_io_error(error):
                raise
            return []
        diffs = np.abs(np.diff(resized, axis=0))
        g_mean = diffs.mean(axis=(1, 2, 3))
        patches = diffs.reshape(n_intervals, 8, 12, 8, 20, 3).mean(axis=(2, 4, 5)).max(axis=(1, 2))
        max_global = np.maximum(max_global, g_mean)
        max_patch = np.maximum(max_patch, patches)

    raw_pass = (max_global < config.visual_global_threshold) & (max_patch < config.visual_patch_threshold)
    # 抗单帧传感器噪点闪烁（与 agibot2026 cleaning.py 对齐）：
    # 被两侧通过帧对夹住的单次孤立闪烁不打断静默段，但绝不将首尾边界处的超限帧对并入通过区间。
    still_interval = raw_pass.copy()
    if config.visual_confirm_steps >= 2 and n_intervals >= 3:
        for k in range(1, n_intervals - 1):
            if not raw_pass[k] and raw_pass[k - 1] and raw_pass[k + 1]:
                still_interval[k] = True
    subruns: list[tuple[int, int]] = []
    i = 0
    while i < n_intervals:
        if not still_interval[i]:
            i += 1
            continue
        j = i
        while j + 1 < n_intervals and still_interval[j + 1]:
            j += 1
        v_a, v_b = sample_indices[i], sample_indices[j + 1]
        if v_b - v_a >= min_steps:
            subruns.append((v_a, v_b))
        i = j + 1
    return subruns


def plan_episode_trim(
    source: Path | ProprioRef | dict | None,
    vectors: dict[str, np.ndarray],
    video_paths: dict[str, Path],
    robot: RobotConfig,
    config: TrimConfig,
) -> dict:
    """对单集执行三层漏斗静止帧裁剪规划。

    返回字典包含：
    - raw_length: 原始总帧数
    - length: 裁剪后总帧数
    - trimmed: 是否发生了裁剪
    - kept_indices: 保留的原始帧号升序列表（未裁剪时为 None 以节省计划文件体积）
    - deleted_ranges: 实际删除的原始帧闭区间列表 [[d_a, d_b], ...]
    - reported_static_ranges: 检出但未删除（如中段或缓冲后不足 3.0s）的候选区间
    """
    raw_length = len(next(iter(vectors.values()))) if vectors else 0
    if config.trim_scope == "none" or raw_length <= config.min_episode_frames:
        return {
            "raw_length": raw_length,
            "length": raw_length,
            "trimmed": False,
            "kept_indices": None,
            "deleted_ranges": [],
            "reported_static_ranges": [],
        }

    min_candidate_steps = max(1, int(round(config.long_static_s * robot.fps)))
    min_delete_steps = max(1, int(round(config.min_delete_s * robot.fps)))
    numeric_runs, has_non_finite = numeric_static_runs(source, vectors, robot, config)
    if has_non_finite or not numeric_runs:
        return {
            "raw_length": raw_length,
            "length": raw_length,
            "trimmed": False,
            "kept_indices": None,
            "deleted_ranges": [],
            "reported_static_ranges": [],
        }

    deleted_ranges: list[list[int]] = []
    reported_ranges: list[list[int]] = []

    for s_a, s_b in numeric_runs:
        touches_head = s_a == 0
        touches_tail = s_b == raw_length - 1
        if config.trim_scope == "head-tail" and not (touches_head or touches_tail):
            reported_ranges.append([s_a, s_b])
            continue
        # 若扣除缓冲后最多也不可能达到 min_delete_steps，则无需解码视频，直接记为仅报告
        need_buffer = config.buffer_frames if (touches_head ^ touches_tail) else 2 * config.buffer_frames
        if (s_b - s_a) - need_buffer < min_delete_steps:
            reported_ranges.append([s_a, s_b])
            continue

        vis_runs = visual_still_subruns(s_a, s_b, video_paths, robot.fps, config)
        if not vis_runs:
            reported_ranges.append([s_a, s_b])
            continue

        for v_a, v_b in vis_runs:
            if v_b - v_a < min_candidate_steps:
                reported_ranges.append([v_a, v_b])
                continue
            v_head = v_a == 0
            v_tail = v_b == raw_length - 1
            if config.trim_scope == "head-tail" and not (v_head or v_tail):
                reported_ranges.append([v_a, v_b])
                continue

            if v_head and v_tail:
                d_a = 0
                d_b = raw_length - 1 - max(config.buffer_frames, config.min_episode_frames)
            elif v_head:
                d_a = 0
                d_b = v_b - config.buffer_frames
            elif v_tail:
                d_a = v_a + config.buffer_frames
                d_b = raw_length - 1
            else:
                d_a = v_a + config.buffer_frames
                d_b = v_b - config.buffer_frames

            # 第三层：独立复核净删除步数 d_b - d_a >= min_delete_steps
            if d_b - d_a < min_delete_steps:
                reported_ranges.append([v_a, v_b])
                continue
            if config.trim_scope == "head-tail" and not (d_a == 0 or d_b == raw_length - 1):
                reported_ranges.append([v_a, v_b])
                continue
            deleted_ranges.append([int(d_a), int(d_b)])

    if not deleted_ranges:
        return {
            "raw_length": raw_length,
            "length": raw_length,
            "trimmed": False,
            "kept_indices": None,
            "deleted_ranges": [],
            "reported_static_ranges": reported_ranges,
        }

    keep_mask = np.ones(raw_length, dtype=bool)
    for d_a, d_b in deleted_ranges:
        keep_mask[d_a : d_b + 1] = False
    kept_indices = np.flatnonzero(keep_mask).tolist()
    if len(kept_indices) < config.min_episode_frames or len(kept_indices) == raw_length:
        return {
            "raw_length": raw_length,
            "length": raw_length,
            "trimmed": False,
            "kept_indices": None,
            "deleted_ranges": [],
            "reported_static_ranges": reported_ranges + deleted_ranges,
        }
    return {
        "raw_length": raw_length,
        "length": len(kept_indices),
        "trimmed": True,
        "kept_indices": kept_indices,
        "deleted_ranges": deleted_ranges,
        "reported_static_ranges": reported_ranges,
    }


def remap_action_config(
    action_config: list[dict],
    raw_length: int,
    kept_indices: list[int] | None,
    subtask_map: dict[str, int] | None = None,
) -> tuple[np.ndarray, list[dict]]:
    """根据 action_config 生成裁剪后的逐帧 subtask_index 列（未覆盖帧为 -1）与重映射后的分段列表。"""
    raw_subtask = np.full(raw_length, -1, dtype=np.int64)
    for seg in action_config:
        text = str(seg.get("action_text", "")).strip()
        if not text:
            continue
        sub_idx = subtask_map[text] if (subtask_map is not None and text in subtask_map) else -1
        if sub_idx < 0:
            continue
        s = max(0, min(raw_length, int(seg.get("start_frame", 0))))
        e = max(s, min(raw_length, int(seg.get("end_frame", s))))
        raw_subtask[s:e] = sub_idx
        if e < raw_length and (e == raw_length - 1 or raw_subtask[e] == -1):
            raw_subtask[e] = sub_idx

    if kept_indices is None:
        kept = list(range(raw_length))
        post_subtask = raw_subtask
    else:
        kept = kept_indices
        post_subtask = raw_subtask[np.asarray(kept, dtype=np.int64)]

    new_len = len(kept)
    remapped: list[dict] = []
    for seg in action_config:
        text = str(seg.get("action_text", "")).strip()
        skill = str(seg.get("skill", "")).strip()
        sub_idx = subtask_map.get(text, -1) if subtask_map is not None else -1
        src_s = int(seg.get("start_frame", 0))
        src_e = int(seg.get("end_frame", src_s))
        new_s = min(new_len, bisect_left(kept, src_s))
        if src_e >= raw_length - 1 and kept and kept[-1] == raw_length - 1:
            new_e = new_len - 1
        else:
            new_e = min(new_len, bisect_left(kept, src_e))
        remapped.append({
            "start_frame": int(new_s),
            "end_frame": int(max(new_s, new_e)),
            "source_start_frame": src_s,
            "source_end_frame": src_e,
            "subtask_index": int(sub_idx),
            "action_text": text,
            "skill": skill,
        })
    return post_subtask, remapped


def reencode_trimmed_video(source: Path, target: Path, kept_indices: list[int], fps: int) -> dict:
    """仅对发生帧裁剪的 episode 重编码保留帧序列（保持原分辨率、yuv420p 与编码格式）。"""
    import av

    av.logging.set_level(av.logging.ERROR)
    wanted = set(kept_indices)
    time_base = Fraction(1, fps)

    def _run() -> dict:
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part.mp4")
        try:
            with fsio.open_ro(source) as raw_in, av.open(raw_in, mode="r") as src_container:
                src_stream = src_container.streams.video[0]
                src_stream.thread_type = "AUTO"
                src_stream.thread_count = 2
                width = src_stream.width
                height = src_stream.height
                pix_fmt = src_stream.pix_fmt or "yuv420p"
                canonical = src_stream.codec.canonical_name
                encoder = "libsvtav1" if canonical == "av1" else "libx264"
                # 限制 SVT-AV1 并行度 lp=2（PPCS 从 305 降至 74）与 x264 线程数，防止多 worker 并发重编码撑爆内存
                options = (
                    {"preset": "8", "crf": "30", "svtav1-params": "lp=2"}
                    if encoder == "libsvtav1"
                    else {"preset": "fast", "crf": "20", "threads": "2"}
                )

                with av.open(str(partial), mode="w", options={"movflags": "faststart"}) as dst_container:
                    dst_stream = dst_container.add_stream(encoder, rate=fps, options=options)
                    dst_stream.width = width
                    dst_stream.height = height
                    dst_stream.pix_fmt = pix_fmt
                    dst_stream.time_base = time_base

                    out_idx = 0
                    for src_idx, frame in enumerate(src_container.decode(src_stream)):
                        if src_idx not in wanted:
                            continue
                        rgb = frame.to_ndarray(format="rgb24")
                        out_frame = av.VideoFrame.from_ndarray(rgb, format="rgb24").reformat(format=pix_fmt)
                        out_frame.pts = out_idx
                        out_frame.time_base = time_base
                        for packet in dst_stream.encode(out_frame):
                            dst_container.mux(packet)
                        out_idx += 1
                        if out_idx == len(wanted):
                            break

                    for packet in dst_stream.encode():
                        dst_container.mux(packet)

            info = raw.video_info(partial)
            if info["frames"] != len(kept_indices):
                raise ValueError(f"{target.name} 重编码后有 {info['frames']} 帧，应为 {len(kept_indices)} 帧")
            partial.replace(target)
            return info
        finally:
            partial.unlink(missing_ok=True)

    return fsio.retry_nfs(_run)
