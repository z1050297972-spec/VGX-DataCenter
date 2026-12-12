"""分支中性多版本 LeRobot 只读检查内核（rdp.jobs._lerobot_inspect）契约测试。

覆盖 v2.1 JSONL、v3.0 Parquet、0.6.x language/tools 特征、缺文件/权限错误、
NaN/Inf 拦截、同帧拷贝探测、量程跳变、死维/离群/短集/拓扑/残留/stats 告警以及
模拟 ffprobe 的分辨率与零 B 帧校验；并验证模块不导入 conversion/pillow/mcap。
"""

import ast
import json
import math
import os
import shutil
import stat
import sys
from dataclasses import dataclass
from fractions import Fraction
from importlib import import_module
from pathlib import Path
from typing import Any, cast

import pytest

from rdp.jobs._lerobot_inspect import (
    SubsetInspectSpec,
    inspect_lerobot_shallow,
    inspect_lerobot_subset,
)
from tests._paths import REPO_ROOT


@dataclass(frozen=True)
class _V21Options:
    """构造测试 v2.1 数据集的可选故障注入配置。"""

    num_episodes: int = 5
    frames_per_ep: int = 60
    fps: float = 30.0
    state_dim: int = 4
    action_dim: int = 4
    num_rgb_cameras: int = 3
    include_depth: bool = False
    wide_camera: bool = False
    nan_in_episode: int | None = None
    same_frame_mode: str = "none"
    range_jump_mode: str = "none"
    dead_dim: int | None = None
    outlier_value: float | None = None
    invalid_task_index: int | None = None
    with_stats: bool = True
    stats_content: str | None = None
    extra_features: dict[str, Any] | None = None
    extra_info: dict[str, Any] | None = None


def _write_parquet(path: Path, columns: dict[str, list[Any]]) -> None:
    """使用 pyarrow 写入测试 parquet 文件。"""
    pa = import_module("pyarrow")
    pq = import_module("pyarrow.parquet")
    path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.table(columns)
    pq.write_table(table, path)


def _make_fake_ffprobe(
    tmp_path: Path,
    *,
    width: int = 640,
    height: int = 480,
    codec: str = "h264",
    has_b_frames: int = 0,
    exit_code: int = 0,
    duration_s: float = 2.0,
    nb_frames: int | None = None,
) -> str:
    """生成可执行的模拟 ffprobe 脚本，返回固定视频流 JSON，不依赖系统 ffmpeg。"""
    dur_tag = f"{duration_s:.3f}".replace(".", "_")
    nf_tag = "none" if nb_frames is None else str(nb_frames)
    script = (
        tmp_path
        / f"fake_ffprobe_{width}x{height}_b{has_b_frames}_rc{exit_code}_d{dur_tag}_n{nf_tag}.py"
    )
    stream_info: dict[str, Any] = {
        "codec_name": codec,
        "width": width,
        "height": height,
        "has_b_frames": has_b_frames,
        "duration": f"{duration_s:.6f}",
    }
    if nb_frames is not None:
        stream_info["nb_frames"] = str(nb_frames)
    payload = {
        "streams": [stream_info],
        "format": {"duration": f"{duration_s:.6f}"},
    }
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"if {exit_code} != 0:\n"
        "    sys.stderr.write('Invalid data found when processing input\\n')\n"
        f"    sys.exit({exit_code})\n"
        f"print(json.dumps({payload!r}))\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(script)


def _build_v21_dataset(root: Path, options: _V21Options | None = None) -> Path:
    """在临时目录构造合法或带注入故障的 LeRobot v2.1 数据集。"""
    opts = options or _V21Options()
    (root / "meta").mkdir(parents=True, exist_ok=True)
    features: dict[str, Any] = {
        "observation.state": {
            "dtype": "float32",
            "shape": [opts.state_dim],
            "names": [f"s{i}" for i in range(opts.state_dim)],
        },
        "action": {
            "dtype": "float32",
            "shape": [opts.action_dim],
            "names": [f"a{i}" for i in range(opts.action_dim)],
        },
    }
    cam_keys: list[str] = []
    for idx in range(opts.num_rgb_cameras):
        key = f"observation.images.cam_{idx}"
        width = 1280 if (opts.wide_camera and idx == 0) else 640
        height = 480
        features[key] = {
            "dtype": "video",
            "shape": [height, width, 3],
            "names": ["height", "width", "channels"],
            "info": {"video.codec": "h264", "video.fps": opts.fps, "video.is_depth_map": False},
        }
        cam_keys.append(key)
    if opts.include_depth:
        dkey = "observation.images.head_depth"
        features[dkey] = {
            "dtype": "video",
            "shape": [480, 640, 1],
            "names": ["height", "width", "channels"],
            "info": {"video.codec": "h264", "video.fps": opts.fps, "video.is_depth_map": True},
        }
        cam_keys.append(dkey)
    if opts.extra_features:
        features.update(opts.extra_features)

    info: dict[str, Any] = {
        "codebase_version": "v2.1",
        "robot_type": "r1lite",
        "fps": opts.fps,
        "total_episodes": opts.num_episodes,
        "total_frames": opts.num_episodes * opts.frames_per_ep,
        "total_tasks": 2,
        "chunks_size": 1000,
        "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
        "video_path": "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4",
        "features": features,
    }
    if opts.extra_info:
        info.update(opts.extra_info)
    (root / "meta/info.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")

    # tasks.jsonl
    tasks_lines = [
        json.dumps({"task_index": 0, "task": "pick up the red block"}, ensure_ascii=False),
        json.dumps({"task_index": 1, "task": "place block into basket"}, ensure_ascii=False),
    ]
    (root / "meta/tasks.jsonl").write_text("\n".join(tasks_lines) + "\n", encoding="utf-8")

    # episodes.jsonl & data parquets & dummy videos
    ep_lines: list[str] = []
    for ep in range(opts.num_episodes):
        ep_lines.append(
            json.dumps(
                {
                    "episode_index": ep,
                    "tasks": ["pick up the red block"],
                    "length": opts.frames_per_ep,
                },
                ensure_ascii=False,
            )
        )
        states: list[list[float]] = []
        actions: list[list[float]] = []
        ep_col: list[int] = []
        task_col: list[int] = []
        for frame in range(opts.frames_per_ep):
            base = math.sin((ep * opts.frames_per_ep + frame) * 0.15)
            state_vec = [base + 0.1 * d for d in range(opts.state_dim)]
            action_vec = [base + 0.35 + 0.1 * d for d in range(opts.action_dim)]
            if opts.dead_dim is not None and opts.dead_dim < opts.state_dim:
                state_vec[opts.dead_dim] = 0.5
            if opts.same_frame_mode == "all" and opts.state_dim == opts.action_dim:
                action_vec = list(state_vec)
            elif (
                opts.same_frame_mode == "dim1"
                and opts.state_dim == opts.action_dim
                and opts.state_dim > 1
                and frame < int(opts.frames_per_ep * 0.85)
            ):
                action_vec[1] = state_vec[1]
            if opts.range_jump_mode == "paired" and opts.action_dim > 0:
                action_vec[0] = (base + 0.35) * 50.0
            elif opts.range_jump_mode == "intra" and opts.state_dim > 1:
                state_vec[opts.state_dim - 1] = base * 80.0
            if opts.outlier_value is not None and ep == 0 and frame == 0:
                state_vec[0] = opts.outlier_value
            if opts.nan_in_episode is not None and ep == opts.nan_in_episode and frame == 1:
                state_vec[0] = float("nan")
            states.append(state_vec)
            actions.append(action_vec)
            ep_col.append(ep)
            task_col.append(
                opts.invalid_task_index
                if (opts.invalid_task_index is not None and ep == 0 and frame == 0)
                else (ep % 2)
            )
        _write_parquet(
            root / f"data/chunk-000/episode_{ep:06d}.parquet",
            {
                "episode_index": ep_col,
                "frame_index": list(range(opts.frames_per_ep)),
                "timestamp": [frame / opts.fps for frame in range(opts.frames_per_ep)],
                "task_index": task_col,
                "observation.state": states,
                "action": actions,
            },
        )
        for key in cam_keys:
            video_file = root / f"videos/chunk-000/{key}/episode_{ep:06d}.mp4"
            video_file.parent.mkdir(parents=True, exist_ok=True)
            video_file.write_bytes(b"fake-mp4")

    (root / "meta/episodes.jsonl").write_text("\n".join(ep_lines) + "\n", encoding="utf-8")
    if opts.with_stats:
        body = (
            opts.stats_content
            if opts.stats_content is not None
            else json.dumps({"observation.state": {"mean": [0.0]}})
        )
        (root / "meta/stats.json").write_text(body, encoding="utf-8")
    return root


