"""关键行为测试。带 sample 的用例需要 AGIBOT_SAMPLE_DATASET 指向一个用本工具转出来的样本数据集，没有就跳过。"""

from __future__ import annotations

import io
import json
import os
import shutil
import tarfile
from pathlib import Path

import pytest

from agibot2lerobot import extract, publish
from agibot2lerobot.convert import group_by_size
from agibot2lerobot.layout import Layout, dataset_name
from agibot2lerobot.report import Reporter, ToolError

MB = 1024**2


# ---- 分片编号：LeRobot v0.4.3 官方转换脚本的错位 bug 就出在这里 ----

def test_every_item_lands_in_the_group_that_names_it():
    # 每集都比上限大（AgiBot 带深度图时每集约 300 MB，上限 100 MB）
    groups = group_by_size([300 * MB, 260 * MB, 310 * MB], 100 * MB, chunks_size=1000)
    assert groups == [(0, 0, [0]), (0, 1, [1]), (0, 2, [2])]


def test_small_items_are_packed_and_indices_are_contiguous():
    groups = group_by_size([40 * MB] * 5, 100 * MB, chunks_size=1000)
    assert [members for _, _, members in groups] == [[0, 1], [2, 3], [4]]
    assert [(c, f) for c, f, _ in groups] == [(0, 0), (0, 1), (0, 2)]


def test_chunk_rolls_over_after_chunks_size_files():
    groups = group_by_size([10] * 5, 10, chunks_size=2)
    assert [(c, f) for c, f, _ in groups] == [(0, 0), (0, 1), (1, 0), (1, 1), (2, 0)]


# ---- 结构自检必须能抓到错位 ----

@pytest.fixture
def sample_copy(tmp_path):
    source = os.environ.get("AGIBOT_SAMPLE_DATASET")
    if not source or not Path(source, "meta/info.json").is_file():
        pytest.skip("没有设置 AGIBOT_SAMPLE_DATASET")
    target = tmp_path / Path(source).name
    def link_or_copy(src, dst):
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)

    shutil.copytree(source, target, copy_function=link_or_copy)
    return target


def test_structure_check_passes_on_good_output(sample_copy):
    from agibot2lerobot import verify

    assert verify.check_structure(sample_copy) == []


def test_structure_check_catches_wrong_data_file_index(sample_copy):
    import json
    import pyarrow as pa
    import pyarrow.parquet as pq

    from agibot2lerobot import verify

    info = json.loads((sample_copy / "meta/info.json").read_text(encoding="utf-8"))
    if info.get("codebase_version") == "v2.1":
        (sample_copy / "data/chunk-000/episode_000000.parquet").unlink()
        problems = verify.check_structure(sample_copy)
        assert any("不存在" in p for p in problems)
        return
    path = sample_copy / "meta/episodes/chunk-000/file-000.parquet"
    rows = pq.read_table(path).to_pylist()
    for row in rows:  # 复现 v0.4.3 的错误：每集指向下一个文件
        row["data/file_index"] += 1
    path.unlink()
    pq.write_table(pa.Table.from_pylist(rows), path)
    problems = verify.check_structure(sample_copy)
    assert any("不存在" in p for p in problems)


# ---- 解压 ----

def _make_raw(tmp_path: Path, members: dict[str, bytes]) -> Layout:
    root = tmp_path / "raw"
    (root / "task_info").mkdir(parents=True)
    (root / "task_info/task_1.json").write_text('[{"episode_id": 10, "task_name": "t"}]')
    (root / "observations/1").mkdir(parents=True)
    (root / "proprio_stats").mkdir()
    with tarfile.open(root / "observations/1/10-10.tar", "w") as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return Layout.create(root, tmp_path / "out")


def test_extract_rejects_path_traversal(tmp_path):
    layout = _make_raw(tmp_path, {"10/videos/a.mp4": b"x", "../../evil": b"y"})
    with pytest.raises(ToolError, match="不安全"):
        extract.run(layout, ["1"], ["observations"], Reporter())
    assert not (tmp_path / "evil").exists()


def test_extract_is_resumable_and_records_what_it_wrote(tmp_path):
    layout = _make_raw(tmp_path, {"10/videos/a.mp4": b"abc", "10/depth/head_depth_000000.png": b"d"})
    first = extract.run(layout, ["1"], ["observations"], Reporter())
    assert first["files_written"] == 2
    assert (layout.extracted_root / "observations/1/10/videos/a.mp4").read_bytes() == b"abc"
    # 归档已记为完成，再跑不会重复
    assert extract.run(layout, ["1"], ["observations"], Reporter())["archives"] == 0
    assert extract.load_manifest(layout, "1")["episodes"] == ["10"]
    assert extract.cleanup(layout, "1", Reporter()) == 1
    assert not (layout.extracted_root / "observations/1/10").exists()


# ---- 发布 ----

def _fake_dataset(tmp_path: Path) -> Path:
    dataset = tmp_path / "local/ds__task_1"
    (dataset / "meta").mkdir(parents=True)
    (dataset / "meta/info.json").write_text("{}")
    (dataset / "data.bin").write_bytes(os.urandom(1000))
    return dataset


def test_publish_copies_with_manifest_and_refuses_to_overwrite(tmp_path):
    dataset = _fake_dataset(tmp_path)
    nas = tmp_path / "nas"
    nas.mkdir()
    publish.publish(dataset, nas, Reporter())
    assert (nas / "ds__task_1/data.bin").read_bytes() == (dataset / "data.bin").read_bytes()
    assert "data.bin" in (nas / "ds__task_1" / publish.MANIFEST).read_text()
    with pytest.raises(ToolError, match="拒绝覆盖"):
        publish.publish(dataset, nas, Reporter())


def test_publish_failure_leaves_nothing_that_looks_complete(tmp_path, monkeypatch):
    dataset = _fake_dataset(tmp_path)
    nas = tmp_path / "nas"
    nas.mkdir()
    monkeypatch.setattr(publish, "_hash", lambda path: "0" * 64)  # 让读回校验失败
    with pytest.raises(ToolError, match="校验不一致"):
        publish.publish(dataset, nas, Reporter())
    assert list(nas.iterdir()) == []


def test_dataset_name_is_stable():
    assert dataset_name("Pickup items in the supermarket", "327") == "pickup_items_in_the_supermarket__task_327"


# --------------------------------------------------------------------------- 清洗预览的数值检查


def _robot(fps: int = 10):
    from dataclasses import replace

    from agibot2lerobot import robot

    return replace(robot.load(), fps=fps)


