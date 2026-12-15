"""用真实小分片、合成视频和临时目录验证唯一一套 12 项校验规则。"""

import json
import os
import subprocess
import sys
import tomllib
from fractions import Fraction
from pathlib import Path

import av
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from validator import Validation, cli_main

DATA = "data/chunk-000/file-000.parquet"
EPISODES = "meta/episodes/chunk-000/file-000.parquet"
TASKS = "meta/tasks.parquet"
VIDEO = "videos/head/chunk-000/file-000.mp4"
DEFAULT_TEST_TOL = 0.001


def write(root, path, columns):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(columns), file, row_group_size=3)


def change(root, path, **columns):
    data = pq.read_table(root / path).to_pydict()
    write(root, path, {**data, **columns})


def clip(root, rate=30, *, relative=VIDEO, frames=3, fragmented=False):
    """生成头部在前、含延迟解码帧的 MP4，视频和数据表可有不同帧数。"""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = "frag_keyframe+empty_moov" if fragmented else "faststart"
    with av.open(str(path), "w", options={"movflags": flags}) as out:
        stream = out.add_stream("libx264", rate=rate)
        stream.width = stream.height = 16
        stream.pix_fmt = "yuv420p"
        stream.options = {"bf": "2", "g": "6"}
        for i in range(frames):
            frame = av.VideoFrame(16, 16, "yuv420p")
            for plane in frame.planes:
                plane.update(bytes([i]) * plane.buffer_size)
            for pkt in stream.encode(frame):
                out.mux(pkt)
        for pkt in stream.encode():
            out.mux(pkt)


def info(root, **updates):
    path = root / "meta/info.json"
    payload = json.loads(path.read_text()) if path.exists() else {}
    path.write_text(json.dumps({**payload, **updates}))


def assert_contract(report):
    """完成后的报告只能有 pass / warn，绝不出现 fail 或 incomplete。"""
    assert report["status"] in ("pass", "warn")
    assert report["verdict"] == report["status"]
    assert report["coverage"] == "full"
    assert report["incomplete_count"] == 0
    assert len(report["l1_checks"]) == 12
    statuses = [item["status"] for item in report["l1_checks"]]
    assert all(status in ("pass", "warn") for status in statuses)
    expected = "warn" if "warn" in statuses else "pass"
    assert report["status"] == expected
    assert report["l1_warn_count"] == sum(status == "warn" for status in statuses)


@pytest.fixture
def root(tmp_path):
    """两集共用一片，行组跨集，任务使用匿名索引，非标准向量名中包含 NaN 和 Inf。"""
    base = tmp_path / "ego head"
    write(base, TASKS, {"task_index": [0, 1], "__index_level_0__": ["unknown", "test"]})
    write(
        base,
        EPISODES,
        {
            "episode_index": [0, 1],
            "length": [2, 2],
            "dataset_from_index": [0, 2],
            "dataset_to_index": [2, 4],
            "data/chunk_index": [0, 0],
            "data/file_index": [0, 0],
        },
    )
    write(
        base,
        DATA,
        {
            "episode_index": [0, 0, 1, 1],
            "frame_index": [0, 1, 0, 1],
            "index": list(range(4)),
            "task_index": [0, 0, 1, 1],
            "timestamp": pa.array([0, 1 / 30, 0, 1 / 30], type=pa.float32()),
            "gripper": [[1.0, 2.0], [float("nan"), 3.0], [float("inf"), 0.0], [2.0, 5.0]],
        },
    )
    info(
        base,
        codebase_version="v3.0",
        total_episodes=2,
        total_frames=4,
        fps=30,
        splits={"train": "0:1", "test": "1:2"},
        features={},
    )
    return base


def warn(root, number, fragment, *, rate_tol=DEFAULT_TEST_TOL):
    result = Validation(root, rate_tol=rate_tol).run()
    assert_contract(result)
    assert result["status"] == "warn", result
    item = result["l1_checks"][number - 1]
    assert item["status"] == "warn" and item["number"] == number, item
    assert fragment in item["detail"] and item["evidence"]["count"] > 0, item
    return result