def _build_v30_dataset(root: Path, *, pandas_index_tasks: bool = False) -> Path:
    """在临时目录构造合法的 LeRobot v3.0 数据集（meta/tasks.parquet + meta/episodes/ parquet）。"""
    (root / "meta").mkdir(parents=True, exist_ok=True)
    fps = 30.0
    frames_per_ep = 60
    num_episodes = 4
    info = {
        "codebase_version": "v3.0",
        "robot_type": "autolife",
        "fps": fps,
        "total_episodes": num_episodes,
        "total_frames": num_episodes * frames_per_ep,
        "total_tasks": 2,
        "chunks_size": 1000,
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
        "features": {
            "observation.state": {"dtype": "float32", "shape": [2], "names": ["x", "y"]},
            "action": {"dtype": "float32", "shape": [2], "names": ["dx", "dy"]},
            "observation.images.cam_0": {
                "dtype": "video",
                "shape": [480, 640, 3],
                "names": ["height", "width", "channels"],
                "info": {"video.codec": "h264", "video.fps": fps, "video.is_depth_map": False},
            },
            "observation.images.cam_1": {
                "dtype": "video",
                "shape": [480, 640, 3],
                "names": ["height", "width", "channels"],
                "info": {"video.codec": "h264", "video.fps": fps, "video.is_depth_map": False},
            },
            "observation.images.cam_2": {
                "dtype": "video",
                "shape": [480, 640, 3],
                "names": ["height", "width", "channels"],
                "info": {"video.codec": "h264", "video.fps": fps, "video.is_depth_map": False},
            },
        },
    }
    (root / "meta/info.json").write_text(json.dumps(info), encoding="utf-8")
    (root / "meta/stats.json").write_text(
        json.dumps({"action": {"mean": [0.0, 0.0]}}), encoding="utf-8"
    )

    if pandas_index_tasks:
        _write_parquet(
            root / "meta/tasks.parquet",
            {"__index_level_0__": ["fold towel", "pour tea"], "task_index": [0, 1]},
        )
    else:
        _write_parquet(
            root / "meta/tasks.parquet",
            {"task": ["fold towel", "pour tea"], "task_index": [0, 1]},
        )

    ep_dur = frames_per_ep / fps
    _write_parquet(
        root / "meta/episodes/chunk-000/file-000.parquet",
        {
            "episode_index": list(range(num_episodes)),
            "length": [frames_per_ep] * num_episodes,
            "data/chunk_index": [0] * num_episodes,
            "data/file_index": [0] * num_episodes,
            "dataset_from_index": [ep * frames_per_ep for ep in range(num_episodes)],
            "dataset_to_index": [(ep + 1) * frames_per_ep for ep in range(num_episodes)],
            "videos/observation.images.cam_0/chunk_index": [0] * num_episodes,
            "videos/observation.images.cam_0/file_index": [0] * num_episodes,
            "videos/observation.images.cam_0/from_timestamp": [
                ep * ep_dur for ep in range(num_episodes)
            ],
            "videos/observation.images.cam_0/to_timestamp": [
                (ep + 1) * ep_dur for ep in range(num_episodes)
            ],
            "videos/observation.images.cam_1/chunk_index": [0] * num_episodes,
            "videos/observation.images.cam_1/file_index": [0] * num_episodes,
            "videos/observation.images.cam_1/from_timestamp": [
                ep * ep_dur for ep in range(num_episodes)
            ],
            "videos/observation.images.cam_1/to_timestamp": [
                (ep + 1) * ep_dur for ep in range(num_episodes)
            ],
            "videos/observation.images.cam_2/chunk_index": [0] * num_episodes,
            "videos/observation.images.cam_2/file_index": [0] * num_episodes,
            "videos/observation.images.cam_2/from_timestamp": [
                ep * ep_dur for ep in range(num_episodes)
            ],
            "videos/observation.images.cam_2/to_timestamp": [
                (ep + 1) * ep_dur for ep in range(num_episodes)
            ],
        },
    )

    ep_col: list[int] = []
    frame_col: list[int] = []
    ts_col: list[float] = []
    task_col: list[int] = []
    states: list[list[float]] = []
    actions: list[list[float]] = []
    for ep in range(num_episodes):
        for frame in range(frames_per_ep):
            val = math.sin((ep * frames_per_ep + frame) * 0.2)
            ep_col.append(ep)
            frame_col.append(frame)
            ts_col.append(frame / fps)
            task_col.append(ep % 2)
            states.append([val, val + 0.1])
            actions.append([val + 0.4, val + 0.5])
    _write_parquet(
        root / "data/chunk-000/file-000.parquet",
        {
            "episode_index": ep_col,
            "frame_index": frame_col,
            "timestamp": ts_col,
            "task_index": task_col,
            "observation.state": states,
            "action": actions,
        },
    )
    for idx in range(3):
        vfile = root / f"videos/observation.images.cam_{idx}/chunk-000/file-000.mp4"
        vfile.parent.mkdir(parents=True, exist_ok=True)
        vfile.write_bytes(b"fake-v3-mp4")
    return root


def test_module_has_no_forbidden_imports() -> None:
    """契约：_lerobot_inspect.py 严禁导入 pandas/torch/lerobot/conversion/pillow/mcap，保证跨分支零冲突。"""
    source = (REPO_ROOT / "src/rdp/jobs/_lerobot_inspect.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "import_module"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            imported.add(node.args[0].value)
    for forbidden in (
        "pandas",
        "torch",
        "torchcodec",
        "lerobot",
        "rdp.jobs.conversion",
        "PIL",
        "pillow",
        "mcap",
    ):
        assert not any(mod == forbidden or mod.startswith(f"{forbidden}.") for mod in imported), (
            f"禁止导入 {forbidden}，实际导入：{sorted(imported)}"
        )


def test_shallow_and_subset_v21_clean_dataset(tmp_path: Path) -> None:
    """契约：v2.1 完整合法数据集浅层提取与三层准入检测全绿，产出 L3 证据摘要包。"""
    ds = _build_v21_dataset(tmp_path / "clean_v21")
    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0)

    shallow = inspect_lerobot_shallow(ds)
    assert shallow.codebase_version == "v2.1"
    assert shallow.normalized_version == "2.1"
    assert shallow.robot_type == "r1lite"
    assert shallow.fps == 30.0
    assert shallow.total_episodes == 5
    assert shallow.total_frames == 300
    assert shallow.state_shape == (4,)
    assert shallow.action_shape == (4,)
    assert len(shallow.cameras) == 3
    assert all(not cam.is_depth_map for cam in shallow.cameras)
    assert not shallow.has_language_dtype
    assert not shallow.has_path_whitespace
    assert shallow.is_complete
    assert shallow.missing_items == ()
    assert shallow.permission_error is None

    result = inspect_lerobot_subset(ds, SubsetInspectSpec(), deep=False, ffprobe_bin=ffprobe)
    assert result.verdict == "pass"
    assert result.l1_fail_count == 0
    assert result.l2_warn_count == 0
    assert result.evidence.state_names == ("s0", "s1", "s2", "s3")
    assert result.evidence.action_names == ("a0", "a1", "a2", "a3")
    assert len(result.evidence.state_dim_ranges) == 4
    assert len(result.evidence.video_keys) == 3
    assert all(
        v.has_b_frames is False and v.probed_width == 640 for v in result.evidence.video_keys
    )
    assert result.evidence.sample_tasks == ("pick up the red block", "place block into basket")
    # 快速模式默认抽首/中/末 3 集（共 5 集 -> 0, 2, 4）
    assert result.evidence.sampled_episode_indices == (0, 2, 4)
    assert result.evidence.sampled_frame_count == 180


@pytest.mark.parametrize("pandas_index_tasks", [False, True])
def test_v30_parquet_dataset_inspection(tmp_path: Path, pandas_index_tasks: bool) -> None:
    """契约：v3.0 Parquet 布局（含标准与 pandas 索引列 tasks.parquet）可完整通过浅层与准入检查。"""
    ds = _build_v30_dataset(
        tmp_path / f"v30_{pandas_index_tasks}", pandas_index_tasks=pandas_index_tasks
    )
    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0, duration_s=8.0)

    shallow = inspect_lerobot_shallow(ds)
    assert shallow.normalized_version == "3.0"
    assert shallow.is_complete

    result = inspect_lerobot_subset(ds, SubsetInspectSpec(), deep=True, ffprobe_bin=ffprobe)
    assert result.verdict == "pass"
    assert result.evidence.sample_tasks == ("fold towel", "pour tea")
    assert result.evidence.sampled_episode_indices == (0, 1, 2, 3)


def test_detects_lerobot_06_language_and_tools_features(tmp_path: Path) -> None:
    """契约：正确探测 LeRobot 0.6.x 的 dtype='language' 与 info.json 的 tools 字段。"""
    ds_lang = _build_v21_dataset(
        tmp_path / "ds_lang",
        _V21Options(extra_features={"observation.language": {"dtype": "language", "shape": [1]}}),
    )
    shallow_lang = inspect_lerobot_shallow(ds_lang)
    assert shallow_lang.has_language_dtype is True
    assert shallow_lang.has_lerobot_06_features is True

    ds_tools = _build_v21_dataset(
        tmp_path / "ds_tools",
        _V21Options(extra_info={"tools": [{"name": "gripper", "type": "parallel"}]}),
    )
    shallow_tools = inspect_lerobot_shallow(ds_tools)
    assert shallow_tools.has_language_dtype is False
    assert shallow_tools.has_tools_field is True
    assert shallow_tools.has_lerobot_06_features is True