def _rules(**overrides):
    from agibot2lerobot.checks import parse_rules

    data = {"schema_version": 1, "static": {"feature": "observation.state", "long_static_s": 1.0},
            "jump": {"feature": "action"},
            "source": [{"field": "state/joint/position", "static_threshold": 0.001},
                       {"field": "action/joint/position", "jump_threshold": 0.5}]}
    data.update(overrides)
    return parse_rules(data, _robot())


def _arrays(frames: int):
    import numpy as np

    # state：joint 14 + effector 2 + head 2 + waist 2；action：joint 14 + effector 2 + head 2 + waist 2 + base 2
    state = np.cumsum(np.full((frames, 20), 0.01), axis=0)
    action = np.zeros((frames, 22))
    return state, action, None


def _check(state, action, widths, rules):
    from agibot2lerobot.checks import check_episode

    return {i["check"]: i for i in check_episode({"observation.state": state, "action": action}, rules, _robot())}


def test_checks_report_nan_jump_and_static_runs_with_m45_semantics():
    import numpy as np

    state, action, widths = _arrays(60)
    state[30:45, :14] = state[30, :14]          # 15 帧完全不动 → 1.4 秒 ≥ 1 秒
    state[50, 3] = np.nan
    action[20, 0] = 0.6                         # 0→0.6→0 两次相邻变化都 > 0.5
    action[5, 16] = 9.0                         # head 不在跳变来源里，不算
    found = _check(state, action, widths, _rules())
    assert found["non_finite"]["count"] == 1 and found["non_finite"]["first_time_s"] == 5.0
    assert found["action_jump"]["count"] == 2 and found["action_jump"]["first_time_s"] == 2.0
    assert found["long_static"]["count"] == 1 and found["long_static"]["ranges"] == [[3.0, 4.4]]
    assert "entire_static" not in found


def test_entire_static_needs_finite_values_and_tiny_range():
    state, action, widths = _arrays(20)
    state[:, :14] = 1.0
    assert "entire_static" in _check(state, action, widths, _rules())
    state[3, 0] = float("nan")
    assert "entire_static" not in _check(state, action, widths, _rules())


def test_rules_reject_unknown_fields():
    with pytest.raises(ToolError):
        _rules(source=[{"field": "state/joint/position", "static_threshold": 0.001, "typo": 1}])
    with pytest.raises(ToolError):
        _rules(source=[{"field": "state/joint/nonexistent"}])


# --------------------------------------------------------------------------- 本体感知直接读共用归档


def test_proprio_is_read_from_shared_archive_without_extracting(tmp_path):
    payload = b"h5-bytes-for-episode-2"
    layout = _make_raw(tmp_path, {"9/1/proprio_stats.h5": b"x" * 700, "9/2/proprio_stats.h5": payload})
    tar_dir = layout.raw_root / "proprio_stats"
    shutil.move(str(layout.raw_root / "observations" / "1" / "10-10.tar"), str(tar_dir / "shared.tar"))
    layout = Layout.create(layout.raw_root, index_cache=tmp_path / "cache")
    assert layout.proprio_episode_ids("9") == {"1", "2"}
    ref = layout.proprio_ref("9", "2")
    assert ref is not None and ref.offset is not None and ref.read() == payload
    assert not (layout.raw_root / "proprio_stats" / "9").exists()   # 没有解压
    assert list((tmp_path / "cache").iterdir())                      # 索引写在指定的缓存目录


def test_platform_inputs_must_be_episode_dirs_of_one_task():
    from agibot2lerobot.cli import _episodes_from_dirs

    assert _episodes_from_dirs(["/r/observations/327/2", "/r/observations/327/1"]) == (Path("/r"), "327", ("2", "1"))
    for bad in (["/r/observations/327/1", "/r/observations/352/2"], ["/r/obs/327/1"], ["/r/observations/327/1"] * 2):
        with pytest.raises(ToolError):
            _episodes_from_dirs(bad)


# --------------------------------------------------------------------------- 机器人映射配置


def test_default_config_maps_g1_joints_in_order():
    from agibot2lerobot import robot

    config = robot.load()
    state, action = config.vector("observation.state"), config.vector("action")
    assert [s.dataset for s in state.sources] == ["state/joint/position", "state/effector/position",
                                                    "state/head/position", "state/waist/position"]
    assert len(state.names) == 20 and len(action.names) == 22
    assert state.names[0] == "left_arm_joint_1" and state.names[14] == "left_gripper"
    assert action.names[-2:] == ["base_velocity_x", "base_velocity_yaw"]
    assert len(config.videos) == 8 and config.depth.filename(7) == "head_depth_000007.png"


def test_config_rejects_typos_and_bad_paths():
    from agibot2lerobot import robot

    text = robot.DEFAULT_CONFIG.read_text(encoding="utf-8")
    for bad in (text.replace('file = "videos/head_color.mp4"', 'file = "../x.mp4"'),
                text.replace("robot_type =", "robot_typo ="),
                text.replace('pattern = "head_depth_{frame:06d}.png"', 'pattern = "head_depth.png"'),
                text.replace('"left_gripper", "right_gripper"] },\n    { dataset = "state/head',
                             '"left_gripper", "left_gripper"] },\n    { dataset = "state/head')):
        assert bad != text
        with pytest.raises(ToolError):
            robot.parse(bad)


def test_width_mismatch_with_config_names_is_reported(tmp_path):
    import h5py
    import numpy as np

    from agibot2lerobot import raw, robot

    path = tmp_path / "p.h5"
    with h5py.File(path, "w") as file:
        for vector in robot.load().vectors:
            for source in vector.sources:
                width = 12 if source.dataset.endswith("effector/position") else len(source.names)  # 灵巧手
                file[source.dataset] = np.zeros((5, width))
    with pytest.raises(ValueError, match="12 维"):
        raw.load_vectors(path, robot.load())


def test_extract_skip_depth_ignores_depth_pngs(tmp_path):
    """验证 skip_depth=True 时只从观测归档提取 RGB 视频，跳过 depth/ 下的 PNG。"""
    layout = _make_raw(tmp_path, {"10/videos/a.mp4": b"abc", "10/depth/head_depth_000000.png": b"d"})
    res = extract.run(layout, ["1"], ["observations"], Reporter(), skip_depth=True)
    assert res["files_written"] == 1
    assert res["files_skipped_depth"] == 1
    assert (layout.extracted_root / "observations/1/10/videos/a.mp4").read_bytes() == b"abc"
    assert not (layout.extracted_root / "observations/1/10/depth").exists()