def test_only_twelve_and_read_only(root):
    """路径空格、单相机、非标准字段、相等动作与状态、占位文本和统计异常均不增加规则。"""
    clip(root)
    info(
        root,
        features={
            "head": {"dtype": "video"},
            "speech": {"dtype": "language"},
            "observation.state": {"dtype": "float32", "shape": [1], "names": ["s0"]},
            "action": {"dtype": "float32", "shape": [1], "names": ["a0"]},
            "timestamp": {"dtype": "float32", "shape": [1], "names": None},
            "next.reward": {"dtype": "float32", "shape": [1], "names": None},
        },
    )
    change(root, DATA, action=[[2.0]] * 4, **{"observation.state": [[2.0]] * 4})
    (root / "meta/stats.json").write_text('{"min": [NaN]}')
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    result = Validation(root, rate_tol=DEFAULT_TEST_TOL).run()
    assert_contract(result)
    assert result["verdict"] == "pass", result
    assert [item["number"] for item in result["l1_checks"] if item["status"] == "pass"] == list(
        range(1, 13)
    )
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    "name,where",
    [
        (TASKS, "meta/tasks.parquet"),
        (EPISODES, "meta/episodes"),
        (DATA, "data/"),
        ("meta/info.json", "meta/info.json"),
        (VIDEO, "videos/"),
    ],
)
def test_01_structure(root, name, where):
    """核心文件缺失必须明确定位且全部 12 项均给出结果，未声明视频的正例无需 videos。"""
    if name == VIDEO:
        info(root, features={"head": {"dtype": "video"}})
    else:
        (root / name).unlink()
    warn(root, 1, where)


@pytest.mark.parametrize(
    "name",
    [
        "left.tmp",
        "left.part",
        "left.aria2",
        ".edit.swp",
        ".rsync-partial",
        "empty",
        "locked",
        "link",
    ],
)
def test_02_artifacts(root, name):
    """检查普通文件、目录、空文件与不可读项，且不跟随软链。"""
    path = root / name
    if name == ".rsync-partial":
        path.mkdir()
    elif name == "link":
        path.symlink_to(root.parent)
    else:
        path.write_bytes(b"" if name == "empty" else b"x")
        if name == "locked":
            path.chmod(0)
    warn(root, 2, name)


@pytest.mark.parametrize("name", [DATA, EPISODES, TASKS, VIDEO, "meta/aux.parquet", "other.mp4"])
def test_03_truncated(root, name):
    """元数据、数据、辅助分片与所有 MP4 都要实际读取，含 moov 在前的尾部截断。"""
    if name == VIDEO:
        clip(root)
        path = root / name
        path.write_bytes(path.read_bytes()[:-12])
    else:
        (root / name).write_bytes(b"bad")
    warn(root, 3, name)


def test_video_extra_frames_are_reported_per_camera(root):
    """一条相机流跨两个分片的富余帧只做说明，其他相机和预览不并入计数。"""
    clip(root, frames=4)
    clip(root, relative="videos/head/chunk-000/file-001.mp4", frames=2)
    clip(root, relative="videos/wrist/chunk-000/file-000.mp4", frames=4)
    clip(root, relative="preview.mp4", rate=24, frames=12)
    report = Validation(root, rate_tol=DEFAULT_TEST_TOL).run()
    assert_contract(report)
    assert report["verdict"] == "pass"
    item = report["l1_checks"][2]
    assert "富余" in item["detail"] and "head" in item["detail"]
    frames = item["evidence"]["video_frames"]
    assert frames["compared_streams"] == 4 and frames["mismatched_streams"] == 0
    assert frames["declared_frames"] == frames["decoded_frames"] == 22
    assert frames["cameras"]["head"]["decoded_frames"] == 6
    assert frames["cameras"]["head"]["difference_from_data"] == 2
    assert frames["cameras"]["wrist"]["difference_from_data"] == 0


