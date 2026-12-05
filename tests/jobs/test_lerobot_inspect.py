"""分支中性多版本 LeRobot 只读检查内核（rdp.jobs._lerobot_inspect）契约测试。

覆盖 v2.1 JSONL、v3.0 Parquet、0.6.x language/tools 特征、缺文件/权限错误、
NaN/Inf 拦截、同帧拷贝探测、量程跳变、死维/离群/短集/拓扑/残留/stats 告警以及
模拟 ffprobe 的分辨率与零 B 帧校验；并验证模块不导入 conversion/pillow/mcap。
"""

import ast
import json
import math
import stat
import sys
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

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
) -> str:
    """生成可执行的模拟 ffprobe 脚本，返回固定视频流 JSON，不依赖系统 ffmpeg。"""
    script = tmp_path / f"fake_ffprobe_{width}x{height}_b{has_b_frames}_rc{exit_code}.py"
    payload = {
        "streams": [
            {
                "codec_name": codec,
                "width": width,
                "height": height,
                "has_b_frames": has_b_frames,
                "duration": "2.0",
            }
        ],
        "format": {"duration": "2.0"},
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

    _write_parquet(
        root / "meta/episodes/chunk-000/file-000.parquet",
        {
            "episode_index": list(range(num_episodes)),
            "length": [frames_per_ep] * num_episodes,
            "data/chunk_index": [0] * num_episodes,
            "data/file_index": [0] * num_episodes,
            "videos/observation.images.cam_0/chunk_index": [0] * num_episodes,
            "videos/observation.images.cam_0/file_index": [0] * num_episodes,
            "videos/observation.images.cam_1/chunk_index": [0] * num_episodes,
            "videos/observation.images.cam_1/file_index": [0] * num_episodes,
            "videos/observation.images.cam_2/chunk_index": [0] * num_episodes,
            "videos/observation.images.cam_2/file_index": [0] * num_episodes,
        },
    )

    ep_col: list[int] = []
    task_col: list[int] = []
    states: list[list[float]] = []
    actions: list[list[float]] = []
    for ep in range(num_episodes):
        for frame in range(frames_per_ep):
            val = math.sin((ep * frames_per_ep + frame) * 0.2)
            ep_col.append(ep)
            task_col.append(ep % 2)
            states.append([val, val + 0.1])
            actions.append([val + 0.4, val + 0.5])
    _write_parquet(
        root / "data/chunk-000/file-000.parquet",
        {
            "episode_index": ep_col,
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
    """契约：_lerobot_inspect.py 严禁导入 rdp.jobs.conversion、pillow/PIL、mcap，保证跨分支零冲突。"""
    source = (REPO_ROOT / "src/rdp/jobs/_lerobot_inspect.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    for forbidden in ("rdp.jobs.conversion", "PIL", "pillow", "mcap"):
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
    ffprobe = _make_fake_ffprobe(tmp_path, width=640, height=480, has_b_frames=0)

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
        "print(json.dumps({'streams': [{'codec_name': 'h264', 'width': w, 'height': 480, 'has_b_frames': 0}]}))\n",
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