def test_layout_falls_back_to_raw_root_when_extracted_root_is_separate(tmp_path):
    """验证 extracted_root 独立时，raw_root 中已展开的 episode 可直接被发现和复用。"""
    raw_root = tmp_path / "raw"
    (raw_root / "task_info").mkdir(parents=True)
    (raw_root / "task_info/task_327.json").write_text('[{"episode_id": 648642, "task_name": "t"}]')
    (raw_root / "observations/327/648642/videos").mkdir(parents=True)
    (raw_root / "proprio_stats/327/648642").mkdir(parents=True)
    (raw_root / "proprio_stats/327/648642/proprio_stats.h5").write_bytes(b"h5")
    layout = Layout.create(raw_root, tmp_path / "ext", read_archives=False)
    assert layout.observation_episode_ids("327") == {"648642"}
    assert layout.observation_dir("327", "648642") == raw_root / "observations/327/648642"
    assert layout.proprio_extracted_ids("327") == {"648642"}
    ref = layout.proprio_ref("327", "648642")
    assert ref is not None and ref.read() == b"h5"


def test_options_default_to_v21_and_skip_depth_and_task_475_uses_dexhand():
    """验证默认输出格式为 v2.1、默认跳过深度图，且任务 475 自动选用灵巧手 30/32 维配置。"""
    from agibot2lerobot import convert, robot

    g1 = robot.load(task_id="327")
    opts_g1 = convert.options_from_config(g1)
    assert opts_g1.output_format == "v2.1"
    assert opts_g1.skip_depth is True
    assert len(g1.vector("observation.state").names) == 20
    assert len(g1.vector("action").names) == 22

    dex = robot.load(task_id="475")
    opts_dex = convert.options_from_config(dex)
    assert opts_dex.output_format == "v2.1"
    assert opts_dex.skip_depth is True
    assert opts_dex.naming_mode == "conflict-id"
    assert opts_dex.with_subtask_index is True
    assert opts_dex.trim.trim_scope == "head-tail"
    assert len(dex.vector("observation.state").names) == 30
    assert len(dex.vector("action").names) == 32


# --------------------------------------------------------------------------- 任务目录命名策略


def test_layout_dataset_name_modes_handle_unique_and_duplicate_task_names(tmp_path):
    """验证 conflict-id / always-id / plain 三种命名策略及批量撞名拦截。"""
    from agibot2lerobot.cli import _check_batch_naming_collisions

    raw_root = tmp_path / "raw"
    (raw_root / "task_info").mkdir(parents=True)
    (raw_root / "task_info/task_327.json").write_text(
        '[{"episode_id": 1, "task_name": "Pickup items in the supermarket"}]'
    )
    (raw_root / "task_info/task_354.json").write_text(
        '[{"episode_id": 2, "task_name": "Pickup items in the supermarket"}]'
    )
    (raw_root / "task_info/task_352.json").write_text(
        '[{"episode_id": 3, "task_name": "Take out a USB drive"}]'
    )
    layout = Layout.create(raw_root, read_archives=False)

    assert layout.dataset_name("352", "conflict-id") == "take_out_a_usb_drive"
    assert layout.dataset_name("327", "conflict-id") == "pickup_items_in_the_supermarket__task_327"
    assert layout.dataset_name("354", "conflict-id") == "pickup_items_in_the_supermarket__task_354"
    assert layout.dataset_name("352", "always-id") == "take_out_a_usb_drive__task_352"
    assert layout.dataset_name("327", "plain") == "pickup_items_in_the_supermarket"

    _check_batch_naming_collisions(layout, ["327", "354", "352"], "conflict-id")
    with pytest.raises(ToolError, match="同名"):
        _check_batch_naming_collisions(layout, ["327", "354"], "plain")


# --------------------------------------------------------------------------- subtask_index 与 action_config 重映射


def test_remap_action_config_builds_subtask_index_and_remaps_after_trim():
    """验证 subtask_index 列映射（含未覆盖帧 -1、末帧闭区间）以及裁剪后 start/end_frame 重映射。"""
    from agibot2lerobot.trim import remap_action_config

    action_config = [
        {"start_frame": 10, "end_frame": 25, "action_text": "Pick apple", "skill": "Pick"},
        {"start_frame": 25, "end_frame": 39, "action_text": "Place apple", "skill": "Place"},
    ]
    subtask_map = {"Pick apple": 0, "Place apple": 1}

    # 未裁剪：0..9 为 -1，10..24 为 0，25..39（含末帧 39）为 1
    col, remapped = remap_action_config(action_config, raw_length=40, kept_indices=None, subtask_map=subtask_map)
    assert col.shape == (40,)
    assert (col[:10] == -1).all()
    assert (col[10:25] == 0).all()
    assert (col[25:40] == 1).all()
    assert remapped[0]["start_frame"] == 10 and remapped[0]["end_frame"] == 25
    assert remapped[1]["start_frame"] == 25 and remapped[1]["end_frame"] == 39

    # 裁掉前 8 帧（保留 8..39，共 32 帧）：新下标 0..1 为 -1，2..16 为 0，17..31 为 1
    kept = list(range(8, 40))
    col_t, remapped_t = remap_action_config(action_config, raw_length=40, kept_indices=kept, subtask_map=subtask_map)
    assert col_t.shape == (32,)
    assert (col_t[:2] == -1).all()
    assert (col_t[2:17] == 0).all()
    assert (col_t[17:] == 1).all()
    assert remapped_t[0]["start_frame"] == 2 and remapped_t[0]["end_frame"] == 17
    assert remapped_t[0]["source_start_frame"] == 10 and remapped_t[0]["source_end_frame"] == 25
    assert remapped_t[1]["start_frame"] == 17 and remapped_t[1]["end_frame"] == 31


# --------------------------------------------------------------------------- 三层漏斗静止帧裁剪


def _write_synthetic_video(path: Path, frames_rgb, fps: int = 30) -> Path:
    import av
    from fractions import Fraction

    av.logging.set_level(av.logging.ERROR)
    path.parent.mkdir(parents=True, exist_ok=True)
    h, w = frames_rgb[0].shape[:2]
    with av.open(str(path), mode="w") as container:
        stream = container.add_stream("libx264", rate=fps, options={"crf": "18", "preset": "ultrafast"})
        stream.width, stream.height, stream.pix_fmt = w, h, "yuv420p"
        stream.time_base = Fraction(1, fps)
        for i, arr in enumerate(frames_rgb):
            frame = av.VideoFrame.from_ndarray(arr, format="rgb24").reformat(format="yuv420p")
            frame.pts = i
            frame.time_base = Fraction(1, fps)
            for pkt in stream.encode(frame):
                container.mux(pkt)
        for pkt in stream.encode():
            container.mux(pkt)
    return path