def test_fragmented_video_reports_no_declared_count(root):
    """分段容器不声明帧数时如实记录，只核对已能解码的内容。"""
    clip(root, frames=8, fragmented=True)
    report = Validation(root, rate_tol=DEFAULT_TEST_TOL).run()
    assert_contract(report)
    assert report["verdict"] == "pass"
    item = report["l1_checks"][2]
    frames = item["evidence"]["video_frames"]
    assert frames["compared_streams"] == 0 and frames["undeclared_streams"] == 1
    assert frames["declared_frames"] is None and frames["decoded_frames"] == 8
    assert frames["cameras"]["head"]["declared_frames"] is None
    assert frames["undeclared_examples"][0]["declared_frames"] is None
    assert frames["undeclared_examples"][0]["decoded_frames"] == 8
    assert "未声明" in item["detail"]


def test_faststart_truncation_is_located_even_with_extra_frames(root):
    """完整 moov 加上截断 mdat 仍能打开，其他文件的富余帧不能抵消单文件的缺帧。"""
    clip(root, frames=30)
    path = root / VIDEO
    path.write_bytes(path.read_bytes()[:-12])
    clip(root, relative="videos/head/chunk-000/file-001.mp4", frames=4)
    with av.open(str(path)) as movie:
        assert movie.streams.video[0].frames == 30
    result = Validation(root, rate_tol=DEFAULT_TEST_TOL).run()
    assert_contract(result)
    assert result["verdict"] == "warn"
    item = result["l1_checks"][2]
    assert item["status"] == "warn" and VIDEO in item["detail"]
    frames = item["evidence"]["video_frames"]
    assert frames["mismatched_streams"] == 1
    assert frames["cameras"]["head"]["difference_from_data"] == 29
    mismatch = frames["mismatches"][0]
    assert mismatch["path"] == VIDEO and mismatch["stream_index"] == 0
    assert mismatch["declared_frames"] == 30 and mismatch["decoded_frames"] == 29
    assert "29" in item["detail"] and "30" in item["detail"]
    assert result["l1_checks"][10]["status"] == "warn"
    assert VIDEO in result["l1_checks"][10]["detail"]


@pytest.mark.parametrize("field", ["total_frames", "total_episodes", "length", "rows"])
def test_04_three_sources(root, field):
    """三方任意一方计数漂移均告警，集长相互抵消也能定位。"""
    if field == "length":
        change(root, EPISODES, length=[1, 3])
    elif field == "rows":
        pq.write_table(pq.read_table(root / DATA).slice(0, 3), root / DATA)
    else:
        info(root, **{field: 7})
    warn(root, 4, "length" if field == "length" else "total_")


@pytest.mark.parametrize("indices", [[0, 1, 0, 1], [0, 0, 2, 2], [1, 1, 0, 0]])
def test_05_episode_order(root, indices):
    """交错、跳号或倒序均破坏集连续性。"""
    change(root, DATA, episode_index=indices)
    warn(root, 5, "episode_index")


@pytest.mark.parametrize(
    "path,key,values",
    [
        (DATA, "frame_index", [0, 1, 1, 2]),
        (DATA, "index", [0, 1, 1, 3]),
        (EPISODES, "dataset_from_index", [0, 1]),
        (EPISODES, "dataset_to_index", [1, 4]),
        (EPISODES, "data/chunk_index", [0, 1]),
        (EPISODES, "data/file_index", [0, 1]),
    ],
)
def test_06_indices(root, path, key, values):
    """全局行、集内帧、半开区间与实际分片坐标分别核对。"""
    change(root, path, **{key: values})
    warn(root, 6, path)


@pytest.mark.parametrize("placeholder", ["  ", "", None])
def test_07_unreferenced_task_is_ignored(root, placeholder):
    """任务表多一条空占位记录时，两集四帧只引用 0 和 1，整库应通过。"""
    write(root, TASKS, {"task_index": [0, 1, 2], "__index_level_0__": ["ok", "test", placeholder]})
    report = Validation(root, rate_tol=DEFAULT_TEST_TOL).run()
    assert_contract(report)
    assert report["verdict"] == "pass", report["l1_checks"][6]
    assert report["l1_checks"][6]["evidence"]["count"] == 0