def test_missing_files_and_permission_error_do_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：缺核心元数据文件或遇到 PermissionError 时返回明确诊断，绝不抛出未捕获异常。"""
    empty_dir = tmp_path / "missing_all"
    empty_dir.mkdir()
    shallow_missing = inspect_lerobot_shallow(empty_dir)
    assert not shallow_missing.is_complete
    assert "meta/info.json" in shallow_missing.missing_items
    assert shallow_missing.permission_error is None

    # 缺 meta/episodes.jsonl 的 v2.1 目录
    partial = _build_v21_dataset(tmp_path / "partial_v21")
    (partial / "meta/episodes.jsonl").unlink()
    shallow_partial = inspect_lerobot_shallow(partial)
    assert not shallow_partial.is_complete
    assert "meta/episodes.jsonl" in shallow_partial.missing_items

    # 模拟读取 meta/info.json 抛出 PermissionError
    def raise_perm(*_args: object, **_kwargs: object) -> bytes:
        raise PermissionError("simulated EACCES on NAS")

    monkeypatch.setattr("rdp.jobs._lerobot_inspect.read_bytes_limited", raise_perm)
    shallow_perm = inspect_lerobot_shallow(partial)
    assert not shallow_perm.is_complete
    assert shallow_perm.permission_error is not None
    assert "权限不足" in shallow_perm.permission_error

    res_perm = inspect_lerobot_subset(partial, SubsetInspectSpec())
    assert res_perm.verdict == "fail"
    meta_check = next(c for c in res_perm.l1_checks if c.code == "meta_readable_and_complete")
    assert meta_check.status == "fail" and "权限不足" in meta_check.detail


def test_l1_gates_reject_nan_whitespace_invalid_task_and_b_frames(tmp_path: Path) -> None:
    """契约：L1 严格拦截路径空格、NaN 数值、无效 task_index 以及含 B 帧或分辨率不匹配的视频。"""
    # 1. NaN 在中间集被抽样拦截 + 无效 task_index + 路径含空格
    ds_bad = _build_v21_dataset(
        tmp_path / "bad dataset with space",
        _V21Options(nan_in_episode=2, invalid_task_index=99),
    )
    ffprobe_b = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=2)
    result = inspect_lerobot_subset(ds_bad, SubsetInspectSpec(), ffprobe_bin=ffprobe_b)
    assert result.verdict == "fail"
    l1_by_code = {c.code: c for c in result.l1_checks}
    assert l1_by_code["path_whitespace"].status == "fail"
    assert l1_by_code["numeric_finite"].status == "fail"
    assert "NaN/Inf" in l1_by_code["numeric_finite"].detail
    assert l1_by_code["tasks_valid"].status == "fail"
    assert "99" in l1_by_code["tasks_valid"].detail
    assert l1_by_code["video_probe"].status == "fail"
    assert "B 帧" in l1_by_code["video_probe"].detail

    # 2. 关闭 require_zero_b_frames 与 forbid_path_whitespace 时这两项放行
    ds_b_only = _build_v21_dataset(tmp_path / "bframe space ok")
    relaxed = SubsetInspectSpec(forbid_path_whitespace=False, require_zero_b_frames=False)
    res_relaxed = inspect_lerobot_subset(ds_b_only, relaxed, ffprobe_bin=ffprobe_b)
    l1_relaxed = {c.code: c for c in res_relaxed.l1_checks}
    assert l1_relaxed["path_whitespace"].status == "pass"
    assert l1_relaxed["video_probe"].status == "pass"

    # 3. 分辨率不匹配被 L1 video_probe 拦截
    ffprobe_wrong_res = _make_fake_ffprobe(tmp_path, width=320, height=240, has_b_frames=0)
    res_wrong = inspect_lerobot_subset(ds_b_only, relaxed, ffprobe_bin=ffprobe_wrong_res)
    l1_wrong = {c.code: c for c in res_wrong.l1_checks}
    assert l1_wrong["video_probe"].status == "fail"
    assert "分辨率不匹配" in l1_wrong["video_probe"].detail


def test_l2_soft_probes_detect_copy_range_jump_dead_outlier_and_topology(tmp_path: Path) -> None:
    """契约：L2 准确预警分维同帧拷贝、>=10x 量程跳变、死维、极端离群、短集、相机/高维、残留与坏 stats。"""
    ds = _build_v21_dataset(
        tmp_path / "l2_warnings",
        _V21Options(
            num_episodes=3,
            frames_per_ep=20,  # < 50 帧 -> short_episodes
            fps=90.0,  # > 60 -> fps_high
            state_dim=36,  # > 32 -> high_state_dim
            action_dim=36,
            num_rgb_cameras=1,  # < 3 -> camera_count_low
            include_depth=True,  # -> depth_camera_present
            wide_camera=True,  # 1280/480 = 2.666 >= 2.4 -> wide_stereo_camera
            same_frame_mode="dim1",  # dim 1 85% > 70% -> same_frame_copy
            range_jump_mode="paired",  # dim 0 50x -> range_jump
            dead_dim=3,  # std == 0 -> dead_dimensions
            outlier_value=25000.0,  # > 1e4 -> extreme_outliers
            stats_content='{"observation.state": {"mean": [NaN]}}',  # invalid JSON constant -> stats_validity
        ),
    )
    (ds / "data/chunk-000/leftover.parquet.aria2").write_bytes(b"partial")

    # 宽屏第一路 1280x480、深度路 640x480；这里只测 L2，关闭分辨率校验冲突直接用双匹配脚本
    ffprobe = tmp_path / "ffprobe_multi.py"
    ffprobe.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "path = sys.argv[-1]\n"
        "w = 1280 if 'cam_0' in path else 640\n"
        f"dur = '{20 / 90.0:.6f}'\n"
        "print(json.dumps({'streams': [{'codec_name': 'h264', 'width': w, 'height': 480, 'has_b_frames': 0, 'duration': dur}], 'format': {'duration': dur}}))\n",
        encoding="utf-8",
    )
    ffprobe.chmod(ffprobe.stat().st_mode | stat.S_IXUSR)

    result = inspect_lerobot_subset(ds, SubsetInspectSpec(), ffprobe_bin=str(ffprobe))
    assert result.l1_fail_count == 0
    assert result.verdict == "warn"
    l2 = {c.code: c for c in result.l2_checks}

    assert l2["same_frame_copy"].status == "warn"
    copied_dims = l2["same_frame_copy"].evidence.get("copied_dims")
    assert isinstance(copied_dims, list) and 1 in copied_dims
    assert l2["range_jump"].status == "warn"
    assert l2["dead_dimensions"].status == "warn"
    dead_state = l2["dead_dimensions"].evidence.get("dead_state_dims")
    assert isinstance(dead_state, list) and 3 in dead_state
    assert l2["extreme_outliers"].status == "warn"
    assert l2["short_episodes"].status == "warn"
    assert l2["fps_high"].status == "warn"
    assert l2["camera_count_low"].status == "warn"
    assert l2["depth_camera_present"].status == "warn"
    assert l2["wide_stereo_camera"].status == "warn"
    assert l2["high_state_dim"].status == "warn"
    assert l2["incomplete_artifacts"].status == "warn"
    assert l2["stats_validity"].status == "warn"


def _write_typed_parquet(
    path: Path,
    arrays: dict[str, Any],
    *,
    metadata: dict[bytes, bytes] | None = None,
) -> None:
    """按显式 Arrow 类型与可选 schema metadata 写入测试 parquet 文件（零 pandas 依赖）。"""
    pa = import_module("pyarrow")
    pq = import_module("pyarrow.parquet")
    path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.table(arrays)
    if metadata is not None:
        table = table.replace_schema_metadata(metadata)
    pq.write_table(table, path)


@pytest.mark.parametrize("wrap_kind", ["list", "fixed_size_list"])
def test_l1_scalar_column_list_type_gate_and_toggle(tmp_path: Path, wrap_kind: str) -> None:
    """契约：shape=[1] 标量列存为 list/fixed_size_list 时开关开启报 L1 fail 且附修复建议，关闭则 skipped。"""
    pa = import_module("pyarrow")
    ds = _build_v21_dataset(
        tmp_path / f"scalar_{wrap_kind}",
        _V21Options(
            num_episodes=2,
            frames_per_ep=60,
            extra_features={
                "timestamp": {"dtype": "float32", "shape": [1], "names": None},
                "frame_index": {"dtype": "int64", "shape": [1], "names": None},
                "episode_index": {"dtype": "int64", "shape": [1], "names": None},
                "task_index": {"dtype": "int64", "shape": [1], "names": None},
            },
        ),
    )
    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0)

    ts_type = pa.list_(pa.float32()) if wrap_kind == "list" else pa.list_(pa.float32(), 1)
    for ep in range(2):
        states = [[math.sin((ep * 60 + f) * 0.15) + 0.1 * d for d in range(4)] for f in range(60)]
        actions = [
            [math.sin((ep * 60 + f) * 0.15) + 0.35 + 0.1 * d for d in range(4)] for f in range(60)
        ]
        _write_typed_parquet(
            ds / f"data/chunk-000/episode_{ep:06d}.parquet",
            {
                "timestamp": pa.array([[float(f) / 30.0] for f in range(60)], type=ts_type),
                "frame_index": pa.array(list(range(60)), type=pa.int64()),
                "episode_index": pa.array([ep] * 60, type=pa.int64()),
                "task_index": pa.array([ep % 2] * 60, type=pa.int64()),
                "observation.state": states,
                "action": actions,
            },
        )

    strict_res = inspect_lerobot_subset(
        ds, SubsetInspectSpec(require_scalar_columns_unwrapped=True), ffprobe_bin=ffprobe
    )
    strict_l1 = {c.code: c for c in strict_res.l1_checks}
    assert strict_res.verdict == "fail"
    scalar_item = strict_l1["l1_scalar_column_list_type"]
    assert scalar_item.status == "fail"
    assert "lerobot_lingbot_adapters fix-scalar" in scalar_item.detail
    assert scalar_item.evidence["recommended_tool_id"] == "lerobot_lingbot_adapters"
    assert scalar_item.evidence["recommended_mode"] == "fix_scalar"
    violations = scalar_item.evidence["violations"]
    assert isinstance(violations, list) and len(violations) == 1
    first_v = violations[0]
    assert isinstance(first_v, dict)
    assert first_v["column"] == "timestamp"
    assert first_v["file"] == "data/chunk-000/episode_000000.parquet"

    off_res = inspect_lerobot_subset(
        ds, SubsetInspectSpec(require_scalar_columns_unwrapped=False), ffprobe_bin=ffprobe
    )
    off_l1 = {c.code: c for c in off_res.l1_checks}
    assert off_l1["l1_scalar_column_list_type"].status == "skipped"
    assert off_res.verdict == "pass"


def test_l1_scalar_check_allows_1dof_state_action_and_detects_deep_drift(tmp_path: Path) -> None:
    """契约：1-DOF observation.state/action 的 fixed_size_list<float>[1] 与 language 列绝不误杀；深度模式可捕获后片漂移。"""
    pa = import_module("pyarrow")
    ds = _build_v21_dataset(
        tmp_path / "one_dof_and_drift",
        _V21Options(
            num_episodes=2,
            frames_per_ep=60,
            state_dim=1,
            action_dim=1,
            extra_features={
                "timestamp": {"dtype": "float32", "shape": [1], "names": None},
                "observation.language": {"dtype": "language", "shape": [1], "names": None},
            },
        ),
    )
    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0)

    vec1_type = pa.list_(pa.float32(), 1)
    # 1. 两个分片的 observation.state / action 均为 fixed_size_list<float>[1]，timestamp 为纯标量 float32 -> 必须 pass。
    for ep in range(2):
        s_vals = [[math.sin((ep * 60 + f) * 0.15)] for f in range(60)]
        a_vals = [[math.sin((ep * 60 + f) * 0.15) + 0.4] for f in range(60)]
        _write_typed_parquet(
            ds / f"data/chunk-000/episode_{ep:06d}.parquet",
            {
                "timestamp": pa.array([float(f) / 30.0 for f in range(60)], type=pa.float32()),
                "frame_index": pa.array(list(range(60)), type=pa.int64()),
                "episode_index": pa.array([ep] * 60, type=pa.int64()),
                "task_index": pa.array([ep % 2] * 60, type=pa.int64()),
                "observation.state": pa.array(s_vals, type=vec1_type),
                "action": pa.array(a_vals, type=vec1_type),
                "observation.language": pa.array([["pick"]] * 60, type=pa.list_(pa.string())),
            },
        )

    spec = SubsetInspectSpec(require_scalar_columns_unwrapped=True)
    clean_res = inspect_lerobot_subset(ds, spec, deep=False, ffprobe_bin=ffprobe)
    clean_l1 = {c.code: c for c in clean_res.l1_checks}
    assert clean_l1["l1_scalar_column_list_type"].status == "pass"
    assert clean_res.l1_fail_count == 0

    # 2. 仅让第 2 个分片（episode_000001）发生标量列列表化漂移：快速模式查首片 pass，深度模式抓出漂移 fail。
    s1 = [[math.sin((60 + f) * 0.15)] for f in range(60)]
    a1 = [[math.sin((60 + f) * 0.15) + 0.4] for f in range(60)]
    _write_typed_parquet(
        ds / "data/chunk-000/episode_000001.parquet",
        {
            "timestamp": pa.array([[float(f) / 30.0] for f in range(60)], type=vec1_type),
            "frame_index": pa.array(list(range(60)), type=pa.int64()),
            "episode_index": pa.array([1] * 60, type=pa.int64()),
            "task_index": pa.array([1] * 60, type=pa.int64()),
            "observation.state": pa.array(s1, type=vec1_type),
            "action": pa.array(a1, type=vec1_type),
            "observation.language": pa.array([["pick"]] * 60, type=pa.list_(pa.string())),
        },
    )
    fast_res = inspect_lerobot_subset(ds, spec, deep=False, ffprobe_bin=ffprobe)
    assert {c.code: c for c in fast_res.l1_checks}["l1_scalar_column_list_type"].status == "pass"

    deep_res = inspect_lerobot_subset(ds, spec, deep=True, ffprobe_bin=ffprobe)
    deep_scalar = {c.code: c for c in deep_res.l1_checks}["l1_scalar_column_list_type"]
    assert deep_scalar.status == "fail"
    deep_violations = deep_scalar.evidence["violations"]
    assert isinstance(deep_violations, list) and len(deep_violations) == 1
    assert isinstance(deep_violations[0], dict)
    assert deep_violations[0]["file"] == "data/chunk-000/episode_000001.parquet"


def test_l1_v3_tasks_parquet_index_cases_and_v21_skip(tmp_path: Path) -> None:
    """契约：v3.0 tasks.parquet 严格区分 RangeIndex/普通列(fail)与字符串索引(pass)，无 metadata 按 __index_level_0__ 回退，v2.1 skipped。"""
    pa = import_module("pyarrow")
    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0, duration_s=8.0)
    ffprobe_v21 = _make_fake_ffprobe(
        tmp_path, width=640, height=480, has_b_frames=0, duration_s=2.0
    )
    strict_spec = SubsetInspectSpec(require_v3_tasks_string_index=True)

    # 1. RangeIndex + 普通 task 列 -> fail，提示 lerobot_lingbot_adapters rw-rl。
    ds_range = _build_v30_dataset(tmp_path / "v3_range_index")
    range_meta = {
        "index_columns": [{"kind": "range", "name": None, "start": 0, "stop": 2, "step": 1}],
        "columns": [
            {
                "name": "task",
                "field_name": "task",
                "pandas_type": "unicode",
                "numpy_type": "object",
            },
            {
                "name": "task_index",
                "field_name": "task_index",
                "pandas_type": "int64",
                "numpy_type": "int64",
            },
        ],
    }
    _write_typed_parquet(
        ds_range / "meta/tasks.parquet",
        {
            "task": pa.array(["fold towel", "pour tea"], type=pa.string()),
            "task_index": pa.array([0, 1], type=pa.int64()),
        },
        metadata={b"pandas": json.dumps(range_meta).encode("utf-8")},
    )
    res_range = inspect_lerobot_subset(ds_range, strict_spec, ffprobe_bin=ffprobe)
    item_range = {c.code: c for c in res_range.l1_checks}["l1_v3_tasks_parquet_index"]
    assert res_range.verdict == "fail"
    assert item_range.status == "fail"
    assert "lerobot_lingbot_adapters rw-rl" in item_range.detail
    assert item_range.evidence["has_pandas_metadata"] is True
    assert item_range.evidence["recommended_tool_id"] == "lerobot_lingbot_adapters"
    assert item_range.evidence["recommended_mode"] == "rw_rl"

    # 开关关闭时跳过，不误判 fail。
    res_off = inspect_lerobot_subset(
        ds_range, SubsetInspectSpec(require_v3_tasks_string_index=False), ffprobe_bin=ffprobe
    )
    assert {c.code: c for c in res_off.l1_checks}["l1_v3_tasks_parquet_index"].status == "skipped"
    assert res_off.verdict == "pass"

    # 2. pandas 未命名字符串索引（__index_level_0__）-> pass。
    ds_unnamed = _build_v30_dataset(tmp_path / "v3_unnamed_str_index")
    unnamed_meta = {
        "index_columns": ["__index_level_0__"],
        "columns": [
            {
                "name": "task_index",
                "field_name": "task_index",
                "pandas_type": "int64",
                "numpy_type": "int64",
            },
            {
                "name": None,
                "field_name": "__index_level_0__",
                "pandas_type": "unicode",
                "numpy_type": "object",
            },
        ],
    }
    _write_typed_parquet(
        ds_unnamed / "meta/tasks.parquet",
        {
            "task_index": pa.array([0, 1], type=pa.int64()),
            "__index_level_0__": pa.array(["fold towel", "pour tea"], type=pa.string()),
        },
        metadata={b"pandas": json.dumps(unnamed_meta).encode("utf-8")},
    )
    res_unnamed = inspect_lerobot_subset(ds_unnamed, strict_spec, ffprobe_bin=ffprobe)
    assert {c.code: c for c in res_unnamed.l1_checks}["l1_v3_tasks_parquet_index"].status == "pass"
    assert res_unnamed.verdict == "pass"

    # 3. pandas 具名字符串索引（例如 index name='task'）-> pass。
    ds_named = _build_v30_dataset(tmp_path / "v3_named_str_index")
    named_meta = {
        "index_columns": ["task"],
        "columns": [
            {
                "name": "task_index",
                "field_name": "task_index",
                "pandas_type": "int64",
                "numpy_type": "int64",
            },
            {
                "name": "task",
                "field_name": "task",
                "pandas_type": "unicode",
                "numpy_type": "object",
            },
        ],
    }
    _write_typed_parquet(
        ds_named / "meta/tasks.parquet",
        {
            "task_index": pa.array([0, 1], type=pa.int64()),
            "task": pa.array(["fold towel", "pour tea"], type=pa.string()),
        },
        metadata={b"pandas": json.dumps(named_meta).encode("utf-8")},
    )
    res_named = inspect_lerobot_subset(ds_named, strict_spec, ffprobe_bin=ffprobe)
    assert {c.code: c for c in res_named.l1_checks}["l1_v3_tasks_parquet_index"].status == "pass"
    assert res_named.verdict == "pass"

    # 4. 无 pandas metadata：有字符串 __index_level_0__ -> pass；仅普通 task 列 -> fail。
    ds_no_meta_ok = _build_v30_dataset(tmp_path / "v3_no_meta_ok", pandas_index_tasks=True)
    res_no_meta_ok = inspect_lerobot_subset(ds_no_meta_ok, strict_spec, ffprobe_bin=ffprobe)
    item_no_meta_ok = {c.code: c for c in res_no_meta_ok.l1_checks}["l1_v3_tasks_parquet_index"]
    assert item_no_meta_ok.status == "pass"
    assert item_no_meta_ok.evidence["has_pandas_metadata"] is False

    ds_no_meta_bad = _build_v30_dataset(tmp_path / "v3_no_meta_bad", pandas_index_tasks=False)
    res_no_meta_bad = inspect_lerobot_subset(ds_no_meta_bad, strict_spec, ffprobe_bin=ffprobe)
    item_no_meta_bad = {c.code: c for c in res_no_meta_bad.l1_checks}["l1_v3_tasks_parquet_index"]
    assert item_no_meta_bad.status == "fail"
    assert item_no_meta_bad.evidence["has_pandas_metadata"] is False

    # 5. v2.1 使用 tasks.jsonl -> 不适用，稳定返回 skipped。
    ds_v21 = _build_v21_dataset(tmp_path / "v21_tasks_skip")
    res_v21 = inspect_lerobot_subset(ds_v21, strict_spec, ffprobe_bin=ffprobe_v21)
    assert {c.code: c for c in res_v21.l1_checks}["l1_v3_tasks_parquet_index"].status == "skipped"
    assert res_v21.verdict == "pass"


def test_lerobot_inspect_ignores_hidden_staging_dirs(tmp_path: Path) -> None:
    """契约（Contract C2）：LeRobot 探测拒绝直接检核 .incoming*/.rdp-staging，且忽略目录内同级隐藏暂存子目录。"""
    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0, duration_s=8.0)

    # 1. 直接指向 .incoming-tmp 或 .rdp-staging -> 浅层判定不完整，不认作正式数据集。
    staged = _build_v30_dataset(tmp_path / ".incoming-tmp")
    shallow_staged = inspect_lerobot_shallow(staged)
    assert shallow_staged.is_complete is False
    assert shallow_staged.parse_error is not None and "隐藏归档暂存" in shallow_staged.parse_error

    # 原子改名为正式目录后正常通过。
    formal = staged.rename(tmp_path / "formal_after_mv")
    assert inspect_lerobot_shallow(formal).is_complete is True

    # 2. 正式数据集内部存在 .incoming/.rdp-staging 子目录（含 .parquet 与 .aria2）时统一忽略，不污染计数与残留检查。
    (formal / "data" / ".incoming_partial").mkdir(parents=True)
    (formal / "data" / ".incoming_partial" / "orphan.parquet").write_bytes(b"not-a-parquet")
    (formal / ".rdp-staging").mkdir(parents=True)
    (formal / ".rdp-staging" / "download.aria2").write_text("tmp", encoding="utf-8")

    result = inspect_lerobot_subset(formal, SubsetInspectSpec(), deep=True, ffprobe_bin=ffprobe)
    assert result.verdict == "pass"
    l2_by_code = {c.code: c for c in result.l2_checks}
    assert l2_by_code["incomplete_artifacts"].status == "pass"


@pytest.mark.parametrize(
    "fake_text",
    ["", "   ", '""', "''", "valid", "VALID", "none", "None", "null", "NULL", "n/a", "N/A"],
)
def test_tasks_valid_rejects_empty_and_placeholder_instructions(
    tmp_path: Path, fake_text: str
) -> None:
    """契约：tasks_valid 拦截空白、空引号与 valid/none/null/n/a 等大小写不敏感占位假任务（v2.1 与 v3.0 均生效）。"""
    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0)

    # 1. v2.1 tasks.jsonl 含假指令 -> L1 fail。
    ds_v21 = _build_v21_dataset(tmp_path / "v21_fake_task")
    (ds_v21 / "meta/tasks.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"task_index": 0, "task": fake_text}),
                json.dumps({"task_index": 1, "task": "place block into basket"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    res_v21 = inspect_lerobot_subset(ds_v21, SubsetInspectSpec(), ffprobe_bin=ffprobe)
    assert res_v21.verdict == "fail"
    t_v21 = {c.code: c for c in res_v21.l1_checks}["tasks_valid"]
    assert t_v21.status == "fail"
    assert "假任务" in t_v21.detail

    # 2. v3.0 tasks.parquet 含假指令 -> L1 fail。
    ds_v30 = _build_v30_dataset(tmp_path / "v30_fake_task", pandas_index_tasks=True)
    _write_parquet(
        ds_v30 / "meta/tasks.parquet",
        {"__index_level_0__": [fake_text, "pour tea"], "task_index": [0, 1]},
    )
    res_v30 = inspect_lerobot_subset(ds_v30, SubsetInspectSpec(), ffprobe_bin=ffprobe)
    assert res_v30.verdict == "fail"
    assert {c.code: c for c in res_v30.l1_checks}["tasks_valid"].status == "fail"


def test_tasks_valid_allows_real_instruction_containing_placeholder_substring(
    tmp_path: Path,
) -> None:
    """契约：仅整条文本命中占位词才拦，包含 valid/none 等子串的真实指令正常放行。"""
    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0)
    ds = _build_v21_dataset(tmp_path / "v21_real_task")
    (ds / "meta/tasks.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"task_index": 0, "task": "place red cup into valid target zone"}),
                json.dumps({"task_index": 1, "task": "pick up cup when none are stacked"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    res = inspect_lerobot_subset(ds, SubsetInspectSpec(), ffprobe_bin=ffprobe)
    assert res.verdict == "pass"
    assert {c.code: c for c in res.l1_checks}["tasks_valid"].status == "pass"


def test_parquet_video_symmetry_catches_missing_and_orphan_videos_in_fast_mode(
    tmp_path: Path,
) -> None:
    """契约：Parquet 与视频集数/文件对称性在快速模式亦全量检出非抽样集缺失（类似 10,040 parquet vs 10,039 mp4）及孤儿视频。"""
    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0)

    # 1. v2.1 共 5 集：快速模式仅抽 [0, 2, 4]，删除未抽样的第 1 集 mp4 -> L1 parquet_video_symmetry 必须拦截。
    ds_missing = _build_v21_dataset(tmp_path / "v21_missing_mid_mp4", _V21Options(num_episodes=5))
    (ds_missing / "videos/chunk-000/observation.images.cam_0/episode_000001.mp4").unlink()
    res_missing = inspect_lerobot_subset(
        ds_missing, SubsetInspectSpec(sample_episodes=3), deep=False, ffprobe_bin=ffprobe
    )
    assert res_missing.verdict == "fail"
    l1_missing = {c.code: c for c in res_missing.l1_checks}
    assert l1_missing["video_probe"].status == "pass"  # 抽样集 0/2/4 完好
    assert l1_missing["parquet_video_symmetry"].status == "fail"
    assert "episode_000001.mp4" in l1_missing["parquet_video_symmetry"].detail

    # 2. v2.1 多出 1 个孤儿 mp4 -> L1 parquet_video_symmetry 拦截。
    ds_orphan = _build_v21_dataset(tmp_path / "v21_orphan_mp4", _V21Options(num_episodes=5))
    (ds_orphan / "videos/chunk-000/observation.images.cam_1/episode_000099.mp4").write_bytes(
        b"orphan"
    )
    res_orphan = inspect_lerobot_subset(
        ds_orphan, SubsetInspectSpec(), deep=False, ffprobe_bin=ffprobe
    )
    assert res_orphan.verdict == "fail"
    assert {c.code: c for c in res_orphan.l1_checks}["parquet_video_symmetry"].status == "fail"
    assert "孤儿" in {c.code: c for c in res_orphan.l1_checks}["parquet_video_symmetry"].detail

    # 3. v3.0 缺失单个相机分片视频 -> L1 parquet_video_symmetry 拦截。
    ds_v3_missing = _build_v30_dataset(tmp_path / "v30_missing_mp4")
    (ds_v3_missing / "videos/observation.images.cam_2/chunk-000/file-000.mp4").unlink()
    res_v3 = inspect_lerobot_subset(
        ds_v3_missing, SubsetInspectSpec(), deep=False, ffprobe_bin=ffprobe
    )
    assert res_v3.verdict == "fail"
    assert {c.code: c for c in res_v3.l1_checks}["parquet_video_symmetry"].status == "fail"


def test_lingbot_vla_v2_template_warns_sub3_cameras_and_diagnoses_scalar_lists(
    tmp_path: Path,
) -> None:
    """契约：LingBot-VLA v2 模板对合法单/双目（<3 相机）仅产 L2 warning 而非 L1 硬阻断，并清晰诊断 shape:[1] 标量列表列。"""
    from rdp.jobs.model_registry.arch_check import to_subset_inspect_spec
    from rdp.models.templates import BUILTIN_TEMPLATES, lingbot_vla_v2_spec

    lingbot_tpl = next(t for t in BUILTIN_TEMPLATES if t.template_id == "lingbot_vla_v2")
    assert lingbot_tpl.check_spec.min_cameras_warn == 3
    assert lingbot_tpl.check_spec.require_scalar_columns_unwrapped is True
    inspect_spec = to_subset_inspect_spec(lingbot_vla_v2_spec())
    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0)

    # 1. 合法单目与双目数据集：L1 零失败，整体 verdict 为 warn，L2 camera_count_low 为 warn。
    for cam_count in (1, 2):
        ds_cam = _build_v21_dataset(
            tmp_path / f"lingbot_{cam_count}cam", _V21Options(num_rgb_cameras=cam_count)
        )
        res = inspect_lerobot_subset(ds_cam, inspect_spec, deep=False, ffprobe_bin=ffprobe)
        assert res.l1_fail_count == 0, res.l1_checks
        assert res.verdict == "warn"
        l2_cam = {c.code: c for c in res.l2_checks}["camera_count_low"]
        assert l2_cam.status == "warn"
        assert "不阻断 L1" in l2_cam.detail

    # 2. shape=[1] 标量列存为 Arrow list<float> -> L1 l1_scalar_column_list_type 清晰诊断并推荐修复工具。
    pa = import_module("pyarrow")
    ds_scalar = _build_v21_dataset(
        tmp_path / "lingbot_scalar_list",
        _V21Options(
            num_episodes=2,
            frames_per_ep=60,
            extra_features={"timestamp": {"dtype": "float32", "shape": [1]}},
        ),
    )
    for ep in range(2):
        states = [[math.sin((ep * 60 + f) * 0.15) + 0.1 * d for d in range(4)] for f in range(60)]
        actions = [
            [math.sin((ep * 60 + f) * 0.15) + 0.35 + 0.1 * d for d in range(4)] for f in range(60)
        ]
        _write_typed_parquet(
            ds_scalar / f"data/chunk-000/episode_{ep:06d}.parquet",
            {
                "timestamp": pa.array(
                    [[float(f) / 30.0] for f in range(60)], type=pa.list_(pa.float32())
                ),
                "frame_index": pa.array(list(range(60)), type=pa.int64()),
                "episode_index": pa.array([ep] * 60, type=pa.int64()),
                "task_index": pa.array([ep % 2] * 60, type=pa.int64()),
                "observation.state": states,
                "action": actions,
            },
        )
    res_scalar = inspect_lerobot_subset(ds_scalar, inspect_spec, deep=False, ffprobe_bin=ffprobe)
    assert res_scalar.verdict == "fail"
    scalar_item = {c.code: c for c in res_scalar.l1_checks}["l1_scalar_column_list_type"]
    assert scalar_item.status == "fail"
    assert "timestamp" in scalar_item.detail
    assert scalar_item.evidence["recommended_tool_id"] == "lerobot_lingbot_adapters"
    assert scalar_item.evidence["recommended_mode"] == "fix_scalar"


def _write_real_mp4(
    path: Path,
    *,
    num_frames: int,
    fps: Fraction,
    width: int = 64,
    height: int = 48,
    bframes: int = 0,
    fragmented: bool = False,
) -> None:
    """使用 PyAV 在纯 CPU 上生成真实 H.264 MP4 夹具（支持零 B 帧、含 B 帧与 fragmented MP4）。"""
    av_mod = import_module("av")
    path.parent.mkdir(parents=True, exist_ok=True)
    container_opts = {"movflags": "frag_keyframe+empty_moov"} if fragmented else {}
    with av_mod.open(str(path), mode="w", options=container_opts) as out:
        stream = out.add_stream("libx264", rate=fps)
        stream.width = width
        stream.height = height
        stream.pix_fmt = "yuv420p"
        stream.options = {"bf": str(bframes), "preset": "ultrafast"}
        for idx in range(num_frames):
            frame = av_mod.VideoFrame(width, height, "yuv420p")
            frame.planes[0].update(bytes([(idx * 17) % 256]) * (width * height))
            for pkt in stream.encode(frame):
                out.mux(pkt)
        for pkt in stream.encode():
            out.mux(pkt)


@dataclass(frozen=True)
class RealV3Options:
    """构造含真实 H.264 MP4 的 LeRobot v3.0 回归夹具配置。"""

    num_episodes: int = 7
    frames_per_ep: int = 31
    fps: Fraction = Fraction(31, 2)
    bad_clock_episode: int | None = None
    bad_clock_hz: float = 62.0
    ep_override_segments: dict[int, tuple[float, float]] | None = None
    bframes: int = 0
    fragmented: bool = False
    num_cameras: int = 3


def build_real_v3_dataset(root: Path, options: RealV3Options | None = None) -> Path:
    """构造含真实 H.264 MP4、v3 共享视频段与窄列投影冗余 stats 列的合成 LeRobot v3.0 数据集。"""
    opts = options or RealV3Options()
    fps_float = float(opts.fps)
    ep_dur = opts.frames_per_ep / fps_float
    (root / "meta").mkdir(parents=True, exist_ok=True)
    features: dict[str, Any] = {
        "observation.state": {"dtype": "float32", "shape": [2], "names": ["x", "y"]},
        "action": {"dtype": "float32", "shape": [2], "names": ["dx", "dy"]},
    }
    cam_keys: list[str] = []
    for idx in range(opts.num_cameras):
        key = f"observation.images.cam_{idx}"
        features[key] = {
            "dtype": "video",
            "shape": [48, 64, 3],
            "names": ["height", "width", "channels"],
            "info": {"video.codec": "h264", "video.fps": fps_float, "video.is_depth_map": False},
        }
        cam_keys.append(key)

    info = {
        "codebase_version": "v3.0",
        "robot_type": "autolife",
        "fps": fps_float,
        "total_episodes": opts.num_episodes,
        "total_frames": opts.num_episodes * opts.frames_per_ep,
        "total_tasks": 1,
        "chunks_size": 1000,
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
        "features": features,
    }
    (root / "meta/info.json").write_text(json.dumps(info), encoding="utf-8")
    (root / "meta/stats.json").write_text(
        json.dumps(
            {
                "observation.state": {
                    "min": [-1.0, -1.0],
                    "max": [1.0, 1.0],
                    "mean": [0.0, 0.0],
                    "std": [0.5, 0.5],
                }
            }
        ),
        encoding="utf-8",
    )
    _write_parquet(
        root / "meta/tasks.parquet",
        {"__index_level_0__": ["pick red mug"], "task_index": [0]},
    )

    overrides = opts.ep_override_segments or {}
    ep_cols: dict[str, list[Any]] = {
        "episode_index": list(range(opts.num_episodes)),
        "length": [opts.frames_per_ep] * opts.num_episodes,
        "data/chunk_index": [0] * opts.num_episodes,
        "data/file_index": [0] * opts.num_episodes,
        "dataset_from_index": [ep * opts.frames_per_ep for ep in range(opts.num_episodes)],
        "dataset_to_index": [(ep + 1) * opts.frames_per_ep for ep in range(opts.num_episodes)],
        # 故意写入额外巨型 stats 冗余列，验证窄列投影只读必需列。
        "stats/observation.state/mean": [[0.0, 0.0] for _ in range(opts.num_episodes)],
    }
    for key in cam_keys:
        froms: list[float] = []
        tos: list[float] = []
        for ep in range(opts.num_episodes):
            start_s, end_s = overrides.get(ep, (ep * ep_dur, (ep + 1) * ep_dur))
            froms.append(start_s)
            tos.append(end_s)
        ep_cols[f"videos/{key}/chunk_index"] = [0] * opts.num_episodes
        ep_cols[f"videos/{key}/file_index"] = [0] * opts.num_episodes
        ep_cols[f"videos/{key}/from_timestamp"] = froms
        ep_cols[f"videos/{key}/to_timestamp"] = tos
    _write_parquet(root / "meta/episodes/chunk-000/file-000.parquet", ep_cols)

    ep_col: list[int] = []
    frame_col: list[int] = []
    ts_col: list[float] = []
    task_col: list[int] = []
    states: list[list[float]] = []
    actions: list[list[float]] = []
    for ep in range(opts.num_episodes):
        ep_hz = opts.bad_clock_hz if opts.bad_clock_episode == ep else fps_float
        for frame in range(opts.frames_per_ep):
            val = math.sin((ep * opts.frames_per_ep + frame) * 0.2)
            ep_col.append(ep)
            frame_col.append(frame)
            ts_col.append(frame / ep_hz)
            task_col.append(0)
            states.append([val, val + 0.1])
            actions.append([val + 0.4, val + 0.5])
    _write_parquet(
        root / "data/chunk-000/file-000.parquet",
        {
            "episode_index": ep_col,
            "frame_index": frame_col,
            "timestamp": ts_col,
            "task_index": task_col,
            "observation.state": states,
            "action": actions,
        },
    )

    total_frames = opts.num_episodes * opts.frames_per_ep
    for idx, key in enumerate(cam_keys):
        vpath = root / f"videos/{key}/chunk-000/file-000.mp4"
        if idx == 0:
            _write_real_mp4(
                vpath,
                num_frames=total_frames,
                fps=opts.fps,
                width=64,
                height=48,
                bframes=opts.bframes,
                fragmented=opts.fragmented,
            )
        else:
            vpath.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(
                root / f"videos/{cam_keys[0]}/chunk-000/file-000.mp4",
                vpath,
            )
    return root


def test_v3_mid_episode_4x_clock_mismatch_shared_mp4_dedup_and_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约（C5 回归 1）：中段 4x 错钟在 quick 标 sampled（允许漏检），deep 全量定位并阻断；共享 MP4 仅探一次、越界区间与 v2 时长错位必失败。"""
    av_mod = import_module("av")
    pq_mod = import_module("pyarrow.parquet")

    # 1. 7 集 15.5fps v3 数据集，第 2 集（非首/中/末抽样集 [0, 3, 6]）为 62Hz 错钟；同时验证窄列投影跳过 stats 冗余列。
    ds_clock = build_real_v3_dataset(
        tmp_path / "v3_4x_clock",
        RealV3Options(
            num_episodes=7,
            frames_per_ep=31,
            fps=Fraction(31, 2),
            bad_clock_episode=2,
            bad_clock_hz=62.0,
        ),
    )
    projected_ep_cols: list[list[str] | None] = []
    orig_iter_batches = pq_mod.ParquetFile.iter_batches

    def track_iter_batches(self: Any, *args: Any, **kwargs: Any) -> Any:
        cols = kwargs.get("columns")
        if cols is not None and "episode_index" in cols and "length" in cols:
            projected_ep_cols.append(list(cols))
        return orig_iter_batches(self, *args, **kwargs)

    monkeypatch.setattr(pq_mod.ParquetFile, "iter_batches", track_iter_batches)
    quick_res = inspect_lerobot_subset(
        ds_clock, SubsetInspectSpec(sample_episodes=3, min_episode_frames_warn=1), deep=False
    )
    monkeypatch.undo()
    assert projected_ep_cols
    assert all(
        cols is not None and "stats/observation.state/mean" not in cols
        for cols in projected_ep_cols
    )
    quick_tl = {c.code: c for c in quick_res.l1_checks}["episode_timeline"]
    assert quick_res.coverage == "sampled"
    assert quick_tl.coverage == "sampled"
    assert quick_tl.checked == 3 and quick_tl.expected == 7
    assert quick_res.verdict == "pass"

    deep_res = inspect_lerobot_subset(
        ds_clock, SubsetInspectSpec(sample_episodes=3, min_episode_frames_warn=1), deep=True
    )
    deep_tl = {c.code: c for c in deep_res.l1_checks}["episode_timeline"]
    assert deep_res.verdict == "fail"
    assert deep_tl.status == "fail"
    assert deep_tl.coverage == "full"
    assert deep_tl.checked == 7 and deep_tl.expected == 7
    failed_eps = deep_tl.evidence.get("failed_episodes")
    assert isinstance(failed_eps, list) and 2 in failed_eps

    # 2. 两集共用一个物理 MP4（每路相机仅 1 个文件）：验证每个物理文件仅调用 av.open 1 次且深检全绿。
    ds_shared = build_real_v3_dataset(
        tmp_path / "v3_shared_mp4",
        RealV3Options(num_episodes=2, frames_per_ep=31, fps=Fraction(31, 2), num_cameras=1),
    )
    av_open_calls = 0
    orig_av_open = av_mod.open

    def counted_av_open(*args: Any, **kwargs: Any) -> Any:
        nonlocal av_open_calls
        av_open_calls += 1
        return orig_av_open(*args, **kwargs)

    monkeypatch.setattr(av_mod, "open", counted_av_open)
    res_shared = inspect_lerobot_subset(
        ds_shared, SubsetInspectSpec(min_cameras_warn=0, min_episode_frames_warn=1), deep=True
    )
    monkeypatch.undo()
    assert res_shared.verdict == "pass"
    assert res_shared.coverage == "full"
    assert av_open_calls == 1
    vp_item = {c.code: c for c in res_shared.l1_checks}["video_probe"]
    assert vp_item.evidence["pyav_files"] == 1
    assert vp_item.evidence["ffprobe_fallback_files"] == 0

    # 3. 保持段长恰好等于 N/f（2.0s），但 [3.0, 5.0) 越出物理 MP4 实际时长（4.0s）-> 必失败。
    ds_oob = build_real_v3_dataset(
        tmp_path / "v3_oob_segment",
        RealV3Options(
            num_episodes=2,
            frames_per_ep=31,
            fps=Fraction(31, 2),
            ep_override_segments={1: (3.0, 5.0)},
            num_cameras=1,
        ),
    )
    res_oob = inspect_lerobot_subset(
        ds_oob, SubsetInspectSpec(min_cameras_warn=0, min_episode_frames_warn=1), deep=True
    )
    oob_tl = {c.code: c for c in res_oob.l1_checks}["episode_timeline"]
    assert res_oob.verdict == "fail"
    assert oob_tl.status == "fail"
    assert "超出物理 MP4 实际时长" in oob_tl.detail

    # 4. v2 独立 MP4 时长与 N/f 或 M/f 不匹配（60 帧 @ 30fps 期望 2.0s，视频实测 4.0s 或 M=120）-> 必失败。
    ds_v2 = _build_v21_dataset(
        tmp_path / "v2_bad_dur", _V21Options(num_episodes=1, frames_per_ep=60)
    )
    ff_wrong_dur = _make_fake_ffprobe(tmp_path, duration_s=4.0, nb_frames=120)
    res_v2_dur = inspect_lerobot_subset(
        ds_v2, SubsetInspectSpec(), deep=True, ffprobe_bin=ff_wrong_dur
    )
    assert res_v2_dur.verdict == "fail"
    assert {c.code: c for c in res_v2_dur.l1_checks}["episode_timeline"].status == "fail"
    ff_wrong_m = _make_fake_ffprobe(tmp_path, duration_s=2.0, nb_frames=120)
    res_v2_m = inspect_lerobot_subset(ds_v2, SubsetInspectSpec(), deep=True, ffprobe_bin=ff_wrong_m)
    assert res_v2_m.verdict == "fail"
    assert "M/f=" in {c.code: c for c in res_v2_m.l1_checks}["episode_timeline"].detail