def test_trim_three_layer_head_trim_drift_rejection_and_visual_roi_gate(tmp_path):
    """验证三层漏斗：首段静止+15帧缓冲裁剪、慢速蠕动拦截、局部 8×8 ROI 视觉运动拦截、视频重编码对齐。"""
    import numpy as np

    from agibot2lerobot import raw, robot, trim

    cfg_robot = robot.load(task_id="327")  # 30fps, state=20, action=22
    trim_cfg = trim.TrimConfig(trim_scope="head-tail")

    # 1. 构造 240 帧：前 121 帧（0..120，120步=4.0s）完全静止，121..239 持续运动
    n = 240
    state = np.zeros((n, 20), dtype=np.float32)
    action = np.zeros((n, 22), dtype=np.float32)
    state[:, 14:16] = 35.0  # 夹爪 35 mm 静止
    t = np.arange(n - 121, dtype=np.float32) * 0.02
    state[121:, 0] = t
    action[121:, 0] = t

    # 三路工作区视频：0..120 画面完全静止，121..239 画面移动
    base_img = np.full((96, 160, 3), 80, dtype=np.uint8)
    frames_still = [base_img.copy() for _ in range(n)]
    for idx in range(121, n):
        frames_still[idx][:, (idx % 100) : (idx % 100) + 20] = 220
    vid_paths = {}
    for cam in trim.DEFAULT_WORKSPACE_CAMERAS:
        vid_paths[cam] = _write_synthetic_video(tmp_path / "still" / f"{cam}.mp4", frames_still)

    plan = trim.plan_episode_trim(None, {"observation.state": state, "action": action}, vid_paths, cfg_robot, trim_cfg)
    assert plan["trimmed"] is True
    # 视觉静默 [0, 120] 留 15 帧缓冲 → 删除 [0, 105]（105步 ≥ 90步，删 106 帧，剩 134 帧）
    assert plan["deleted_ranges"] == [[0, 105]]
    assert plan["length"] == n - 106
    assert plan["kept_indices"][0] == 106 and plan["kept_indices"][-1] == n - 1

    # 验证重编码裁剪后的视频帧数与保留帧一致
    out_mp4 = tmp_path / "trimmed.mp4"
    vinfo = trim.reencode_trimmed_video(vid_paths["observation.images.top_head"], out_mp4, plan["kept_indices"], 30)
    assert vinfo["frames"] == plan["length"]
    assert raw.decode_frames(out_mp4, [0, plan["length"] - 1]).shape == (2, 96, 160, 3)

    # 2. 第二层局部 8×8 ROI 拦截：在 75..120 期间仅左上角一个小块（16×16 像素）变亮（如顾客走近）
    #    视觉静默缩短到 [0, 72]，留 15 帧缓冲后仅剩 57 步 < 90 步 → 整段不删！
    frames_roi = [base_img.copy() for _ in range(n)]
    for idx in range(75, n):
        frames_roi[idx][0:12, 0:20] = 220 if (idx % 6 < 3) else 40
    roi_paths = {}
    for cam in trim.DEFAULT_WORKSPACE_CAMERAS:
        src = frames_roi if cam == "observation.images.top_head" else frames_still
        roi_paths[cam] = _write_synthetic_video(tmp_path / "roi" / f"{cam}.mp4", src)
    plan_roi = trim.plan_episode_trim(None, {"observation.state": state, "action": action}, roi_paths, cfg_robot, trim_cfg)
    assert plan_roi["trimmed"] is False
    assert plan_roi["deleted_ranges"] == []

    # 3. 第一层慢速蠕动拦截：每步仅移动 0.0002（< 0.001），但 30 步滑窗极差 0.006 >= 0.003 → 拒绝裁剪
    state_drift = state.copy()
    state_drift[:121, 0] = np.arange(121, dtype=np.float32) * 0.0002
    action_drift = action.copy()
    action_drift[:121, 0] = state_drift[:121, 0]
    runs_drift, non_finite = trim.numeric_static_runs(
        None, {"observation.state": state_drift, "action": action_drift}, cfg_robot, trim_cfg
    )
    assert non_finite is False and runs_drift == []

    # 4. 底盘速度门：action/robot/velocity 恒定 0.05 m/s（相邻步差 0，但幅值 >= 0.001）→ 不算静止
    action_moving_base = action.copy()
    action_moving_base[:121, -2] = 0.05
    runs_base, _ = trim.numeric_static_runs(
        None, {"observation.state": state, "action": action_moving_base}, cfg_robot, trim_cfg
    )
    assert runs_base == []


# --------------------------------------------------------------------------- NFS 瞬时重试与防静默失败


def test_fsio_open_fd_retries_transient_eacces_and_falls_back_on_eperm(tmp_path, monkeypatch):
    """验证 open_fd 在 EPERM 时退回普通只读，并在 NFS 瞬时 EACCES/ESTALE 时短重试恢复。"""
    import errno
    from agibot2lerobot import fsio

    target = tmp_path / "sample.bin"
    target.write_bytes(b"ok")
    monkeypatch.setattr(fsio, "_RETRY_DELAYS", (0.0, 0.0, 0.0))
    real_open = os.open
    calls: list[int] = []

    def flaky_open(path, flags, *args, **kwargs):
        if Path(path) == target:
            calls.append(flags)
            if len(calls) == 1:
                raise OSError(errno.EPERM, "Operation not permitted")
            if len(calls) == 2:
                raise PermissionError(errno.EACCES, "Permission denied")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", flaky_open)
    assert fsio.read_bytes(target) == b"ok"
    assert len(calls) == 3


def test_probe_and_trim_propagate_infra_io_errors_instead_of_swallowing(tmp_path, monkeypatch):
    """验证存储/NFS 权限异常不会在体检或视觉门中被静默当成坏集或跳过裁剪。"""
    import errno
    from agibot2lerobot import raw, robot, trim

    # 1. probe_episode 遇到 PermissionError 时必须抛出而不是记录成“视频打不开”
    raw_root = tmp_path / "raw"
    (raw_root / "task_info").mkdir(parents=True)
    (raw_root / "task_info/task_1.json").write_text('[{"episode_id": 1, "task_name": "t"}]')
    (raw_root / "observations/1/1/videos").mkdir(parents=True)
    (raw_root / "proprio_stats/1/1").mkdir(parents=True)
    (raw_root / "proprio_stats/1/1/proprio_stats.h5").write_bytes(b"placeholder")
    layout = Layout.create(raw_root, read_archives=False)
    monkeypatch.setattr(raw, "load_vectors", lambda *_a, **_k: {"observation.state": [0] * 10})

    def deny_video(_path):
        raise PermissionError(errno.EACCES, "NFS transient EACCES")

    monkeypatch.setattr(raw, "video_info", deny_video)
    with pytest.raises(PermissionError):
        raw.probe_episode(layout, "1", "1", robot.load(), with_depth=False)

    # 2. visual_still_subruns 遇到 PermissionError 时必须抛出而不是静默返回 []
    def deny_decode(*_a, **_k):
        raise PermissionError(errno.EACCES, "NFS transient EACCES")

    monkeypatch.setattr(raw, "decode_resized_frames", deny_decode)
    vpaths = {cam: tmp_path / f"{cam}.mp4" for cam in trim.DEFAULT_WORKSPACE_CAMERAS}
    with pytest.raises(PermissionError):
        trim.visual_still_subruns(0, 120, vpaths, 30, trim.TrimConfig())