@pytest.mark.parametrize(
    "task, placeholder, reason",
    [(2, "  ", "文本为空"), (2, "", "文本为空"), (2, None, "文本为空"), (9, "  ", "不存在")],
)
def test_07_invalid_reference_is_reported_at_frame(root, task, placeholder, reason):
    """仅末帧引用空白或缺失任务时，第 7 项只报告该帧一次，指出编号与原因。"""
    write(root, TASKS, {"task_index": [0, 1, 2], "__index_level_0__": ["ok", "test", placeholder]})
    change(root, DATA, task_index=[0, 0, 1, task])
    report = Validation(root, rate_tol=DEFAULT_TEST_TOL).run()
    assert_contract(report)
    item = report["l1_checks"][6]
    assert report["verdict"] == "warn" and item["status"] == "warn"
    assert item["evidence"]["count"] == 1
    assert f"{DATA} 行 3" in item["detail"] and f"task_index={task}" in item["detail"]
    assert reason in item["detail"]


@pytest.mark.parametrize("bad", ["null", "nested", "ragged", "dtype", "name", "width", "valid"])
def test_08_columns(root, bad):
    """跨片比较列、类型和向量维度，逐批检查嵌套空值和变长行。"""
    data = pq.read_table(root / DATA)
    pq.write_table(data.slice(0, 2), root / DATA)
    second = data.slice(2).to_pydict()
    second["timestamp"] = pa.array(second["timestamp"], type=pa.float32())
    if bad == "name":
        second["other"] = second.pop("gripper")
    elif bad != "valid":
        second["gripper"] = {
            "null": [None, [1.0, 2.0]],
            "nested": [[None, 1.0], [2.0, 3.0]],
            "ragged": [[1.0], [1.0, 2.0]],
            "dtype": [[1, 2], [3, 4]],
            "width": [[1.0], [2.0]],
        }[bad]
    write(root, "data/chunk-000/file-001.parquet", second)
    change(root, EPISODES, **{"data/file_index": [0, 1]})
    if bad == "valid":
        assert Validation(root, rate_tol=DEFAULT_TEST_TOL).run()["verdict"] == "pass"
    else:
        warn(root, 8, "file-001")


@pytest.mark.parametrize(
    "splits",
    [
        {"train": "-1:1"},
        {"train": "2:1"},
        {"test": "0:3"},
        {"train": "0.1:1"},
        {"test": [0, 2]},
        None,
    ],
)
def test_09_splits(root, splits):
    """拒绝负数、越界、倒序和无法解析的数据划分。"""
    info(root, splits=splits)
    warn(root, 9, "splits")


@pytest.mark.parametrize("stamp", [0, -0.1])
def test_10_monotone(root, stamp):
    """时间戳可在集之间重置，集内不能重复或倒退。"""
    change(root, DATA, timestamp=[0.0, 1 / 30, 0.0, stamp])
    warn(root, 10, "行 3")


@pytest.mark.parametrize("relative", ["preview.mp4", ".cache/extra.mp4"])
def test_preview_rate_does_not_affect_dataset(root, relative):
    """辅助 MP4 逐包检查，不参与数据集帧率比较，也不按名称或隐藏目录过滤。"""
    clip(root)
    clip(root, 24, relative=relative)
    report = Validation(root, rate_tol=DEFAULT_TEST_TOL).run()
    assert_contract(report)
    assert report["counts"]["mp4"] == 2
    assert report["l1_checks"][10]["status"] == "pass"
    assert report["verdict"] == "pass"


@pytest.mark.parametrize("relative", ["preview.mp4", ".cache/extra.mp4", VIDEO])
def test_damaged_video_coverage(root, relative):
    """损坏的 MP4 总是报第 3 项，数据流损坏时第 11 项明确标为 warn 而非 incomplete。"""
    clip(root)
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"broken")
    report = Validation(root, rate_tol=DEFAULT_TEST_TOL).run()
    assert_contract(report)
    assert report["verdict"] == "warn"
    assert report["l1_checks"][2]["status"] == "warn"
    assert relative in report["l1_checks"][2]["detail"]
    assert report["l1_checks"][10]["status"] == ("warn" if relative == VIDEO else "pass")