def test_pyav_normal_fragmented_unknown_frames_corrupt_and_missing_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约（C5 回归 2）：普通 MP4 走 PyAV、fragmented/缺帧数单文件回退 ffprobe、损坏 MP4 必报 fail、缺证据报 incomplete。"""
    av_mod = import_module("av")
    ffprobe_real = shutil.which("ffprobe") or "ffprobe"
    spec = SubsetInspectSpec(min_cameras_warn=0, min_episode_frames_warn=1)

    # 1. 普通零 B 帧 MP4 -> 纯 PyAV 通过，ffprobe 回退数为 0。
    ds_normal = build_real_v3_dataset(
        tmp_path / "pyav_normal",
        RealV3Options(
            num_episodes=2, frames_per_ep=30, fps=Fraction(30, 1), bframes=0, num_cameras=3
        ),
    )
    res_norm = inspect_lerobot_subset(ds_normal, spec, deep=True, ffprobe_bin=ffprobe_real)
    assert res_norm.verdict == "pass"
    assert res_norm.coverage == "full"
    vp_norm = {c.code: c for c in res_norm.l1_checks}["video_probe"]
    assert vp_norm.evidence["pyav_files"] == 3
    assert vp_norm.evidence["ffprobe_fallback_files"] == 0
    assert all(v.probe_source == "pyav" for v in res_norm.evidence.video_keys)

    # 2. 含 B 帧真实 MP4 -> PyAV 直接拦截。
    ds_bframes = build_real_v3_dataset(
        tmp_path / "pyav_bframes",
        RealV3Options(
            num_episodes=1, frames_per_ep=30, fps=Fraction(30, 1), bframes=2, num_cameras=1
        ),
    )
    res_bf = inspect_lerobot_subset(ds_bframes, spec, deep=True, ffprobe_bin=ffprobe_real)
    assert res_bf.verdict == "fail"
    assert "B 帧" in {c.code: c for c in res_bf.l1_checks}["video_probe"].detail

    # 3. Fragmented MP4（PyAV frames==0）-> 自动单文件回退有界 ffprobe -count_packets 并完整通过。
    ds_frag = build_real_v3_dataset(
        tmp_path / "pyav_fragmented",
        RealV3Options(
            num_episodes=2, frames_per_ep=30, fps=Fraction(30, 1), fragmented=True, num_cameras=1
        ),
    )
    res_frag = inspect_lerobot_subset(ds_frag, spec, deep=True, ffprobe_bin=ffprobe_real)
    assert res_frag.verdict == "pass"
    assert res_frag.coverage == "full"
    vp_frag = {c.code: c for c in res_frag.l1_checks}["video_probe"]
    assert vp_frag.evidence["ffprobe_fallback_files"] == 1
    assert res_frag.evidence.video_keys[0].probe_source == "pyav+ffprobe"

    # 4. 仅 1 路相机替换为 fragmented MP4（nb_frames==0）-> 仅对该单文件回退 ffprobe，其余 2 路保持 PyAV。
    ds_mixed = build_real_v3_dataset(
        tmp_path / "pyav_mixed_fallback",
        RealV3Options(
            num_episodes=2, frames_per_ep=30, fps=Fraction(30, 1), bframes=0, num_cameras=3
        ),
    )
    _write_real_mp4(
        ds_mixed / "videos/observation.images.cam_1/chunk-000/file-000.mp4",
        num_frames=60,
        fps=Fraction(30, 1),
        width=64,
        height=48,
        bframes=0,
        fragmented=True,
    )
    res_partial = inspect_lerobot_subset(ds_mixed, spec, deep=True, ffprobe_bin=ffprobe_real)
    assert res_partial.verdict == "pass"
    vp_part = {c.code: c for c in res_partial.l1_checks}["video_probe"]
    assert vp_part.evidence["pyav_files"] == 2
    assert vp_part.evidence["ffprobe_fallback_files"] == 1

    # 5. 损坏 MP4 字节（走真实 ffprobe）-> 绝不静默 pass，明确报 fail。
    ds_corrupt = build_real_v3_dataset(
        tmp_path / "pyav_corrupt",
        RealV3Options(num_episodes=1, frames_per_ep=30, fps=Fraction(30, 1), num_cameras=1),
    )
    (ds_corrupt / "videos/observation.images.cam_0/chunk-000/file-000.mp4").write_bytes(
        b"corrupted-not-a-valid-mp4-container"
    )
    res_corrupt = inspect_lerobot_subset(ds_corrupt, spec, deep=True, ffprobe_bin=ffprobe_real)
    assert res_corrupt.verdict == "fail"
    vp_corrupt = {c.code: c for c in res_corrupt.l1_checks}["video_probe"]
    assert vp_corrupt.status == "fail"
    assert "探测失败" in vp_corrupt.detail

    # 6. 探头返回缺 has_b_frames 与 duration 证据 -> 标 incomplete 并阻断放行。
    incomplete_ffprobe = tmp_path / "ffprobe_missing_evidence.py"
    incomplete_ffprobe.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        "print(json.dumps({'streams': [{'codec_name': 'h264', 'width': 64, 'height': 48}]}))\n",
        encoding="utf-8",
    )
    incomplete_ffprobe.chmod(0o755)
    # 屏蔽 av.open 对损坏文件的解析无影响；直接用损坏文件触发回退到缺证据的 ffprobe。
    _ = av_mod
    res_missing_ev = inspect_lerobot_subset(
        ds_corrupt, spec, deep=True, ffprobe_bin=str(incomplete_ffprobe)
    )
    assert res_missing_ev.verdict == "incomplete"
    assert res_missing_ev.coverage == "incomplete"
    assert {c.code: c for c in res_missing_ev.l1_checks}["video_probe"].status == "incomplete"


def test_stats_math_inconsistency_zscore_drop_to_zero_and_split_key_copy(tmp_path: Path) -> None:
    """契约（C5 回归 3）：stats_validity 抓 std>(max-min)/2 与常数维非零方差；流式抓 <1 单帧掉零 z-score 精确坐标；same_frame_copy 抓拆分键复制。"""
    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0, duration_s=2.0)

    # 1. stats_validity 数学自洽：std > (max-min)/2 与常数维 min==max 但 std!=0。
    ds_stats = _build_v21_dataset(
        tmp_path / "bad_stats_math",
        _V21Options(
            num_episodes=2,
            frames_per_ep=60,
            stats_content=json.dumps(
                {
                    "observation.state": {
                        "min": [0.0, 0.33, 0.0, 0.0],
                        "max": [1.0, 0.33, 1.0, 0.33],
                        "mean": [0.5, 0.33, 1.5, 0.329999],
                        "std": [0.65, 0.01, 0.1, 0.0005],
                    }
                }
            ),
        ),
    )
    res_stats = inspect_lerobot_subset(
        ds_stats, SubsetInspectSpec(), deep=True, ffprobe_bin=ffprobe
    )
    stats_item = {c.code: c for c in res_stats.l2_checks}["stats_validity"]
    assert stats_item.status == "warn"
    math_issues = cast(list[str], stats_item.evidence["math_issues"])
    assert any("总体上界" in msg for msg in math_issues)
    assert any("常数维" in msg for msg in math_issues)
    assert any("越出" in msg for msg in math_issues)
    stats_z = cast(list[dict[str, Any]], stats_item.evidence["zscore_anomalies"])
    assert any(item["dim"] == 3 and item["zscore"] > 500.0 for item in stats_z)

    # 2. 流式单帧掉零（0.33 -> 0.0，绝对值 < 1 远小于 outlier_abs_warn=1e4，但相对 z-score 爆炸）精确到 episode/frame/dim。
    ds_spike = tmp_path / "zscore_drop_zero"
    (ds_spike / "meta").mkdir(parents=True)
    num_eps = 10
    frames_ep = 26_000  # 共 260,000 帧：单帧 0.33 -> 0.0 理论 z ≈ sqrt(259999) ≈ 509.9 > 500
    fps = 30.0
    info_spike = {
        "codebase_version": "v3.0",
        "robot_type": "agibot_alpha",
        "fps": fps,
        "total_episodes": num_eps,
        "total_frames": num_eps * frames_ep,
        "total_tasks": 1,
        "chunks_size": 1000,
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "features": {
            "observation.state": {"dtype": "float32", "shape": [2], "names": ["j0", "gripper"]},
            "action": {"dtype": "float32", "shape": [2], "names": ["aj0", "agripper"]},
        },
    }
    (ds_spike / "meta/info.json").write_text(json.dumps(info_spike), encoding="utf-8")
    (ds_spike / "meta/stats.json").write_text(
        json.dumps({"observation.state": {"mean": [0.0, 0.33]}}), encoding="utf-8"
    )
    _write_parquet(
        ds_spike / "meta/tasks.parquet",
        {"__index_level_0__": ["grasp bottle"], "task_index": [0]},
    )
    _write_parquet(
        ds_spike / "meta/episodes/chunk-000/file-000.parquet",
        {
            "episode_index": list(range(num_eps)),
            "length": [frames_ep] * num_eps,
            "data/chunk_index": [0] * num_eps,
            "data/file_index": [0] * num_eps,
            "dataset_from_index": [ep * frames_ep for ep in range(num_eps)],
            "dataset_to_index": [(ep + 1) * frames_ep for ep in range(num_eps)],
        },
    )
    pa = import_module("pyarrow")
    pq = import_module("pyarrow.parquet")
    ep_col: list[int] = []
    frame_col: list[int] = []
    ts_col: list[float] = []
    task_col: list[int] = []
    states_col: list[list[float]] = []
    actions_col: list[list[float]] = []
    for ep in range(num_eps):
        ep_col.extend([ep] * frames_ep)
        frame_col.extend(range(frames_ep))
        ts_col.extend(f / fps for f in range(frames_ep))
        task_col.extend([0] * frames_ep)
        for f in range(frames_ep):
            s0 = 0.5 if (f % 2 == 0) else -0.5
            s1 = 0.0 if (ep == 4 and f == 1234) else 0.33
            states_col.append([s0, s1])
            actions_col.append([s0 + 0.25, 0.6 if (f % 2 == 0) else 0.1])
    pq_path = ds_spike / "data/chunk-000/file-000.parquet"
    pq_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(
        pa.table(
            {
                "episode_index": pa.array(ep_col, type=pa.int64()),
                "frame_index": pa.array(frame_col, type=pa.int64()),
                "timestamp": pa.array(ts_col, type=pa.float64()),
                "task_index": pa.array(task_col, type=pa.int64()),
                "observation.state": states_col,
                "action": actions_col,
            }
        ),
        pq_path,
    )
    res_spike = inspect_lerobot_subset(ds_spike, SubsetInspectSpec(min_cameras_warn=0), deep=True)
    assert res_spike.l1_fail_count == 0
    out_item = {c.code: c for c in res_spike.l2_checks}["extreme_outliers"]
    assert out_item.status == "warn"
    assert cast(float, out_item.evidence["max_abs"]) < 2.0
    z_hits = cast(list[dict[str, Any]], out_item.evidence["zscore_outliers"])
    assert len(z_hits) == 1
    hit = z_hits[0]
    assert hit["feature"] == "observation.state"
    assert hit["dim"] == 1
    assert hit["dim_name"] == "gripper"
    assert hit["episode_index"] == 4
    assert hit["frame_index"] == 1234
    assert hit["value"] == 0.0
    assert hit["zscore"] > 500.0

    # 3. 拆分键同名子组同帧复制：主 state!=action，但 observation.state.base ≈ action.base 被检出。
    ds_split = _build_v21_dataset(
        tmp_path / "split_key_copy",
        _V21Options(
            num_episodes=2,
            frames_per_ep=60,
            extra_features={
                "observation.state.base": {"dtype": "float32", "shape": [2]},
                "action.base": {"dtype": "float32", "shape": [2]},
                "observation.state.arm": {"dtype": "float32", "shape": [2]},
                "action.arm": {"dtype": "float32", "shape": [2]},
            },
        ),
    )
    for ep in range(2):
        states = [[math.sin((ep * 60 + f) * 0.15) + 0.1 * d for d in range(4)] for f in range(60)]
        actions = [
            [math.sin((ep * 60 + f) * 0.15) + 0.4 + 0.1 * d for d in range(4)] for f in range(60)
        ]
        base_vals = [[math.sin(f * 0.1), math.cos(f * 0.1)] for f in range(60)]
        arm_s = [[0.1 * f, -0.1 * f] for f in range(60)]
        arm_a = [[0.1 * f + 0.5, -0.1 * f - 0.5] for f in range(60)]
        _write_parquet(
            ds_split / f"data/chunk-000/episode_{ep:06d}.parquet",
            {
                "episode_index": [ep] * 60,
                "frame_index": list(range(60)),
                "timestamp": [f / 30.0 for f in range(60)],
                "task_index": [ep % 2] * 60,
                "observation.state": states,
                "action": actions,
                "observation.state.base": base_vals,
                "action.base": base_vals,
                "observation.state.arm": arm_s,
                "action.arm": arm_a,
            },
        )
    res_split = inspect_lerobot_subset(
        ds_split, SubsetInspectSpec(), deep=True, ffprobe_bin=ffprobe
    )
    copy_item = {c.code: c for c in res_split.l2_checks}["same_frame_copy"]
    assert copy_item.status == "warn"
    copied_subs = cast(list[dict[str, Any]], copy_item.evidence["copied_subgroups"])
    assert [sub["subgroup"] for sub in copied_subs] == ["base"]
    assert copied_subs[0]["state_key"] == "observation.state.base"
    assert copied_subs[0]["action_key"] == "action.base"
    assert "arm" in cast(list[str], copy_item.evidence["checked_subgroups"])


def test_truncation_eacces_incomplete_blocks_pass_and_residual_whitelist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约（C5 回归 4）：扫描截断或 EACCES 返回 incomplete 阻断放行；.swp/.rsync-partial//.file-*.* 被抓，合法隐藏元数据白名单放行。"""
    import rdp.jobs._lerobot_inspect as mod

    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0, duration_s=2.0)

    # 1. 白名单合法隐藏文件放行，不误报为残留。
    ds_clean = _build_v21_dataset(tmp_path / "whitelist_ok", _V21Options(num_episodes=2))
    (ds_clean / ".dataset_seal.json").write_text('{"schema_version": 1}', encoding="utf-8")
    (ds_clean / ".lingbot_adapted.json").write_text('{"version": 1}', encoding="utf-8")
    (ds_clean / ".download_receipt.json").write_text('{"schema_version": 1}', encoding="utf-8")
    (ds_clean / ".download_receipt_part1.json").write_text('{"part": 1}', encoding="utf-8")
    (ds_clean / ".download_files_part1.jsonl").write_text('{"file": "a"}\n', encoding="utf-8")
    res_ok = inspect_lerobot_subset(ds_clean, SubsetInspectSpec(), deep=True, ffprobe_bin=ffprobe)
    assert res_ok.verdict == "pass"
    assert res_ok.coverage == "full"
    assert {c.code: c for c in res_ok.l2_checks}["incomplete_artifacts"].status == "pass"

    # 2. 扩充残留后缀/目录：.swp、.rsync-partial/、.file-001.mp4.abc123 全部被检出。
    (ds_clean / "meta/.info.json.swp").write_bytes(b"swap")
    (ds_clean / ".rsync-partial").mkdir()
    (ds_clean / ".rsync-partial/tmp.bin").write_bytes(b"partial")
    (ds_clean / "videos/chunk-000/observation.images.cam_0/.file-001.mp4.abc123").write_bytes(
        b"rsync-tmp"
    )
    res_res = inspect_lerobot_subset(ds_clean, SubsetInspectSpec(), deep=True, ffprobe_bin=ffprobe)
    res_art = {c.code: c for c in res_res.l2_checks}["incomplete_artifacts"]
    assert res_art.status == "warn"
    assert res_art.evidence["count"] == 3
    samples = cast(list[str], res_art.evidence["samples"])
    assert any(item.endswith(".swp") for item in samples)
    assert ".rsync-partial/" in samples
    assert any(".file-001.mp4.abc123" in item for item in samples)
    assert not any(
        name in item
        for item in samples
        for name in (".dataset_seal.json", ".lingbot_adapted.json", ".download_receipt.json")
    )

    # 3. 扫描触及 _MAX_SCAN_ENTRIES 上限 -> incomplete 阻断通过（绝不返回 pass）。
    ds_trunc = _build_v21_dataset(tmp_path / "trunc_block", _V21Options(num_episodes=5))
    monkeypatch.setattr(mod, "_MAX_SCAN_ENTRIES", 3)
    res_trunc = inspect_lerobot_subset(
        ds_trunc, SubsetInspectSpec(), deep=True, ffprobe_bin=ffprobe
    )
    assert res_trunc.verdict == "incomplete"
    assert res_trunc.coverage == "incomplete"
    assert res_trunc.incomplete_count >= 1
    assert {c.code: c for c in res_trunc.l2_checks}["incomplete_artifacts"].status == "incomplete"
    assert {c.code: c for c in res_trunc.l1_checks}["counts_consistency"].status == "incomplete"
    monkeypatch.undo()

    # 4. 目录 EACCES 不可读 -> incomplete 阻断通过（绝不返回 pass）。
    ds_eacces = _build_v21_dataset(tmp_path / "eacces_block", _V21Options(num_episodes=2))
    locked_dir = ds_eacces / "extra_locked"
    locked_dir.mkdir()
    locked_dir.chmod(0o000)
    try:
        if os.geteuid() == 0:
            orig_scan = mod.scan_directory

            def deny_locked(path: Path, **kwargs: Any) -> Any:
                if path == locked_dir:
                    raise PermissionError("simulated EACCES")
                return orig_scan(path, **kwargs)

            monkeypatch.setattr(mod, "scan_directory", deny_locked)
        res_eacces = inspect_lerobot_subset(
            ds_eacces, SubsetInspectSpec(), deep=True, ffprobe_bin=ffprobe
        )
        assert res_eacces.verdict == "incomplete"
        assert res_eacces.coverage == "incomplete"
        assert {c.code: c for c in res_eacces.l2_checks}[
            "incomplete_artifacts"
        ].status == "incomplete"
    finally:
        locked_dir.chmod(0o755)