def test_proprio_index_cache_key_reuses_across_different_view_paths(tmp_path):
    """验证 proprio_index 以文件名+大小+mtime 为键，跨作业视图路径可直接复用 45 GB 索引。"""
    from agibot2lerobot import archive

    tar_a = tmp_path / "view1/shared.tar"
    tar_b = tmp_path / "view2/shared.tar"
    tar_a.parent.mkdir()
    tar_b.parent.mkdir()
    with tarfile.open(tar_a, "w") as tf:
        data = b"h5bytes"
        info = tarfile.TarInfo("9/1/proprio_stats.h5")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    os.link(tar_a, tar_b)
    cache = tmp_path / "cache"
    first = archive.proprio_index(tar_a, cache, Reporter())
    files_after_first = list(cache.iterdir())
    assert len(files_after_first) == 1
    second = archive.proprio_index(tar_b, cache, Reporter())
    assert second == first
    assert list(cache.iterdir()) == files_after_first


def test_extract_async_and_stream_write_retry_transient_eacces(tmp_path, monkeypatch):
    """验证 extract 并发异步落盘与大成员流式写盘在偶发 NFS EACCES 时均可短重试恢复。"""
    import errno
    from agibot2lerobot import fsio

    monkeypatch.setattr(fsio, "_RETRY_DELAYS", (0.0, 0.0, 0.0))
    # 调小内联阈值，一次同时覆盖异步小成员与流式大成员两条路径。
    monkeypatch.setattr(extract, "_INLINE_MEMBER_MAX_BYTES", 8)
    layout = _make_raw(tmp_path, {
        "10/videos/small.mp4": b"1234",
        "10/videos/large.mp4": b"0123456789ABCDEF",
    })
    real_replace = Path.replace
    injected: set[str] = set()

    def flaky_replace(self, target):
        name = Path(target).name
        if name in ("small.mp4", "large.mp4") and name not in injected:
            injected.add(name)
            raise PermissionError(errno.EACCES, "simulated NFS transient EACCES on replace")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky_replace)
    res = extract.run(layout, ["1"], ["observations"], Reporter(), skip_depth=True)
    assert res["files_written"] == 2
    assert injected == {"small.mp4", "large.mp4"}
    assert (layout.extracted_root / "observations/1/10/videos/small.mp4").read_bytes() == b"1234"
    assert (layout.extracted_root / "observations/1/10/videos/large.mp4").read_bytes() == b"0123456789ABCDEF"
    assert extract.load_manifest(layout, "1")["observation_tars_done"] == ["10-10.tar"]


def test_convert_place_jsonl_and_publish_retry_transient_eacces(tmp_path, monkeypatch):
    """验证 convert._place、_write_jsonl 与 publish 在 NFS 瞬时 EACCES 时短重试并保持原子性。"""
    import errno
    from agibot2lerobot import convert, fsio, publish

    monkeypatch.setattr(fsio, "_RETRY_DELAYS", (0.0, 0.0, 0.0))
    src = tmp_path / "src.bin"
    src.write_bytes(b"payload")
    dst = tmp_path / "out/dst.bin"
    real_link = os.link
    link_calls = 0

    def flaky_link(a, b):
        nonlocal link_calls
        link_calls += 1
        if link_calls == 1:
            raise PermissionError(errno.EACCES, "simulated NFS EACCES on link")
        return real_link(a, b)

    monkeypatch.setattr(os, "link", flaky_link)
    convert._place(src, dst)
    assert link_calls == 2 and dst.read_bytes() == b"payload" and dst.stat().st_ino == src.stat().st_ino

    jsonl = tmp_path / "meta/rows.jsonl"
    real_replace = Path.replace
    replace_calls = 0

    def flaky_replace(self, target):
        nonlocal replace_calls
        if Path(target) == jsonl and replace_calls == 0:
            replace_calls += 1
            raise PermissionError(errno.EACCES, "simulated NFS EACCES on jsonl replace")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky_replace)
    convert._write_jsonl(jsonl, [{"a": 1}])
    assert replace_calls == 1 and jsonl.read_text(encoding="utf-8") == '{"a": 1}\n'

    ds = tmp_path / "ds_demo"
    (ds / "meta").mkdir(parents=True)
    (ds / "meta/info.json").write_text('{"codebase_version": "v2.1"}\n', encoding="utf-8")
    pub_root = tmp_path / "nas_pub"
    pub_root.mkdir()
    real_rename = Path.rename
    rename_calls = 0

    def flaky_rename(self, target):
        nonlocal rename_calls
        if Path(target) == pub_root / "ds_demo" and rename_calls == 0:
            rename_calls += 1
            raise PermissionError(errno.EACCES, "simulated NFS EACCES on publish rename")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", flaky_rename)
    res = publish.publish(ds, pub_root, Reporter())
    assert rename_calls == 1 and res["hash_verified"] is True
    assert (pub_root / "ds_demo/meta/info.json").is_file()


# --------------------------------------------------------------------------- 逐 episode 流式解压转换上传 NAS


def _write_synthetic_h5(path: Path, n_frames: int, *, static_head: int = 0, value_bias: float = 0.0) -> Path:
    import h5py
    import numpy as np

    path.parent.mkdir(parents=True, exist_ok=True)
    with h5py.File(path, "w") as f:
        ts = (np.arange(n_frames, dtype=np.int64) * 33_333_333) + 1_700_000_000_000_000_000
        f.create_dataset("timestamp", data=ts)
        arm = np.zeros((n_frames, 14), dtype=np.float32) + value_bias
        move_start = static_head
        if move_start < n_frames:
            ramp = np.arange(n_frames - move_start, dtype=np.float32) * 0.02
            arm[move_start:, 0] += ramp
        eff_state = np.full((n_frames, 2), 35.0, dtype=np.float32)
        eff_action = np.full((n_frames, 2), 0.1, dtype=np.float32)
        head = np.zeros((n_frames, 2), dtype=np.float32)
        waist = np.zeros((n_frames, 2), dtype=np.float32)
        vel = np.zeros((n_frames, 2), dtype=np.float32)

        f.create_dataset("state/joint/position", data=arm)
        f.create_dataset("state/effector/position", data=eff_state)
        f.create_dataset("state/head/position", data=head)
        f.create_dataset("state/waist/position", data=waist)
        f.create_dataset("action/joint/position", data=arm)
        f.create_dataset("action/effector/position", data=eff_action)
        f.create_dataset("action/head/position", data=head)
        f.create_dataset("action/waist/position", data=waist)
        f.create_dataset("action/robot/velocity", data=vel)
    return path