@pytest.mark.parametrize(
    "layout, relative",
    [
        ("videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4", VIDEO),
        (
            "media/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
            "media/head/chunk-000/file-000.mp4",
        ),
    ],
)
def test_declared_stream_rate(root, layout, relative):
    """标准和声明布局都按数据流处理，第 11 项只定位帧率不符的数据流。"""
    info(root, video_path=layout, features={"head": {"dtype": "video"}})
    clip(root, 24, relative=relative)
    clip(root, 25, relative="preview.mp4")
    report = Validation(root, rate_tol=DEFAULT_TEST_TOL).run()
    assert_contract(report)
    warned = [c["number"] for c in report["l1_checks"] if c["status"] == "warn"]
    assert warned == [11]
    item = report["l1_checks"][10]
    assert item["evidence"]["count"] == 1 and relative in item["detail"]


def test_hidden_residue_is_still_checked(root):
    """隐藏目录中的空文件和未完成传输仍由第 2 项报告。"""
    hidden = root / ".cache"
    hidden.mkdir()
    (hidden / "empty").touch()
    (hidden / "transfer.part").write_bytes(b"unfinished")
    item = Validation(root, rate_tol=DEFAULT_TEST_TOL).run()["l1_checks"][1]
    assert item["status"] == "warn" and item["evidence"]["count"] == 2
    assert "empty" in item["detail"] and "transfer.part" in item["detail"]


def test_11_fps_and_rate_tol_parameterization(root):
    """偏差率完全由 rate_tol 控制：29.97 vs 30000/1001 在 0.001 容限下通过，在 0 容限下告警。"""
    clip(root, Fraction(30000, 1001))
    info(root, fps=29.97)
    change(
        root, DATA, timestamp=pa.array([3600, 3600 + 1 / 29.97, 0, 1 / 29.97], type=pa.float32())
    )
    assert Validation(root, rate_tol=0.001).run()["verdict"] == "pass"
    # 严格容限 0 时，29.97 与 30000/1001 之间的 0.0001 相对偏差会触发第 11 项告警。
    warn(root, 11, VIDEO, rate_tol=0.0)
    clip(root, 25)
    warn(root, 11, VIDEO)
    change(root, DATA, timestamp=[0.0, 1 / 30, 0.0, 0.15])
    warn(root, 11, "步长")


@pytest.mark.parametrize(
    "bad_features,expected_key",
    [
        (
            {
                "observation.images.image": {"dtype": "video", "names": None},
                "timestamp": {"dtype": "float32", "names": None},
            },
            "observation.images.image",
        ),
        (
            {
                "observation.state": {"dtype": "float32", "shape": [2]},
                "action": {"dtype": "float32", "shape": [2], "names": ["a", "b"]},
            },
            "observation.state",
        ),
        (
            {
                "observation.state": {"dtype": "float32", "names": ["x", "y"]},
                "action": {"dtype": "float32", "names": ["dx", None]},
            },
            "action",
        ),
        (
            {
                "observation.effort": {"dtype": "float32", "names": {"axes": ["j0", None]}},
            },
            "observation.effort",
        ),
        (
            {
                "next.observation.state": {"dtype": "float32", "names": {"axes": None}},
            },
            "next.observation.state",
        ),
        (
            {
                "action.eef": None,
            },
            "action.eef",
        ),
    ],
)
def test_12_feature_names_warns_only_on_observation_or_action(root, bad_features, expected_key):
    """第 12 项只检查键名含 observation 或 action 的 feature，覆盖 null、缺键及嵌套 null。"""
    if "observation.images.image" in bad_features:
        clip(root, relative="videos/observation.images.image/chunk-000/file-000.mp4")
    info(root, features=bad_features)
    result = warn(root, 12, expected_key)
    warned = [c["number"] for c in result["l1_checks"] if c["status"] == "warn"]
    assert warned == [12]


def test_12_non_observation_action_null_names_ignored(root):
    """timestamp、episode_index、frame_index、index、task_index、next.reward/done 的 names=null 不告警。"""
    info(
        root,
        features={
            "observation.state": {"dtype": "float32", "shape": [1], "names": ["s0"]},
            "action": {"dtype": "float32", "shape": [1], "names": ["a0"]},
            "timestamp": {"dtype": "float32", "shape": [1], "names": None},
            "episode_index": {"dtype": "int64", "shape": [1], "names": None},
            "frame_index": {"dtype": "int64", "shape": [1], "names": None},
            "index": {"dtype": "int64", "shape": [1], "names": None},
            "task_index": {"dtype": "int64", "shape": [1], "names": None},
            "next.reward": {"dtype": "float32", "shape": [1], "names": None},
            "next.done": {"dtype": "bool", "shape": [1]},
        },
    )
    report = Validation(root, rate_tol=DEFAULT_TEST_TOL).run()
    assert_contract(report)
    assert report["verdict"] == "pass"
    assert report["l1_checks"][11]["status"] == "pass"