def test_stationary_gripper_not_flagged_as_same_frame_copy_and_v3_last_frame_ts_accepted(
    tmp_path: Path,
) -> None:
    """回归：静止/零方差夹爪或底盘维不误触发 same_frame_copy；v3 视频段长兼容 (N-1)/fps 末帧时刻口径。"""
    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0, duration_s=2.0)
    ds_static = _build_v21_dataset(
        tmp_path / "static_gripper_ok",
        _V21Options(num_episodes=2, frames_per_ep=60, state_dim=8, action_dim=8),
    )
    for ep in range(2):
        states: list[list[float]] = []
        actions: list[list[float]] = []
        for f in range(60):
            base = math.sin((ep * 60 + f) * 0.15)
            s_vec = [base + 0.1 * d for d in range(6)] + [0.0, 0.04]
            a_vec = [base + 0.35 + 0.1 * d for d in range(6)] + [0.0, 0.04]
            states.append(s_vec)
            actions.append(a_vec)
        _write_parquet(
            ds_static / f"data/chunk-000/episode_{ep:06d}.parquet",
            {
                "episode_index": [ep] * 60,
                "frame_index": list(range(60)),
                "timestamp": [f / 30.0 for f in range(60)],
                "task_index": [ep % 2] * 60,
                "observation.state": states,
                "action": actions,
            },
        )
    res_static = inspect_lerobot_subset(
        ds_static, SubsetInspectSpec(), deep=True, ffprobe_bin=ffprobe
    )
    assert {c.code: c for c in res_static.l2_checks}["same_frame_copy"].status == "pass"

    # v3 (N-1)/fps 段长（如 31 帧 @ 15.5fps -> N/f=2.0s, (N-1)/f=30/15.5≈1.9355s）应通过 L1 episode_timeline。
    nm1_dur = 30.0 / 15.5
    ds_v3_nm1 = build_real_v3_dataset(
        tmp_path / "v3_nm1_segment",
        RealV3Options(
            num_episodes=2,
            frames_per_ep=31,
            fps=Fraction(31, 2),
            ep_override_segments={0: (0.0, nm1_dur), 1: (nm1_dur, nm1_dur * 2)},
            num_cameras=1,
        ),
    )
    res_nm1 = inspect_lerobot_subset(
        ds_v3_nm1, SubsetInspectSpec(min_cameras_warn=0, min_episode_frames_warn=1), deep=True
    )
    assert {c.code: c for c in res_nm1.l1_checks}["episode_timeline"].status == "pass"
    assert res_nm1.verdict == "pass"