def _make_stream_raw(tmp_path: Path) -> Path:
    """构造含归档 + 展开目录 + 坏集 + 裁剪集 + 共用 proprio_stats.tar 的小型 AgiBot 原生数据集。"""
    import numpy as np
    from agibot2lerobot import robot as robot_mod

    cfg = robot_mod.load(task_id="327")
    raw_root = tmp_path / "raw_alpha"
    (raw_root / "task_info").mkdir(parents=True)
    (raw_root / "observations/327").mkdir(parents=True)
    (raw_root / "proprio_stats").mkdir(parents=True)

    task_info = [
        {
            "episode_id": 101,
            "task_name": "Make a Sandwich",
            "init_scene_text": "kitchen table",
            "label_info": {"action_config": [{"start_frame": 0, "end_frame": 40, "action_text": "pick bread", "skill": "pick"}]},
        },
        {
            "episode_id": 102,
            "task_name": "Make a Sandwich",
            "init_scene_text": "kitchen table",
            "label_info": {"action_config": []},
        },
        {
            "episode_id": 103,
            "task_name": "Make a Sandwich",
            "init_scene_text": "kitchen table",
            "label_info": {"action_config": [{"start_frame": 110, "end_frame": 240, "action_text": "place cheese", "skill": "place"}]},
        },
        {
            "episode_id": 104,
            "task_name": "Make a Sandwich",
            "init_scene_text": "kitchen table",
            "label_info": {"action_config": [{"start_frame": 0, "end_frame": 35, "action_text": "pick bread", "skill": "pick"}]},
        },
        {
            "episode_id": 105,
            "task_name": "Make a Sandwich",
            "init_scene_text": "kitchen table",
            "label_info": {"action_config": []},
        },
    ]
    (raw_root / "task_info/task_327.json").write_text(json.dumps(task_info), encoding="utf-8")

    # 生成各集 h5 并打包进共用 proprio_stats.tar（不解压）
    h5_stage = tmp_path / "_h5_stage"
    _write_synthetic_h5(h5_stage / "327/101/proprio_stats.h5", 40, static_head=0, value_bias=0.1)
    _write_synthetic_h5(h5_stage / "327/102/proprio_stats.h5", 40, static_head=0, value_bias=0.2)
    _write_synthetic_h5(h5_stage / "327/103/proprio_stats.h5", 240, static_head=121, value_bias=0.3)
    _write_synthetic_h5(h5_stage / "327/104/proprio_stats.h5", 35, static_head=0, value_bias=0.4)
    _write_synthetic_h5(h5_stage / "327/105/proprio_stats.h5", 35, static_head=0, value_bias=0.5)
    with tarfile.open(raw_root / "proprio_stats/proprio_stats.tar", "w") as tf:
        for ep in ("101", "102", "103", "104", "105"):
            tf.add(h5_stage / f"327/{ep}/proprio_stats.h5", arcname=f"327/{ep}/proprio_stats.h5")

    # 为 101（40帧运动）、102（缺一路相机）、103（240帧前121静止触发裁剪）生成视频并打包成 tar
    def _frames(n: int, static_head: int, tint: int):
        base = np.full((64, 96, 3), tint, dtype=np.uint8)
        out = [base.copy() for _ in range(n)]
        for i in range(static_head, n):
            out[i][:, (i % 60) : (i % 60) + 16] = 230
        return out

    obs_stage = tmp_path / "_obs_stage"
    ep_specs = [("101", 40, 0, 50, False), ("102", 40, 0, 70, True), ("103", 240, 121, 90, False)]
    for ep, n, sh, tint, drop_one in ep_specs:
        fr = _frames(n, sh, tint)
        for idx_v, vcfg in enumerate(cfg.videos):
            if drop_one and idx_v == 1:
                continue
            _write_synthetic_video(obs_stage / ep / vcfg.file, fr, fps=30)
        (obs_stage / ep / "depth").mkdir(parents=True, exist_ok=True)
        (obs_stage / ep / "depth/head_depth_000000.png").write_bytes(b"fake-depth-png")

    with tarfile.open(raw_root / "observations/327/101-103.tar", "w") as tf:
        for ep, *_ in ep_specs:
            tf.add(obs_stage / ep, arcname=ep)

    # 104 直接作为 raw_root 上已展开的目录存在（不在 tar 里）
    fr_104 = _frames(35, 0, 120)
    for vcfg in cfg.videos:
        _write_synthetic_video(raw_root / "observations/327/104" / vcfg.file, fr_104, fps=30)

    shutil.rmtree(h5_stage)
    shutil.rmtree(obs_stage)
    return raw_root