def test_12_missing_features_mapping_warns(root):
    """meta/info.json 缺失 features 字段或不是对象时第 12 项告警。"""
    payload = json.loads((root / "meta/info.json").read_text())
    payload.pop("features", None)
    (root / "meta/info.json").write_text(json.dumps(payload))
    warn(root, 12, "features")


def test_batch_boundary(root):
    """第 1025 帧故障跨过批次，仍与上一批末帧比较。"""
    n = 1026
    info(root, total_episodes=1, total_frames=n, splits={"train": "0:1"})
    change(
        root,
        EPISODES,
        **{
            "episode_index": [0],
            "length": [n],
            "dataset_from_index": [0],
            "dataset_to_index": [n],
            "data/chunk_index": [0],
            "data/file_index": [0],
        },
    )
    stamps = [i / 30 for i in range(n)]
    stamps[1024] = stamps[1023]
    write(
        root,
        DATA,
        {
            "index": list(range(n)),
            "episode_index": [0] * n,
            "frame_index": list(range(n)),
            "task_index": [0] * n,
            "timestamp": stamps,
        },
    )
    warn(root, 10, "行 1024")


@pytest.mark.parametrize("folder", ["videos", "recordings"])
def test_v2_video_path_and_preview(tmp_path, folder):
    """v2 的集号和 chunk 模板也能识别数据流，同目录的辅助文件仍只做容器检查。"""
    root = tmp_path / "v2"
    (root / "meta").mkdir(parents=True)
    info(
        root,
        codebase_version="v2.1",
        total_episodes=1,
        total_frames=2,
        fps=30,
        splits={"train": "0:1"},
        features={"camera.head": {"dtype": "video"}},
        video_path=folder
        + "/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4",
    )
    (root / "meta/episodes.jsonl").write_text('{"episode_index":0,"length":2}\n')
    (root / "meta/tasks.jsonl").write_text('{"task":"test","task_index":0}\n')
    write(
        root,
        "data/chunk-000/episode_000000.parquet",
        {
            "episode_index": [0, 0],
            "frame_index": [0, 1],
            "index": [0, 1],
            "task_index": [0, 0],
            "timestamp": [0.0, 1 / 30],
        },
    )
    video = folder + "/chunk-000/camera.head/episode_000000.mp4"
    clip(root, relative=video)
    clip(root, 24, relative="preview.mp4")
    assert Validation(root, rate_tol=DEFAULT_TEST_TOL).run()["verdict"] == "pass"
    clip(root, 24, relative=video)
    warn(root, 11, video)


