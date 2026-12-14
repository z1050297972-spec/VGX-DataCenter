"""子命令 info / verify / clean：数据集概要、双模型共识三层漏斗清洗检测、六路联审拼图与 v2.1 裁剪输出。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
from typing import Any

import numpy as np

from . import __version__
from .config import CleaningConfig, EventReporter, ToolError


def resolve_dataset_root(path: Path) -> Path:
    """给定子集路径（可能直接含 meta/，或在下一层 data/ 含 meta/），返回实际 LeRobot 数据根。"""
    if (path / "meta" / "info.json").is_file():
        return path
    if (path / "data" / "meta" / "info.json").is_file():
        return path / "data"
    raise ToolError(f"未找到 meta/info.json：{path}")


def discover_subsets(root: Path) -> list[Path]:
    """只读发现给定路径下的全部子集数据根（不进入 videos 或 chunk-* 目录）。"""
    root = root.resolve()
    if (root / "meta" / "info.json").is_file():
        return [root]
    if (root / "data" / "meta" / "info.json").is_file():
        return [root / "data"]
    subsets: list[Path] = []
    stack = [root]
    while stack:
        here = stack.pop()
        if (here / "meta" / "info.json").is_file():
            subsets.append(here)
            continue
        for p in sorted(here.iterdir(), reverse=True):
            if (
                p.name.startswith(".")
                or p.name in ("videos", "meta")
                or p.name.startswith("chunk-")
            ):
                continue
            if p.is_dir() and not p.is_symlink():
                stack.append(p)
    return sorted(subsets)


def run_info(target: Path) -> int:
    """打印单个子集或总目录的概要信息（与 mcap2lerobot info 对齐）。"""
    subsets = discover_subsets(target)
    if not subsets:
        raise ToolError(f"在 {target} 下未找到任何含 meta/info.json 的子集")

    if len(subsets) == 1:
        sub = subsets[0]
        info = json.loads((sub / "meta" / "info.json").read_text(encoding="utf-8"))
        tasks = [
            json.loads(line)["task"]
            for line in (sub / "meta" / "tasks.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ] if (sub / "meta" / "tasks.jsonl").is_file() else []
        feats = info.get("features") or {}
        videos = sorted(k for k, v in feats.items() if v.get("dtype") == "video")
        depths = [k for k in videos if "depth" in k]
        st_shape = feats.get("observation.state", {}).get("shape")
        ac_shape = feats.get("action", {}).get("shape")
        print(f"子集路径:       {sub}")
        print(f"格式版本:       {info.get('codebase_version')} (robot_type={info.get('robot_type')}, fps={info.get('fps')})")
        print(f"集数 / 总帧数:  {info.get('total_episodes')} 集 / {info.get('total_frames')} 帧")
        print(f"任务描述:       {tasks}")
        print(f"状态 / 动作维数: observation.state={st_shape}, action={ac_shape}")
        print(f"视频通道 ({len(videos)}路): {', '.join(videos)}")
        print(f"深度通道状态:   {'已剔除 (0路)' if not depths else ', '.join(depths)}")
        return 0

    versions: dict[str, int] = {}
    total_eps = 0
    total_frames = 0
    with_depth = 0
    dims_count: dict[tuple[int, int], int] = {}
    for sub in subsets:
        info = json.loads((sub / "meta" / "info.json").read_text(encoding="utf-8"))
        ver = str(info.get("codebase_version"))
        versions[ver] = versions.get(ver, 0) + 1
        total_eps += int(info.get("total_episodes", 0))
        total_frames += int(info.get("total_frames", 0))
        feats = info.get("features") or {}
        if any("depth" in k for k, v in feats.items() if v.get("dtype") == "video"):
            with_depth += 1
        st_d = (feats.get("observation.state", {}).get("shape") or [0])[0]
        ac_d = (feats.get("action", {}).get("shape") or [0])[0]
        dims_count[(st_d, ac_d)] = dims_count.get((st_d, ac_d), 0) + 1

    print(f"数据集总目录:   {target.resolve()}")
    print(f"已解压子集总数: {len(subsets)} 个 (版本分布: {versions})")
    print(f"总集数 / 总帧数: {total_eps} 集 / {total_frames} 帧 ({total_frames / 30 / 3600:.1f} 小时 @ 30fps)")
    print(f"含深度视频子集: {with_depth} 个")
    print(f"(state, action) 维度分布: {dims_count}")
    return 0


def _quat_valid_and_angles(q_arr: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """验证四元数范数在 [0.9, 1.1] 内并归一化，计算相邻步最短旋转角 2*arccos(|q1·q2|)。"""
    norms = np.linalg.norm(q_arr, axis=1, keepdims=True)
    valid = (norms[:, 0] >= 0.9) & (norms[:, 0] <= 1.1)
    q_unit = np.zeros_like(q_arr, dtype=np.float64)
    q_unit[valid] = q_arr[valid] / norms[valid]
    step_angles = np.full(max(len(q_arr) - 1, 0), np.inf, dtype=np.float64)
    if len(q_arr) > 1:
        v_pair = valid[:-1] & valid[1:]
        if np.any(v_pair):
            dots = np.clip(np.abs(np.sum(q_unit[:-1][v_pair] * q_unit[1:][v_pair], axis=1)), 0.0, 1.0)
            step_angles[v_pair] = 2.0 * np.arccos(dots)
    return valid, q_unit, step_angles


def _max_quat_span(q_unit_slice: np.ndarray) -> float:
    if len(q_unit_slice) <= 1:
        return 0.0
    dots0 = np.clip(np.abs(q_unit_slice @ q_unit_slice[0]), 0.0, 1.0)
    dots1 = np.clip(np.abs(q_unit_slice @ q_unit_slice[-1]), 0.0, 1.0)
    return float(max(np.max(2.0 * np.arccos(dots0)), np.max(2.0 * np.arccos(dots1))))


def _visual_refine_interval(
    subset_root: Path,
    info: dict,
    ep_idx: int,
    s_a: int,
    s_b: int,
    cfg: CleaningConfig,
) -> tuple[tuple[int, int] | None, dict[str, Any]]:
    """第二层：在数值候选段 [s_a, s_b] 内按每 sample_step_frames(3帧=0.1s) 解码工作区相机，
    同时核验全局平均帧差 < global_mean_threshold 与 8x8 局部网格最大块差 < max_patch_threshold。
    采用 confirm_steps(默认连续 2 步) 抗单帧闪烁。
    返回全部通过的最长连续帧对闭区间 [v_a, v_b] = [f_p, f_{q+1}]（不含越界帧对的远端）。
    """
    import av

    fps = int(info.get("fps", cfg.fps))
    chunk = ep_idx // int(info.get("chunks_size", 1000))
    feats = info.get("features") or {}
    cams = [c for c in cfg.workspace_cameras if c in feats and feats[c].get("dtype") == "video"]
    if not cams:
        return None, {"status": "missing_workspace_cameras"}

    step = max(1, cfg.sample_step_frames)
    sample_indices = list(range(s_a, s_b + 1, step))
    if sample_indices[-1] != s_b:
        sample_indices.append(s_b)
    if len(sample_indices) < 2:
        return None, {"status": "too_few_samples"}

    target_set = set(sample_indices)
    n_pairs = len(sample_indices) - 1
    max_global = np.zeros(n_pairs, dtype=np.float64)
    max_patch = np.zeros(n_pairs, dtype=np.float64)

    rw, rh = cfg.resize_width, cfg.resize_height
    gr, gc = cfg.grid_rows, cfg.grid_cols
    bh, bw = rh // gr, rw // gc

    for cam in cams:
        vpath = subset_root / f"videos/chunk-{chunk:03d}/{cam}/episode_{ep_idx:06d}.mp4"
        if not vpath.is_file():
            return None, {"status": f"missing_video:{cam}"}
        grabbed: dict[int, np.ndarray] = {}
        with av.open(str(vpath)) as container:
            stream = container.streams.video[0]
            if s_a > 60 and stream.time_base is not None:
                ts = int((s_a - 30) / fps / float(stream.time_base))
                container.seek(ts, stream=stream, backward=True, any_frame=False)
            for frame in container.decode(stream):
                idx = (
                    int(round(float(frame.pts * stream.time_base) * fps))
                    if (frame.pts is not None and stream.time_base is not None)
                    else frame.index
                )
                if idx in target_set and idx not in grabbed:
                    im = frame.to_image().resize((rw, rh))
                    grabbed[idx] = np.asarray(im, dtype=np.float32)
                if idx >= s_b + 1 and len(grabbed) == len(target_set):
                    break
        for k in range(n_pairs):
            f0, f1 = sample_indices[k], sample_indices[k + 1]
            if f0 not in grabbed or f1 not in grabbed:
                return None, {"status": f"unaligned_frame:{cam}:{f0}->{f1}"}
            diff = np.abs(grabbed[f1] - grabbed[f0])
            g_mean = float(np.mean(diff))
            patches = diff[: gr * bh, : gc * bw, :].reshape(gr, bh, gc, bw, -1).mean(axis=(1, 3, 4))
            p_max = float(np.max(patches))
            max_global[k] = max(max_global[k], g_mean)
            max_patch[k] = max(max_patch[k], p_max)

    raw_pass = (max_global < cfg.global_mean_threshold) & (max_patch < cfg.max_patch_threshold)
    # 抗单帧噪点闪烁：若 confirm_steps >= 2，仅当连续 confirm_steps 个采样对超限时才视为真实视觉运动；
    # 被两侧通过帧对夹住的单次孤立闪烁不打断静默段（但绝不把首尾边界处的超限帧对并入通过区间）。
    still_pair = raw_pass.copy()
    if cfg.confirm_steps >= 2 and n_pairs >= 3:
        for k in range(1, n_pairs - 1):
            if not raw_pass[k] and raw_pass[k - 1] and raw_pass[k + 1]:
                still_pair[k] = True

    best: tuple[int, int] | None = None
    i = 0
    while i < n_pairs:
        if not still_pair[i]:
            i += 1
            continue
        j = i
        while j + 1 < n_pairs and still_pair[j + 1]:
            j += 1
        # 已通过帧对 p=i .. q=j 的闭区间为 [f_i, f_{j+1}]（不含第一个失败帧对 j+1 的右端点）
        v_a, v_b = sample_indices[i], sample_indices[j + 1]
        if best is None or (v_b - v_a) > (best[1] - best[0]):
            best = (v_a, v_b)
        i = j + 1

    diag = {
        "status": "ok",
        "max_global_diff": round(float(np.max(max_global)), 2) if n_pairs else 0.0,
        "max_patch_diff": round(float(np.max(max_patch)), 2) if n_pairs else 0.0,
        "visual_interval": list(best) if best else None,
        "visual_steps": (best[1] - best[0]) if best else 0,
    }
    if best is None or (best[1] - best[0]) < cfg.min_static_steps:
        return None, diag
    return best, diag


def build_protected_mask(info: dict, ep_idx: int, tbl, cfg: CleaningConfig) -> np.ndarray:
    """构建单集受保护帧布尔掩码（优先级最高，绝不删除）。"""
    n = len(tbl)
    protected = np.zeros(n, dtype=bool)
    kf = (info.get("key_frame") or {}).get(str(ep_idx)) or {}
    for item in kf.get("single") or []:
        f = item.get("frame") if isinstance(item, dict) else item
        if isinstance(f, int) and 0 <= f < n:
            protected[f] = True
    ignore_types = set(cfg.ignore_dual_frame_types)
    for item in kf.get("dual") or []:
        if item.get("frame_type_name") not in ignore_types:
            s_f, e_f = int(item.get("start", 0)), int(item.get("end", -1))
            protected[max(0, s_f) : min(n, e_f + 1)] = True
    to_entry = (info.get("take_over") or {}).get(str(ep_idx))
    if isinstance(to_entry, list):
        for item in to_entry:
            if isinstance(item, dict) and "start" in item and "end" in item:
                protected[max(0, int(item["start"])) : min(n, int(item["end"]) + 1)] = True
    for col in cfg.rl_terminal_columns:
        if col in tbl.schema.names:
            arr = np.asarray(tbl[col].to_pylist())
            protected |= (arr != 0)
    return protected


def evaluate_episode_three_layer(
    st: np.ndarray,
    ac: np.ndarray,
    st_desc: dict,
    ac_desc: dict,
    protected: np.ndarray,
    cfg: CleaningConfig,
    *,
    subset_root: Path | None = None,
    info: dict | None = None,
    ep_idx: int = 0,
    timestamps: np.ndarray | None = None,
    frame_indices: np.ndarray | None = None,
) -> dict[str, Any]:
    """执行双模型共识三层漏斗单集检测，返回完整诊断与最终可删闭区间列表 delete_ranges。"""
    n = len(st)
    has_protected = bool(np.any(protected))
    issues: list[dict[str, Any]] = []

    if not (np.isfinite(st).all() and np.isfinite(ac).all()):
        return {
            "status": "quarantined_non_finite",
            "frames": n,
            "raw_runs": [],
            "visual_runs": [],
            "rejected_drift": [],
            "unobservable_runs": [],
            "delete_ranges": [],
            "issues": [{"check": "non_finite", "detail": "state 或 action 存在 NaN/Inf"}],
        }

    if frame_indices is not None and not np.array_equal(frame_indices, np.arange(n)):
        return {
            "status": "quarantined_frame_index_gap",
            "frames": n,
            "raw_runs": [],
            "visual_runs": [],
            "rejected_drift": [],
            "unobservable_runs": [],
            "delete_ranges": [],
            "issues": [{"check": "frame_index_gap", "detail": "源 frame_index 不是从 0 起的连续整数"}],
        }
    if timestamps is not None and len(timestamps) > 1:
        if not np.isfinite(timestamps).all() or np.any(np.diff(timestamps) <= 0):
            return {
                "status": "quarantined_timestamp_non_monotonic",
                "frames": n,
                "raw_runs": [],
                "visual_runs": [],
                "rejected_drift": [],
                "unobservable_runs": [],
                "delete_ranges": [],
                "issues": [{"check": "timestamp_non_monotonic", "detail": "源 timestamp 非严格递增"}],
            }

    # 动作跳变检查（仅记录 issues，绝不自动删单帧）
    j_idx = ac_desc.get(cfg.action_jump_field, {}).get("indices", [])
    if j_idx and n > 1:
        j_diff = np.max(np.abs(np.diff(ac[:, j_idx], axis=0)), axis=1)
        jump_steps = np.flatnonzero(j_diff > cfg.action_jump_threshold).tolist()
        if jump_steps:
            issues.append(
                {
                    "check": "action_jump",
                    "feature": "action",
                    "count": len(jump_steps),
                    "frames": [s + 1 for s in jump_steps],
                    "max_jump": round(float(np.max(j_diff)), 6),
                }
            )

    # 第一层：单步静止门 (step i: frame i -> i+1)
    r_pos_idx = st_desc.get("state/robot/position", {}).get("indices", [])
    r_ori_idx = st_desc.get(cfg.state_orientation_field, {}).get("indices", [])
    base_observable = bool(r_pos_idx and r_ori_idx)
    if base_observable:
        q_valid, q_unit, q_step_angles = _quat_valid_and_angles(st[:, r_ori_idx])
        if not np.all(q_valid):
            base_observable = False
    else:
        q_unit = np.zeros((n, 4), dtype=np.float64)
        q_step_angles = np.full(max(n - 1, 0), np.inf, dtype=np.float64)

    upper_step_ok = np.ones(max(n - 1, 0), dtype=bool)
    pos_blocks: list[tuple[str, np.ndarray]] = []
    for name in cfg.state_position_fields:
        idx = st_desc.get(name, {}).get("indices", [])
        if idx:
            arr = st[:, idx]
            if name == "state/robot/position":
                step_dist = np.linalg.norm(np.diff(arr, axis=0), axis=1)
                upper_step_ok &= step_dist < cfg.step_threshold
            else:
                upper_step_ok &= np.max(np.abs(np.diff(arr, axis=0)), axis=1) < cfg.step_threshold
            pos_blocks.append((name, arr))
    for name in cfg.action_position_fields:
        idx = ac_desc.get(name, {}).get("indices", [])
        if idx:
            arr = ac[:, idx]
            upper_step_ok &= np.max(np.abs(np.diff(arr, axis=0)), axis=1) < cfg.step_threshold
            pos_blocks.append((name, arr))

    v_idx = ac_desc.get(cfg.action_velocity_field, {}).get("indices", [])
    if v_idx:
        v_mag = np.max(np.abs(ac[:, v_idx]), axis=1)
        upper_step_ok &= (v_mag[:-1] < cfg.step_threshold) & (v_mag[1:] < cfg.step_threshold)

    if base_observable:
        upper_step_ok &= q_step_angles < cfg.step_threshold

    # 先按受保护帧切分连续单步候选段，保证缺底盘位姿的子集也能进入 unobservable_runs 复核报告队列
    candidate_runs: list[tuple[int, int]] = []
    i = 0
    while i < n - 1:
        if not upper_step_ok[i]:
            i += 1
            continue
        j = i
        while j + 1 < n - 1 and upper_step_ok[j + 1]:
            j += 1
        cur = i
        for f in range(i, j + 2):
            if protected[f]:
                if (f - 1) - cur >= cfg.min_static_steps:
                    candidate_runs.append((cur, f - 1))
                cur = f + 1
        if (j + 1) - cur >= cfg.min_static_steps:
            candidate_runs.append((cur, j + 1))
        i = j + 1

    # 候选段内部检验 30 帧滑窗极差与整段跨度
    numeric_runs: list[tuple[int, int]] = []
    rejected_drift: list[tuple[int, int]] = []
    unobservable_runs: list[tuple[int, int]] = []

    for s_a, s_b in candidate_runs:
        drift = False
        for name, arr in pos_blocks:
            sl = arr[s_a : s_b + 1]
            if name == "state/robot/position":
                span = float(max(np.max(np.linalg.norm(sl - sl[0], axis=1)), np.max(np.ptp(sl, axis=0))))
            else:
                span = float(np.max(np.ptp(sl, axis=0)))
            if span >= cfg.segment_span_threshold:
                drift = True
                break
        if not drift and base_observable:
            if _max_quat_span(q_unit[s_a : s_b + 1]) >= cfg.segment_span_threshold:
                drift = True
        if not drift:
            for w in range(s_a, s_b - cfg.window_frames + 2):
                for _, arr in pos_blocks:
                    if float(np.max(np.ptp(arr[w : w + cfg.window_frames], axis=0))) >= cfg.window_span_threshold:
                        drift = True
                        break
                if drift:
                    break
        if drift:
            rejected_drift.append((s_a, s_b))
            issues.append({"check": "slow_drift_candidate", "range_frames": [s_a, s_b]})
        elif not base_observable and cfg.strict_base_observability:
            unobservable_runs.append((s_a, s_b))
            issues.append({"check": "unobservable_base_candidate", "range_frames": [s_a, s_b]})
        else:
            numeric_runs.append((s_a, s_b))

    # 第二层：多相机 0.1s 密集 8x8 局部 ROI 视觉定界门
    visual_runs: list[tuple[int, int]] = []
    for s_a, s_b in numeric_runs:
        if cfg.visual_enabled and subset_root is not None and info is not None:
            v_interval, v_diag = _visual_refine_interval(subset_root, info, ep_idx, s_a, s_b, cfg)
            if v_interval is None:
                issues.append(
                    {
                        "check": "visual_interaction_or_short",
                        "numeric_range_frames": [s_a, s_b],
                        "detail": v_diag,
                    }
                )
                continue
            visual_runs.append(v_interval)
        else:
            visual_runs.append((s_a, s_b))

    # 第三层：动作/交互侧 15 帧缓冲 + 净步数 (d_b - d_a >= min_delete_steps) 二次核验
    delete_ranges: list[tuple[int, int]] = []
    for v_a, v_b in visual_runs:
        is_head = v_a == 0
        is_tail = v_b == n - 1
        if cfg.trim_scope == "head-tail" and not (is_head or is_tail):
            issues.append({"check": "mid_episode_static_report_only", "range_frames": [v_a, v_b]})
            continue
        d_a = 0 if is_head else v_a + cfg.buffer_frames
        d_b = (n - 1) if is_tail else v_b - cfg.buffer_frames
        # 严格按步数 (d_b - d_a) 二次核验最短删除时长
        if (d_b - d_a) >= cfg.min_delete_steps:
            delete_ranges.append((d_a, d_b))
        else:
            issues.append({"check": "below_min_delete_steps_after_buffer", "range_frames": [v_a, v_b]})

    # 保护优先级与最短保留集长保护
    deleted_frames = sum(b - a + 1 for a, b in delete_ranges)
    if n < cfg.min_episode_frames:
        status = "kept_protected_short" if has_protected else "review_short_episode"
        return {
            "status": status,
            "frames": n,
            "raw_runs": numeric_runs,
            "visual_runs": visual_runs,
            "rejected_drift": rejected_drift,
            "unobservable_runs": unobservable_runs,
            "delete_ranges": [],
            "issues": issues,
        }
    if n - deleted_frames < cfg.min_episode_frames:
        issues.append(
            {
                "check": "rollback_trim_under_min_frames",
                "proposed_delete_ranges": [list(r) for r in delete_ranges],
            }
        )
        return {
            "status": "rollback_trim_under_30",
            "frames": n,
            "raw_runs": numeric_runs,
            "visual_runs": visual_runs,
            "rejected_drift": rejected_drift,
            "unobservable_runs": unobservable_runs,
            "delete_ranges": [],
            "issues": issues,
        }

    return {
        "status": "ok",
        "frames": n,
        "raw_runs": numeric_runs,
        "visual_runs": visual_runs,
        "rejected_drift": rejected_drift,
        "unobservable_runs": unobservable_runs,
        "delete_ranges": delete_ranges,
        "issues": issues,
    }


def export_six_camera_contact_sheet(
    subset_root: Path,
    info: dict,
    ep_idx: int,
    f_start: int,
    f_end: int,
    out_png: Path,
    cfg: CleaningConfig,
    title_prefix: str = "",
) -> Path:
    """为指定候选或复核区间 [f_start, f_end] 导出六路相机 × 5 采样帧的多模态联审拼图 PNG。"""
    import av
    from PIL import Image, ImageDraw, ImageFont

    fps = int(info.get("fps", cfg.fps))
    chunk = ep_idx // int(info.get("chunks_size", 1000))
    feats = info.get("features") or {}
    avail_cams = [c for c in cfg.all_cameras if c in feats and feats[c].get("dtype") == "video"]
    frames = sorted({int(round(x)) for x in np.linspace(f_start, f_end, min(5, max(2, f_end - f_start + 1)))})

    font_paths = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    font_file = next((p for p in font_paths if Path(p).exists()), None)
    f_title = ImageFont.truetype(font_file, 15) if font_file else ImageFont.load_default()
    f_label = ImageFont.truetype(font_file, 12) if font_file else ImageFont.load_default()

    grid_imgs: dict[str, dict[int, Image.Image]] = {}
    min_f, max_f = min(frames), max(frames)
    for cam in avail_cams:
        vpath = subset_root / f"videos/chunk-{chunk:03d}/{cam}/episode_{ep_idx:06d}.mp4"
        cam_map: dict[int, Image.Image] = {}
        if vpath.is_file():
            with av.open(str(vpath)) as container:
                stream = container.streams.video[0]
                if min_f > 60 and stream.time_base is not None:
                    ts = int((min_f - 30) / fps / float(stream.time_base))
                    container.seek(ts, stream=stream, backward=True, any_frame=False)
                for frame in container.decode(stream):
                    idx = (
                        int(round(float(frame.pts * stream.time_base) * fps))
                        if (frame.pts is not None and stream.time_base is not None)
                        else frame.index
                    )
                    for req in frames:
                        if req not in cam_map and abs(idx - req) <= 1:
                            cam_map[req] = frame.to_image()
                    if idx >= max_f + 1 and len(cam_map) == len(frames):
                        break
        grid_imgs[cam] = cam_map

    tw, th = 192, 120
    left_w = 165
    pad, gap = 14, 6
    W = pad * 2 + left_w + len(frames) * tw + (len(frames) - 1) * gap
    H = pad * 2 + 52 + len(avail_cams) * th + (len(avail_cams) - 1) * gap
    canvas = Image.new("RGB", (W, H), (20, 22, 27))
    draw = ImageDraw.Draw(canvas)
    title = f"{title_prefix} ep_{ep_idx:06d} [{f_start}..{f_end}] ({f_start/fps:.2f}s~{f_end/fps:.2f}s)"
    draw.text((pad, pad), title.strip(), fill=(240, 242, 245), font=f_title)
    for col_i, f_idx in enumerate(frames):
        x = pad + left_w + col_i * (tw + gap)
        draw.text((x + 4, pad + 28), f"#{f_idx} ({f_idx/fps:.2f}s)", fill=(245, 185, 65), font=f_label)
    for row_i, cam in enumerate(avail_cams):
        y = pad + 52 + row_i * (th + gap)
        short_name = cam.replace("observation.images.", "")
        draw.text((pad, y + th // 2 - 8), short_name, fill=(200, 206, 216), font=f_label)
        prev_arr = None
        for col_i, f_idx in enumerate(frames):
            x = pad + left_w + col_i * (tw + gap)
            im = grid_imgs[cam].get(f_idx)
            if im is not None:
                im_r = im.resize((tw, th))
                canvas.paste(im_r, (x, y))
                arr = np.asarray(im_r, dtype=np.float32)
                if prev_arr is not None:
                    mad = float(np.mean(np.abs(arr - prev_arr)))
                    draw.rectangle([x + 2, y + th - 18, x + 78, y + th - 2], fill=(15, 17, 22))
                    draw.text((x + 5, y + th - 17), f"Δpx={mad:.1f}", fill=(120, 220, 180) if mad > 3.0 else (170, 175, 185), font=f_label)
                prev_arr = arr
            draw.rectangle([x, y, x + tw, y + th], outline=(60, 65, 78), width=1)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png)
    return out_png


def verify_subset(
    subset_root: Path,
    cfg: CleaningConfig,
    *,
    contact_sheet_dir: Path | None = None,
    max_episodes: int | None = None,
) -> dict[str, Any]:
    """对单个 v2.1 子集运行三层漏斗清洗检测，返回子集结构化报告。"""
    import pyarrow.parquet as pq

    sub = resolve_dataset_root(subset_root)
    info = json.loads((sub / "meta" / "info.json").read_text(encoding="utf-8"))
    if info.get("codebase_version") != "v2.1":
        return {
            "subset_root": str(sub),
            "codebase_version": info.get("codebase_version"),
            "status": "skipped_non_v21",
            "total_episodes": info.get("total_episodes", 0),
            "total_frames": info.get("total_frames", 0),
            "episodes_with_cuts": 0,
            "deleted_frames": 0,
            "episodes": [],
        }

    st_desc = (info["features"].get("observation.state") or {}).get("field_descriptions") or {}
    ac_desc = (info["features"].get("action") or {}).get("field_descriptions") or {}
    total_eps = int(info["total_episodes"])
    chunk_size = int(info["chunks_size"])
    ep_limit = min(total_eps, max_episodes) if max_episodes else total_eps

    ep_reports: list[dict[str, Any]] = []
    total_deleted = 0
    eps_with_cuts = 0
    total_checked_frames = 0

    for ep_idx in range(ep_limit):
        chunk = ep_idx // chunk_size
        pq_path = sub / f"data/chunk-{chunk:03d}/episode_{ep_idx:06d}.parquet"
        tbl = pq.read_table(pq_path)
        st = np.asarray(tbl["observation.state"].to_pylist(), dtype=np.float64)
        ac = np.asarray(tbl["action"].to_pylist(), dtype=np.float64)
        ts = np.asarray(tbl["timestamp"].to_pylist(), dtype=np.float64) if "timestamp" in tbl.schema.names else None
        f_idx = np.asarray(tbl["frame_index"].to_pylist(), dtype=np.int64) if "frame_index" in tbl.schema.names else None
        protected = build_protected_mask(info, ep_idx, tbl, cfg)

        res = evaluate_episode_three_layer(
            st,
            ac,
            st_desc,
            ac_desc,
            protected,
            cfg,
            subset_root=sub,
            info=info,
            ep_idx=ep_idx,
            timestamps=ts,
            frame_indices=f_idx,
        )
        del_ranges = res["delete_ranges"]
        del_cnt = sum(b - a + 1 for a, b in del_ranges)
        total_deleted += del_cnt
        total_checked_frames += res["frames"]
        if del_ranges:
            eps_with_cuts += 1

        sheets: list[str] = []
        if contact_sheet_dir is not None:
            for tag, intervals in (("delete", del_ranges), ("drift", res["rejected_drift"]), ("unobs", res["unobservable_runs"])):
                for a, b in intervals:
                    png_name = f"{sub.parent.name}_ep{ep_idx:06d}_{tag}_{a}_{b}.png"
                    png_path = export_six_camera_contact_sheet(
                        sub, info, ep_idx, a, b, contact_sheet_dir / png_name, cfg, title_prefix=f"[{tag}] {sub.parent.name}"
                    )
                    sheets.append(str(png_path))

        ep_reports.append(
            {
                "episode_index": ep_idx,
                "status": res["status"],
                "frames": res["frames"],
                "deleted_frames": del_cnt,
                "remaining_frames": res["frames"] - del_cnt,
                "raw_runs": [list(r) for r in res["raw_runs"]],
                "visual_runs": [list(r) for r in res["visual_runs"]],
                "delete_ranges": [list(r) for r in del_ranges],
                "rejected_drift": [list(r) for r in res["rejected_drift"]],
                "unobservable_runs": [list(r) for r in res["unobservable_runs"]],
                "issues": res["issues"],
                "contact_sheets": sheets,
            }
        )

    return {
        "subset_root": str(sub),
        "codebase_version": "v2.1",
        "status": "ok",
        "total_episodes": ep_limit,
        "total_frames": total_checked_frames,
        "episodes_with_cuts": eps_with_cuts,
        "deleted_frames": total_deleted,
        "deleted_ratio_percent": round(total_deleted / max(1, total_checked_frames) * 100.0, 2),
        "episodes": ep_reports,
    }


def run_verify(
    target: Path,
    cfg: CleaningConfig,
    *,
    verbosity: int = 0,
    result_path: Path | None = None,
    contact_sheet_dir: Path | None = None,
    max_episodes: int | None = None,
    reporter: EventReporter | None = None,
) -> int:
    """与 mcap2lerobot verify 对齐：检查一个或多个子集，输出三层漏斗清洗报告。"""
    rep = reporter or EventReporter()
    if result_path is not None and result_path.exists():
        raise ToolError(f"结果报告文件已存在，拒绝覆盖：{result_path}")

    subsets = discover_subsets(target)
    if not subsets:
        raise ToolError(f"未找到任何子集：{target}")

    subset_reports = []
    for idx, sub in enumerate(subsets, 1):
        s_rep = verify_subset(sub, cfg, contact_sheet_dir=contact_sheet_dir, max_episodes=max_episodes)
        subset_reports.append(s_rep)
        rep.progress("verify", idx, len(subsets))
        print(
            f"[verify] {sub} | {s_rep['total_episodes']} 集, {s_rep['total_frames']} 帧 | "
            f"命中可裁 {s_rep['episodes_with_cuts']} 集, 拟删 {s_rep['deleted_frames']} 帧 ({s_rep.get('deleted_ratio_percent', 0)}%)",
            flush=True,
        )
        if verbosity >= 1:
            for ep in s_rep["episodes"]:
                if ep["delete_ranges"] or (verbosity >= 2 and ep["issues"]):
                    print(
                        f"  ep_{ep['episode_index']:06d} ({ep['frames']}帧 -> {ep['remaining_frames']}帧): "
                        f"delete={ep['delete_ranges']} | visual={ep['visual_runs']} | issues={len(ep['issues'])}",
                        flush=True,
                    )

    full_report = {
        "schema_version": 2,
        "tool_version": __version__,
        "config_sha256": cfg.sha256,
        "trim_scope": cfg.trim_scope,
        "long_static_s": cfg.long_static_s,
        "min_delete_s": cfg.min_delete_s,
        "buffer_frames": cfg.buffer_frames,
        "subsets": subset_reports,
    }
    if result_path is not None:
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(json.dumps(full_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        rep.log(f"清洗预览报告已写入：{result_path}")

    rep.result(
        "verify",
        ok=True,
        exit_code=0,
        result={
            "subsets": len(subset_reports),
            "episodes_with_cuts": sum(s["episodes_with_cuts"] for s in subset_reports),
            "deleted_frames": sum(s["deleted_frames"] for s in subset_reports),
            "report_file": str(result_path.resolve()) if result_path else None,
        },
    )
    return 0


_NVENC_AVAILABLE: bool | None = None


def _nvenc_available() -> bool:
    """进程内探测一次 NVIDIA h264_nvenc 硬件编码器可用性；无 GPU 或受限时回退软编。"""
    global _NVENC_AVAILABLE
    if _NVENC_AVAILABLE is not None:
        return _NVENC_AVAILABLE
    import io
    import av

    try:
        buf = io.BytesIO()
        with av.open(buf, mode="w", format="mp4") as probe:
            stream = probe.add_stream("h264_nvenc", rate=30)
            stream.width = 256
            stream.height = 256
            stream.pix_fmt = "yuv420p"
            frame = av.VideoFrame(256, 256, "yuv420p")
            frame.pts = 0
            for packet in stream.encode(frame):
                probe.mux(packet)
            for packet in stream.encode(None):
                probe.mux(packet)
        _NVENC_AVAILABLE = True
    except Exception:  # noqa: BLE001
        _NVENC_AVAILABLE = False
    return _NVENC_AVAILABLE


def _encode_kept_frames(
    src_mp4: Path,
    dst_mp4: Path,
    kept_set: set[int],
    fps: int,
    codec: str,
    options: dict[str, str],
) -> int:
    """使用指定编码器写出保留帧并重置连续 PTS (0..M-1)。"""
    from fractions import Fraction
    import av

    written = 0
    tb = Fraction(1, fps)
    with av.open(str(src_mp4)) as in_container:
        in_stream = in_container.streams.video[0]
        in_stream.thread_type = "AUTO"
        width, height = in_stream.width, in_stream.height
        pix_fmt = in_stream.pix_fmt or "yuv420p"
        with av.open(str(dst_mp4), mode="w") as out_container:
            out_stream = out_container.add_stream(codec, rate=fps)
            out_stream.width = width
            out_stream.height = height
            out_stream.pix_fmt = "yuv420p" if codec == "h264_nvenc" else pix_fmt
            out_stream.time_base = tb
            out_stream.options = options
            target_fmt = out_stream.pix_fmt
            for idx, frame in enumerate(in_container.decode(in_stream)):
                if idx in kept_set:
                    new_frame = frame.reformat(width=width, height=height, format=target_fmt)
                    new_frame.pts = written
                    new_frame.time_base = tb
                    for packet in out_stream.encode(new_frame):
                        out_container.mux(packet)
                    written += 1
            for packet in out_stream.encode(None):
                out_container.mux(packet)
    return written


def _trim_video_by_kept_indices(src_mp4: Path, dst_mp4: Path, kept_set: set[int], fps: int) -> int:
    """按 kept_indices 精确选帧重编码受裁剪集的单个 MP4；优先使用 RTX NVENC 硬编，自动回退 libx264。"""
    import av

    dst_mp4.parent.mkdir(parents=True, exist_ok=True)
    with av.open(str(src_mp4)) as probe:
        vstream = probe.streams.video[0]
        width, height = vstream.width, vstream.height
    # NVENC 硬件最小帧尺寸要求 >= 160x128；实测真机数据 (640x528 / 1280x720) 全部满足，微型单测自动走软编。
    if width >= 160 and height >= 128 and _nvenc_available():
        try:
            return _encode_kept_frames(
                src_mp4,
                dst_mp4,
                kept_set,
                fps,
                "h264_nvenc",
                {"cq": "19", "preset": "p4"},
            )
        except Exception:  # noqa: BLE001
            dst_mp4.unlink(missing_ok=True)
    return _encode_kept_frames(
        src_mp4,
        dst_mp4,
        kept_set,
        fps,
        "libx264",
        {"crf": "18", "preset": "fast"},
    )


def _remap_index(old_frame: int, old_to_new: np.ndarray, new_len: int) -> int:
    if old_frame <= 0:
        return 0
    if old_frame >= len(old_to_new):
        return max(0, new_len - 1)
    return int(old_to_new[old_frame])


def run_clean(
    source_subset: Path,
    output_subset: Path,
    cfg: CleaningConfig,
    *,
    from_report: Path | None = None,
    exclude_path: Path | None = None,
    force: bool = False,
    reporter: EventReporter | None = None,
) -> int:
    """对单个 v2.1 子集执行三层漏斗清洗裁剪，输出干净的 LeRobot v2.1 子集。"""
    import pyarrow as pa
    import pyarrow.parquet as pq

    rep = reporter or EventReporter()
    src = resolve_dataset_root(source_subset.resolve())
    out = output_subset.resolve()
    if src == out or out.is_relative_to(src) or src.is_relative_to(out):
        raise ToolError(f"源子集与输出目录不能重叠：{src} vs {out}")

    excluded_eps: set[int] = set()
    if exclude_path is not None and exclude_path.is_file():
        raw_ex = json.loads(exclude_path.read_text(encoding="utf-8"))
        for item in raw_ex if isinstance(raw_ex, list) else []:
            if isinstance(item, int):
                excluded_eps.add(item)
            elif isinstance(item, dict) and "episode_index" in item:
                excluded_eps.add(int(item["episode_index"]))

    if out.exists():
        if not force:
            raise ToolError(f"输出目录已存在（加 --force 可覆盖重新生成）：{out}")
        if not (out / "meta" / "info.json").is_file() and any(out.iterdir()):
            raise ToolError(f"--force 只允许删除已有 LeRobot 数据集目录或空目录：{out}")
        shutil.rmtree(out)

    if from_report is not None:
        loaded = json.loads(from_report.read_text(encoding="utf-8"))
        matched = [s for s in loaded.get("subsets", []) if Path(s["subset_root"]).resolve() == src]
        if not matched:
            raise ToolError(f"报告 {from_report} 中不包含源子集 {src}")
        sub_report = matched[0]
    else:
        sub_report = verify_subset(src, cfg)

    info = json.loads((src / "meta" / "info.json").read_text(encoding="utf-8"))
    fps = int(info["fps"])
    chunk_size = int(info["chunks_size"])
    feats = info["features"]
    video_keys = sorted(k for k, v in feats.items() if v.get("dtype") == "video")
    episodes_rows = [
        json.loads(line)
        for line in (src / "meta" / "episodes.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    stats_rows = {
        row["episode_index"]: row
        for row in (
            json.loads(line)
            for line in (src / "meta" / "episodes_stats.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    }

    partial = out.with_name(f".{out.name}.partial")
    if partial.exists():
        shutil.rmtree(partial)
    (partial / "meta").mkdir(parents=True)
    shutil.copy2(src / "meta" / "tasks.jsonl", partial / "meta" / "tasks.jsonl")
    if (src / "meta" / "annotations.json").is_file():
        shutil.copy2(src / "meta" / "annotations.json", partial / "meta" / "annotations.json")

    global_index_cursor = 0
    out_ep_idx = 0
    new_episodes_jsonl: list[dict] = []
    new_stats_jsonl: list[dict] = []
    provenance_episodes: list[dict] = []
    new_key_frame: dict[str, Any] = {}
    new_inst_segments: dict[str, Any] = {}
    new_take_over: dict[str, Any] = {}

    for ep_entry in sub_report["episodes"]:
        ep_idx = int(ep_entry["episode_index"])
        if ep_idx in excluded_eps:
            provenance_episodes.append(
                {
                    "source_episode_index": ep_idx,
                    "output_episode_index": None,
                    "excluded": True,
                }
            )
            continue
        del_ranges = [tuple(r) for r in ep_entry["delete_ranges"]]
        src_chunk = ep_idx // chunk_size
        dst_chunk = out_ep_idx // chunk_size
        src_pq = src / f"data/chunk-{src_chunk:03d}/episode_{ep_idx:06d}.parquet"
        dst_pq = partial / f"data/chunk-{dst_chunk:03d}/episode_{out_ep_idx:06d}.parquet"
        dst_pq.parent.mkdir(parents=True, exist_ok=True)

        tbl = pq.read_table(src_pq)
        old_n = len(tbl)
        cut_mask = np.zeros(old_n, dtype=bool)
        for a, b in del_ranges:
            cut_mask[a : b + 1] = True
        kept_indices = np.flatnonzero(~cut_mask).tolist()
        new_n = len(kept_indices)

        # 建立单调映射 old_to_new[old_f] -> 最接近的保留后帧号
        old_to_new = np.zeros(old_n, dtype=np.int64)
        cur_new = 0
        for old_f in range(old_n):
            if not cut_mask[old_f]:
                old_to_new[old_f] = cur_new
                cur_new += 1
            else:
                old_to_new[old_f] = min(cur_new, max(0, new_n - 1))

        # 切口新帧号（用于标记段中裁剪产生的非连续边界）
        cut_boundaries = []
        for a, b in del_ranges:
            if a > 0 and b < old_n - 1:
                cut_boundaries.append(int(old_to_new[b + 1]))

        if not del_ranges and out_ep_idx == ep_idx and global_index_cursor == int(tbl["index"][0].as_py()):
            shutil.copy2(src_pq, dst_pq)
        else:
            sliced = tbl.take(kept_indices) if del_ranges else tbl
            cols = {name: sliced[name] for name in sliced.schema.names}
            cols["episode_index"] = pa.array([out_ep_idx] * new_n, type=pa.int64())
            cols["frame_index"] = pa.array(np.arange(new_n, dtype=np.int64))
            cols["index"] = pa.array(np.arange(global_index_cursor, global_index_cursor + new_n, dtype=np.int64))
            if del_ranges:
                cols["timestamp"] = pa.array((np.arange(new_n, dtype=np.float64) / fps).astype(np.float32))
            pq.write_table(pa.table(cols, schema=sliced.schema), dst_pq)

        # 视频处理：未删帧直接硬链接或复制原字节；删帧集按 kept_indices 同步重编码
        kept_set = set(kept_indices)
        for cam in video_keys:
            src_vid = src / f"videos/chunk-{src_chunk:03d}/{cam}/episode_{ep_idx:06d}.mp4"
            dst_vid = partial / f"videos/chunk-{dst_chunk:03d}/{cam}/episode_{out_ep_idx:06d}.mp4"
            dst_vid.parent.mkdir(parents=True, exist_ok=True)
            if not del_ranges:
                try:
                    os.link(src_vid, dst_vid)
                except OSError:
                    shutil.copy2(src_vid, dst_vid)
            else:
                written = _trim_video_by_kept_indices(src_vid, dst_vid, kept_set, fps)
                if written != new_n:
                    raise ToolError(f"视频裁剪帧数不符 ({cam} ep {ep_idx}): 期望 {new_n}, 实际 {written}")

        # 更新 episodes.jsonl 与 episodes_stats.jsonl
        ep_meta = dict(episodes_rows[ep_idx])
        ep_meta["episode_index"] = out_ep_idx
        ep_meta["length"] = new_n
        new_episodes_jsonl.append(ep_meta)

        ep_stat = json.loads(json.dumps(stats_rows[ep_idx]))
        ep_stat["episode_index"] = out_ep_idx
        if del_ranges:
            for vec_key in ("observation.state", "action"):
                if vec_key in cols:
                    arr = np.asarray(cols[vec_key].to_pylist(), dtype=np.float64)
                    ep_stat["stats"][vec_key] = {
                        "min": np.min(arr, axis=0).tolist(),
                        "max": np.max(arr, axis=0).tolist(),
                        "mean": np.mean(arr, axis=0).tolist(),
                        "std": np.std(arr, axis=0, ddof=0).tolist(),
                        "count": [new_n],
                    }
        for idx_col, arr_vals in (
            ("episode_index", np.full(new_n, out_ep_idx, dtype=np.float64)),
            ("frame_index", np.arange(new_n, dtype=np.float64)),
            ("index", np.arange(global_index_cursor, global_index_cursor + new_n, dtype=np.float64)),
            ("timestamp", np.arange(new_n, dtype=np.float64) / fps),
        ):
            if idx_col in ep_stat["stats"]:
                ep_stat["stats"][idx_col] = {
                    "min": [float(arr_vals[0])],
                    "max": [float(arr_vals[-1])],
                    "mean": [float(np.mean(arr_vals))],
                    "std": [float(np.std(arr_vals, ddof=0))],
                    "count": [new_n],
                }
        new_stats_jsonl.append(ep_stat)

        # 重映射 info.json 中的 key_frame、instruction_segments 与 take_over
        src_ep_key, dst_ep_key = str(ep_idx), str(out_ep_idx)
        if isinstance(info.get("key_frame"), dict) and src_ep_key in info["key_frame"]:
            kf = json.loads(json.dumps(info["key_frame"][src_ep_key]))
            if del_ranges:
                for item in kf.get("dual") or []:
                    item["start"] = _remap_index(int(item.get("start", 0)), old_to_new, new_n)
                    item["end"] = _remap_index(int(item.get("end", 0)), old_to_new, new_n)
            new_key_frame[dst_ep_key] = kf
        if isinstance(info.get("instruction_segments"), dict) and src_ep_key in info["instruction_segments"]:
            segs = json.loads(json.dumps(info["instruction_segments"][src_ep_key]))
            if del_ranges:
                for seg in segs or []:
                    for fk in ("start_frame_index", "success_frame_index", "end_frame_index"):
                        if fk in seg and isinstance(seg[fk], int):
                            seg[fk] = _remap_index(seg[fk], old_to_new, new_n)
            new_inst_segments[dst_ep_key] = segs
        if isinstance(info.get("take_over"), dict) and src_ep_key in info["take_over"]:
            new_take_over[dst_ep_key] = info["take_over"][src_ep_key]

        provenance_episodes.append(
            {
                "source_episode_index": ep_idx,
                "output_episode_index": out_ep_idx,
                "source_frames": old_n,
                "output_frames": new_n,
                "delete_ranges": [list(r) for r in del_ranges],
                "cut_boundaries": cut_boundaries,
            }
        )
        global_index_cursor += new_n
        out_ep_idx += 1
        rep.progress("clean", ep_idx + 1, len(sub_report["episodes"]))

    if isinstance(info.get("key_frame"), dict):
        info["key_frame"] = new_key_frame
    if isinstance(info.get("instruction_segments"), dict):
        info["instruction_segments"] = new_inst_segments
    if isinstance(info.get("take_over"), dict):
        info["take_over"] = new_take_over
    info["total_frames"] = global_index_cursor
    info["total_episodes"] = len(new_episodes_jsonl)
    info["total_chunks"] = max(1, (len(new_episodes_jsonl) + chunk_size - 1) // chunk_size)
    info["total_videos"] = len(new_episodes_jsonl) * len(video_keys)

    (partial / "meta" / "info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (partial / "meta" / "episodes.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in new_episodes_jsonl),
        encoding="utf-8",
    )
    (partial / "meta" / "episodes_stats.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in new_stats_jsonl),
        encoding="utf-8",
    )
    provenance = {
        "schema_version": 1,
        "tool_version": __version__,
        "config_sha256": cfg.sha256,
        "source_subset": str(src),
        "trim_scope": cfg.trim_scope,
        "deleted_frames": sub_report["deleted_frames"],
        "episodes": provenance_episodes,
    }
    (partial / "meta" / "cleaning_provenance.json").write_text(
        json.dumps(provenance, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    partial.rename(out)
    rep.log(
        f"清洗完成：{out} (保留 {info['total_episodes']} 集, {info['total_frames']} 帧, "
        f"共剔除 {sub_report['deleted_frames']} 帧静止帧)"
    )
    rep.result(
        "clean",
        ok=True,
        exit_code=0,
        result={
            "output": str(out),
            "episodes": info["total_episodes"],
            "frames": info["total_frames"],
            "deleted_frames": sub_report["deleted_frames"],
        },
    )
    return 0