def test_stream_per_episode_uploads_cleans_local_and_verifies(tmp_path, monkeypatch):
    """验证流式模式逐集解压→转换→上传 NAS→立即删本地临时文件，并产出可通过自检与 SHA-256 校验的 v2.1 数据集。"""
    import hashlib
    from agibot2lerobot import convert, publish, robot, stream, verify
    from agibot2lerobot.layout import Layout
    from agibot2lerobot.report import Reporter

    raw_root = _make_stream_raw(tmp_path)
    nas_root = tmp_path / "nas_alpha"
    nas_root.mkdir()
    work_root = tmp_path / "local_work"

    layout = Layout.create(raw_root, index_cache=work_root / "tar_index")
    options = convert.options_from_config(robot.load(task_id="327"), workers=1, stats_frames=10)

    # 监听上传过程：当上传第 2 个合格集（ep_idx=1，原 103）时，第 1 个集（原 101）的本地解压与暂存目录必须已被删除
    seen_data_uploads: list[str] = []
    real_upload = stream._upload_file

    def spy_upload(src: Path, dst: Path, verify_hash: bool):
        if dst.name.startswith("episode_") and dst.suffix == ".parquet":
            seen_data_uploads.append(dst.name)
            if dst.name == "episode_000001.parquet":
                assert not (work_root / "make_a_sandwich/tmp_extract/101").exists()
                assert not (work_root / "make_a_sandwich/tmp_stage/101").exists()
                assert (nas_root / ".make_a_sandwich.streaming/data/chunk-000/episode_000000.parquet").is_file()
        return real_upload(src, dst, verify_hash)

    monkeypatch.setattr(stream, "_upload_file", spy_upload)

    res = stream.stream_task(layout, "327", nas_root, options, Reporter(), work_root=work_root, verify_hash=True)
    assert res["status"] == "ok"
    assert res["episodes"] == 3  # 101, 103(裁剪), 104(已展开)；102缺相机、105无观测均自动跳过
    assert res["trimmed_episodes"] == 1
    assert res["deleted_frames"] == 106
    assert seen_data_uploads == ["episode_000000.parquet", "episode_000001.parquet", "episode_000002.parquet"]

    final = nas_root / "make_a_sandwich"
    assert final.is_dir()
    assert not (nas_root / ".make_a_sandwich.streaming").exists()
    assert not (work_root / "make_a_sandwich").exists()
    # 源盘已展开的 104 绝不被删除
    assert (raw_root / "observations/327/104/videos/head_color.mp4").is_file()

    # 全量与抽样两种结构校验均通过
    assert verify.check_structure(final, video_header_check="all") == []
    assert verify.check_structure(final, video_header_check="sample") == []

    # 校验 agibot_manifest.sha256 覆盖所有正式文件且内容逐字节一致
    manifest_lines = (final / publish.MANIFEST).read_text(encoding="utf-8").splitlines()
    listed = {}
    for line in manifest_lines:
        digest, rel = line.split("  ", 1)
        listed[rel] = digest
        assert hashlib.sha256((final / rel).read_bytes()).hexdigest() == digest
    actual_files = {
        str(p.relative_to(final)) for p in final.rglob("*") if p.is_file() and str(p.relative_to(final)) != publish.MANIFEST
    }
    assert set(listed) == actual_files

    conv_meta = json.loads((final / "meta/agibot_conversion.json").read_text(encoding="utf-8"))
    skipped_map = {item["episode_id"]: item["reason"] for item in conv_meta["skipped_episodes"]}
    assert "102" in skipped_map and "105" in skipped_map


def test_stream_resume_after_mid_task_interruption_and_orphan_cleanup(tmp_path, monkeypatch):
    """验证中途 NAS I/O 中断后保留已传集与断点，续跑自动清理未提交残留、不重传已完集并重试瞬时 EACCES。"""
    import errno
    from agibot2lerobot import convert, robot, stream, verify
    from agibot2lerobot.layout import Layout
    from agibot2lerobot.report import Reporter

    raw_root = _make_stream_raw(tmp_path)
    nas_root = tmp_path / "nas_alpha"
    nas_root.mkdir()
    work_root = tmp_path / "local_work"
    layout = Layout.create(raw_root, index_cache=work_root / "tar_index")
    options = convert.options_from_config(robot.load(task_id="327"), workers=1, stats_frames=10)

    # 第一次运行：允许 ep 0（原 101）成功落盘，在上传 ep 1（原 103）时模拟存储 EIO 中断
    real_upload = stream._upload_file

    def fail_on_ep1(src: Path, dst: Path, verify_hash: bool):
        if dst.name == "episode_000001.parquet":
            raise OSError(errno.EIO, "simulated NAS drop on episode 1")
        return real_upload(src, dst, verify_hash)

    monkeypatch.setattr(stream, "_upload_file", fail_on_ep1)
    with pytest.raises(OSError):
        stream.stream_task(layout, "327", nas_root, options, Reporter(), work_root=work_root)

    streaming_dir = nas_root / ".make_a_sandwich.streaming"
    assert (streaming_dir / "data/chunk-000/episode_000000.parquet").is_file()
    assert (work_root / "make_a_sandwich/stream_meta.json").is_file()
    journal = work_root / "make_a_sandwich/stream_journal.jsonl"
    assert len(journal.read_text(encoding="utf-8").splitlines()) >= 1
    assert not (work_root / "make_a_sandwich/tmp_extract").exists()
    assert not (work_root / "make_a_sandwich/tmp_stage").exists()

    # 人为植入半截掉电尾行与未提交残留（孤儿 episode_000001、.tmp 与半成品 meta/），验证续跑前自动清理
    with journal.open("ab") as jf:
        jf.write(b'{"op": "complete", "broken_tail')
    (streaming_dir / "data/chunk-000/episode_000001.parquet").write_bytes(b"corrupt-orphan")
    (streaming_dir / "videos/.stray.tmp").write_bytes(b"tmp")
    (streaming_dir / "meta").mkdir(parents=True, exist_ok=True)
    (streaming_dir / "meta/info.json").write_text("{}", encoding="utf-8")

    # 第二次续跑：记录上传的 episode parquet（不应再重传 ep 0），并给最终 rename 注入一次瞬时 EACCES
    re_uploaded: list[str] = []

    def track_upload(src: Path, dst: Path, verify_hash: bool):
        if dst.name.startswith("episode_") and dst.suffix == ".parquet":
            re_uploaded.append(dst.name)
        return real_upload(src, dst, verify_hash)

    real_rename = Path.rename
    rename_hits = 0

    def flaky_rename(self, target):
        nonlocal rename_hits
        if Path(target) == nas_root / "make_a_sandwich" and rename_hits == 0:
            rename_hits += 1
            raise PermissionError(errno.EACCES, "simulated transient NFS EACCES on stream finalize")
        return real_rename(self, target)

    monkeypatch.setattr(stream, "_upload_file", track_upload)
    monkeypatch.setattr(Path, "rename", flaky_rename)

    res = stream.stream_task(layout, "327", nas_root, options, Reporter(), work_root=work_root)
    assert res["status"] == "ok" and res["episodes"] == 3
    assert rename_hits == 1
    assert re_uploaded == ["episode_000001.parquet", "episode_000002.parquet"]
    assert not (nas_root / "make_a_sandwich/videos/.stray.tmp").exists()
    assert verify.check_structure(nas_root / "make_a_sandwich") == []


def test_cli_stream_skips_already_published_and_rejects_v30(tmp_path):
    """验证 cli stream 子命令可端到端跑通、二次运行自动跳过已发布任务，并拒绝 v3.0。"""
    from agibot2lerobot import cli

    raw_root = _make_stream_raw(tmp_path)
    nas_root = tmp_path / "nas_alpha"
    nas_root.mkdir()
    work_root = tmp_path / "local_work"

    rc_v3 = cli.main([
        "stream", "--raw-root", str(raw_root), "--task-id", "327",
        "--publish-root", str(nas_root), "--work-root", str(work_root),
        "--format", "v3.0", "--workers", "1",
    ])
    assert rc_v3 == 1

    rc1 = cli.main([
        "stream", "--raw-root", str(raw_root), "--task-id", "327",
        "--publish-root", str(nas_root), "--work-root", str(work_root),
        "--workers", "2", "--stats-frames", "10", "--max-episodes", "2",
    ])
    assert rc1 == 0
    assert (nas_root / "make_a_sandwich/meta/info.json").is_file()

    # 二次运行跳过已发布任务
    rc2 = cli.main([
        "stream", "--raw-root", str(raw_root), "--task-id", "327",
        "--publish-root", str(nas_root), "--work-root", str(work_root),
        "--workers", "1",
    ])
    assert rc2 == 0