@pytest.mark.parametrize("version", ["v2.0", "v2.1"])
def test_v2_cli_and_recheck(tmp_path, version):
    """真实启动器兼容 v2 JSONL 与自定义分片模板，独立终端和机器报告可区分数据告警。"""
    root = tmp_path / "v2"
    (root / "meta").mkdir(parents=True)
    info(
        root,
        codebase_version=version,
        total_episodes=1,
        total_frames=2,
        fps=30,
        splits={"train": "0:1"},
        data_path="data/{episode_chunk}/ep_{episode_index}.parquet",
        features={
            "observation.state": {"dtype": "float32", "shape": [1], "names": ["x"]},
            "action": {"dtype": "float32", "shape": [1], "names": ["a"]},
        },
    )
    (root / "meta/episodes.jsonl").write_text(
        '{"episode_index":0,"length":2}\n', encoding="utf-8-sig"
    )
    (root / "meta/tasks.jsonl").write_text(
        '{"task":"none","task_index":0}\n{"task":"  ","task_index":1}\n'
    )
    write(
        root,
        "data/0/ep_0.parquet",
        {
            "episode_index": [0, 0],
            "index": [0, 1],
            "frame_index": [[0], [1]],
            "task_index": [0, 0],
            "timestamp": [0.0, 1 / 30],
        },
    )
    cmd = [str(Path(__file__).resolve().parents[1] / "bin/lerobot_validator"), str(root)]
    env = {**os.environ, "LEROBOT_VALIDATOR_PYTHON": sys.executable}

    def call(*args):
        return subprocess.run(
            [*cmd, *args], check=False, capture_output=True, env=env, text=True, timeout=15
        )

    ok = call("--rate-tol", "0.001")
    ok_json = json.loads(ok.stdout)
    assert ok.returncode == 0 and ok_json["verdict"] == "pass" and ok_json["status"] == "pass", (
        ok.stderr
    )
    assert_contract(ok_json)
    (root / "dirty.tmp").touch()
    assert call("--rate-tol", "0.001").returncode == 1
    report = tmp_path / "report.json"
    assert call("--rate-tol", "0.001", "--report", str(report)).returncode == 0
    saved = json.loads(report.read_text())
    assert_contract(saved)
    assert saved["verdict"] == "warn" and saved["status"] == "warn"
    (root / "dirty.tmp").unlink()
    assert call("--rate-tol", "0.001", "--report", str(report)).returncode == 0
    passed = json.loads(report.read_text())
    assert_contract(passed)
    assert passed["verdict"] == "pass" and passed["status"] == "pass"


def test_manifest_writes_and_replaces_dataset_report(root):
    """按平台清单调用，校验 rate_tol 必填浮点参数，重检时旧报告不影响 12 项检查。"""
    clip(root)
    tool = Path(__file__).resolve().parents[1]
    manifest = tomllib.loads((tool / "rdp-tool.toml").read_text())
    assert manifest["modifies_input"] is True
    params = {p["key"]: p for p in manifest["params"]}
    rate_param = params["rate_tol"]
    assert rate_param["kind"] == "float"
    assert rate_param["required"] is True
    assert rate_param["flag"] == "--rate-tol"
    assert "default" not in rate_param
    args = [arg.format(input_path=root) for arg in manifest["run"]["args"]]
    args.extend([rate_param["flag"], "0.001"])
    report = root / "report.json"

    def run():
        result = subprocess.run(
            [tool / manifest["executable"], *args],
            check=False,
            env={**os.environ, "LEROBOT_VALIDATOR_PYTHON": sys.executable},
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0 and not result.stdout, result.stderr
        return json.loads(report.read_text())

    info(root, total_frames=5)
    warned = run()
    assert_contract(warned)
    assert warned["verdict"] == "warn" and warned["l1_checks"][3]["status"] == "warn"
    info(root, total_frames=4)
    with report.open() as previous:
        passed = run()
        assert json.load(previous) == warned
    assert_contract(passed)
    assert passed["verdict"] == "pass" and passed["status"] == "pass"
    assert [item["status"] for item in passed["l1_checks"]] == ["pass"] * 12
    assert {p.name for p in root.iterdir()} == {"data", "meta", "videos", "report.json"}


def test_no_placeholder_report_written_before_completion(root, monkeypatch):
    """落盘前绝不向数据集写入 status=incomplete 占位文件，中断失败也不残留报告。"""
    report = root / "report.json"
    observed_during_run = []

    original_compare = Validation.compare

    def spy_compare(self):
        observed_during_run.append(report.exists())
        return original_compare(self)

    monkeypatch.setattr(Validation, "compare", spy_compare)
    assert cli_main([str(root), "--rate-tol", "0.001", "--report", str(report)]) == 0
    assert observed_during_run == [False]
    assert report.exists()

    # 若执行中途抛出未捕获运行时异常，不能覆盖旧报告或写占位文件，且应返回 2。
    report.unlink()

    def crash(self):
        raise RuntimeError("simulated crash")

    monkeypatch.setattr(Validation, "compare", crash)
    assert cli_main([str(root), "--rate-tol", "0.001", "--report", str(report)]) == 2
    assert not report.exists()


@pytest.mark.parametrize("target", ["data", "info", "episodes", "tasks"])
def test_upstream_damage_never_skips_or_marks_incomplete(root, target):
    """任何前置核心文件损坏或缺失均扫完全部 12 项，受影响下游标 warn 且写明前置原因。"""
    clip(root)
    if target == "data":
        (root / DATA).write_bytes(b"broken")
        expected_warn = {3, 4, 5, 6, 7, 8, 10, 11}
    elif target == "info":
        (root / "meta/info.json").write_text("{bad json")
        expected_warn = {1, 4, 6, 9, 11, 12}
    elif target == "episodes":
        (root / EPISODES).write_bytes(b"broken")
        expected_warn = {3, 4, 5, 6}
    else:
        (root / TASKS).write_bytes(b"broken")
        expected_warn = {3, 7}

    result = Validation(root, rate_tol=DEFAULT_TEST_TOL).run()
    assert_contract(result)
    assert result["verdict"] == "warn"
    actual_warn = {c["number"] for c in result["l1_checks"] if c["status"] == "warn"}
    assert expected_warn.issubset(actual_warn), (expected_warn, actual_warn, result["l1_checks"])
    for num in expected_warn:
        assert result["l1_checks"][num - 1]["detail"] != "通过"


def test_fatal_cli_errors_print_debug_traceback_and_exit_2(root, tmp_path):
    """缺少或非法 --rate-tol、目录不存在/无权限、报告路径不可写时输出异常类型、阶段与堆栈并退出 2。"""
    entry = str(Path(__file__).resolve().parents[1] / "bin/lerobot_validator")
    env = {**os.environ, "LEROBOT_VALIDATOR_PYTHON": sys.executable}

    def run_cli(*args):
        return subprocess.run(
            [entry, *args], check=False, capture_output=True, env=env, text=True, timeout=15
        )

    # 1. 未传 --rate-tol
    r1 = run_cli(str(root))
    assert r1.returncode == 2
    assert "ValueError" in r1.stderr and "--rate-tol" in r1.stderr and "Traceback" in r1.stderr

    # 2. 非法 --rate-tol
    for bad_tol in ("-0.1", "nan", "inf", "abc"):
        r_bad = run_cli(str(root), "--rate-tol", bad_tol)
        assert r_bad.returncode == 2
        assert "ValueError" in r_bad.stderr and "Traceback" in r_bad.stderr

    # 3. 目标目录不存在
    missing = tmp_path / "does_not_exist"
    r_missing = run_cli(str(missing), "--rate-tol", "0.001")
    assert r_missing.returncode == 2
    assert "FileNotFoundError" in r_missing.stderr
    assert str(missing) in r_missing.stderr and "Traceback" in r_missing.stderr

    # 4. --report 父目录不存在或路径为目录
    r_rep_missing = run_cli(
        str(root), "--rate-tol", "0.001", "--report", str(tmp_path / "no_dir/report.json")
    )
    assert r_rep_missing.returncode == 2
    assert "FileNotFoundError" in r_rep_missing.stderr and "Traceback" in r_rep_missing.stderr

    ro_dir = tmp_path / "readonly_out"
    ro_dir.mkdir()
    ro_dir.chmod(0o555)
    try:
        r_ro = run_cli(str(root), "--rate-tol", "0.001", "--report", str(ro_dir / "report.json"))
        assert r_ro.returncode == 2
        assert "PermissionError" in r_ro.stderr and "Traceback" in r_ro.stderr
    finally:
        ro_dir.chmod(0o755)


def test_named_tasks_and_v3_chunk_metadata(root):
    """支持具名字符串索引，v3 不依赖 v2 的 chunks_size，集表自身引用也须对齐。"""
    info(root, chunks_size=None)
    write(root, TASKS, {"task_index": [0, 1], "prompt": ["hello", "world"]})
    assert Validation(root, rate_tol=DEFAULT_TEST_TOL).run()["verdict"] == "pass"
    change(
        root, EPISODES, **{"meta/episodes/chunk_index": [0, 0], "meta/episodes/file_index": [0, 1]}
    )
    warn(root, 6, "分片坐标")


def test_bad_task_not_masked_by_text_column(root):
    """任务列异常时不能用无关的备注列代替指令。"""
    write(root, TASKS, {"task_index": [0, 1], "task": [None, None], "note": ["ok", "ok"]})
    warn(root, 7, "task_index")