def test_verify_structure_reads_parquet_with_nfs_eacces_retry(tmp_path, monkeypatch):
    """验证 verify.check_structure 通过 fsio.read_bytes 读 parquet，遇到瞬时 NFS EACCES 自动重试恢复。"""
    import errno
    from agibot2lerobot import convert, fsio, robot, stream, verify
    from agibot2lerobot.layout import Layout
    from agibot2lerobot.report import Reporter

    monkeypatch.setattr(fsio, "_RETRY_DELAYS", (0.0, 0.0, 0.0))
    raw_root = _make_stream_raw(tmp_path)
    nas_root = tmp_path / "nas_alpha"
    nas_root.mkdir()
    work_root = tmp_path / "local_work"
    layout = Layout.create(raw_root, index_cache=work_root / "tar_index")
    options = convert.options_from_config(robot.load(task_id="327"), workers=1, stats_frames=10, max_episodes=1)
    stream.stream_task(layout, "327", nas_root, options, Reporter(), work_root=work_root)

    final = nas_root / "make_a_sandwich"
    target_pq = final / "data/chunk-000/episode_000000.parquet"
    real_open_fd = fsio.open_fd
    hits = 0

    def flaky_open_fd(path, directory=False):
        nonlocal hits
        if Path(path) == target_pq and hits < 2:
            hits += 1
            raise PermissionError(errno.EACCES, "simulated transient NFS EACCES on parquet verify")
        return real_open_fd(path, directory=directory)

    monkeypatch.setattr(fsio, "open_fd", flaky_open_fd)
    assert verify.check_structure(final, video_header_check="all") == []
    assert hits == 2


def test_fsio_open_fd_refreshes_parent_dir_on_eacces_for_synology_acl(tmp_path, monkeypatch):
    """验证 open_fd 遇 EACCES 时先 POSIX_FADV_DONTNEED 驱逐父目录页缓存，再 scandir+stat 触发全页 READDIRPLUS。"""
    import errno
    from agibot2lerobot import fsio

    monkeypatch.setattr(fsio, "_RETRY_DELAYS", (0.0, 0.0))
    target = tmp_path / "chunk" / "ep.parquet"
    target.parent.mkdir()
    target.write_bytes(b"PAR1")

    events = []
    dir_ino = target.parent.stat().st_ino
    real_open = os.open
    real_scandir = os.scandir
    real_fadvise = os.posix_fadvise

    def spy_fadvise(fd, offset, length, advice):
        if offset == 0 and length == 0 and advice == os.POSIX_FADV_DONTNEED:
            events.append(("fadvise", os.fstat(fd).st_ino))
        real_fadvise(fd, offset, length, advice)

    class _SpyEntry:
        def __init__(self, inner):
            self._inner = inner

        def stat(self, *, follow_symlinks=True):
            events.append(("stat", self._inner.name, follow_symlinks))
            return self._inner.stat(follow_symlinks=follow_symlinks)

    class _SpyScandir:
        def __init__(self, p):
            self._inner = real_scandir(p)
            self._p = Path(p)

        def __enter__(self):
            if self._p == target.parent:
                events.append(("scandir", self._p.stat().st_ino))
            self._it = self._inner.__enter__()
            return self

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

        def __iter__(self):
            for entry in self._it:
                yield _SpyEntry(entry)

    def cold_lookup_open(path, flags, *args, **kwargs):
        if Path(path) == target and ("stat", "ep.parquet", False) not in events:
            raise PermissionError(errno.EACCES, "simulated UGREEN NAS cold LOOKUP 0o000")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "posix_fadvise", spy_fadvise)
    monkeypatch.setattr(os, "scandir", _SpyScandir)
    monkeypatch.setattr(os, "open", cold_lookup_open)
    assert fsio.read_bytes(target) == b"PAR1"
    assert events == [
        ("fadvise", dir_ino),
        ("scandir", dir_ino),
        ("stat", "ep.parquet", False),
    ]


def test_iter_members_clears_tarfile_member_cache(tmp_path):
    """验证 archive.iter_members 在遍历 tar 归档时可完整读出所有成员且始终清空内部 members 缓存。"""
    import io
    import tarfile
    from agibot2lerobot import archive

    tar_path = tmp_path / "sample.tar"
    with tarfile.open(tar_path, "w") as tf:
        for i in range(6):
            data = f"payload-{i}".encode()
            ti = tarfile.TarInfo(f"100/file_{i}.bin")
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))

    arc, raw_f = archive.open_tar(tar_path)
    seen = []
    with raw_f, arc:
        for m in archive.iter_members(arc):
            assert len(arc.members) <= 1
            seen.append((m.name, arc.extractfile(m).read().decode()))
        assert arc.members == []
    assert seen == [(f"100/file_{i}.bin", f"payload-{i}") for i in range(6)]


def test_decode_resized_frames_matches_full_decode(tmp_path):
    """验证 raw.decode_resized_frames 逐帧缩放结果与全帧解码后再缩放逐像素完全一致。"""
    import av
    import numpy as np
    from PIL import Image
    from agibot2lerobot import raw

    mp4 = tmp_path / "clip.mp4"
    with av.open(str(mp4), mode="w") as container:
        stream = container.add_stream("libx264", rate=30)
        stream.width = 160
        stream.height = 128
        stream.pix_fmt = "yuv420p"
        for i in range(10):
            arr = np.full((128, 160, 3), (i * 25, 100, 255 - i * 20), dtype=np.uint8)
            frame = av.VideoFrame.from_ndarray(arr, format="rgb24").reformat(format="yuv420p")
            for pkt in stream.encode(frame):
                container.mux(pkt)
        for pkt in stream.encode():
            container.mux(pkt)

    indices = [0, 3, 6, 9]
    full = raw.decode_frames(mp4, indices)
    expected = np.stack([np.asarray(Image.fromarray(f).resize((160, 96)), dtype=np.float32) for f in full])
    actual = raw.decode_resized_frames(mp4, indices, (160, 96))
    assert np.array_equal(actual, expected)






