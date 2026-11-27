"""视频元数据兼容回归：临时 LeRobot v3 产物经四层检查，仅替换 ffprobe 进程边界。"""

import json
import subprocess
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

from rdp.jobs.conversion._check_child import check
from rdp.jobs.conversion.check import check_output
from rdp.jobs.conversion.check_models import FeatureInfo


def _product(root: Path, feature: dict[str, Any]) -> Path:
    """两帧一集的完整最小 v3 产物；视频内容由 ffprobe 边界替身描述。"""
    arrow = import_module("pyarrow")
    parquet = import_module("pyarrow.parquet")
    (root / "meta/episodes/chunk-000").mkdir(parents=True)
    (root / "data/chunk-000").mkdir(parents=True)
    video = root / "videos/observation.images.camera/chunk-000/file-000.mkv"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"ffprobe boundary fixture")
    (root / "meta/info.json").write_text(
        json.dumps(
            {
                "codebase_version": "v3.0",
                "fps": 2,
                "total_episodes": 1,
                "total_frames": 2,
                "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
                "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mkv",
                "features": {
                    "observation.state": {"dtype": "float32", "shape": [1]},
                    "action": {"dtype": "float32", "shape": [1]},
                    "observation.images.camera": feature,
                },
            }
        )
    )
    (root / "meta/stats.json").write_text("{}")
    parquet.write_table(
        arrow.table({"task_index": [0], "task": ["测试"]}), root / "meta/tasks.parquet"
    )
    parquet.write_table(
        arrow.Table.from_pylist(
            [
                {
                    "episode_index": 0,
                    "length": 2,
                    "data/chunk_index": 0,
                    "data/file_index": 0,
                    "videos/observation.images.camera/chunk_index": 0,
                    "videos/observation.images.camera/file_index": 0,
                }
            ]
        ),
        root / "meta/episodes/chunk-000/file-000.parquet",
    )
    parquet.write_table(
        arrow.table(
            {
                "episode_index": [0, 0],
                "observation.state": [[0.0], [1.0]],
                "action": [[0.0], [1.0]],
            }
        ),
        root / "data/chunk-000/file-000.parquet",
    )
    return root


def _ffprobe(
    monkeypatch: pytest.MonkeyPatch,
    codec: str,
    *,
    width: int = 32,
    duration: float = 1.0,
) -> None:
    """保留真实元数据解析和四层编排，只替换外部探测器返回的编码、尺寸、秒数。"""

    def run(argv: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert Path(argv[0]).name == "ffprobe"
        assert Path(argv[-1]).is_file()
        payload = {
            "streams": [
                {"codec_name": codec, "width": width, "height": 16, "duration": str(duration)}
            ],
            "format": {"duration": str(duration)},
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize("declared, actual", [("png", "png"), ("libdav1d", "av1")])
def test_legacy_video_info_passes_all_layers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    declared: str,
    actual: str,
) -> None:
    """合法旧 video_info 中 PNG/AV1 编码被读取并核对，完整 v3 产物四层都通过。"""
    root = _product(
        tmp_path / "out",
        {
            "dtype": "video",
            "shape": [16, 32, 1 if declared == "png" else 3],
            "video_info": {"video.codec": declared, "video.width": 32, "video.height": 16},
            "names": ["height", "width", "channels"],
            "vendor_extension": {"depth": declared == "png"},
        },
    )
    _ffprobe(monkeypatch, actual)
    original = (root / "meta/info.json").read_bytes()
    report = check(root, "v3.0", tmp_path)
    assert [layer.result for layer in report.layers] == ["通过"] * 4
    assert report.warning_count == 0
    assert (root / "meta/info.json").read_bytes() == original


@pytest.mark.parametrize(
    "legacy",
    [
        {"video.codec": "av1"},
        {"video.codec": "h264", "video.width": 64},
        None,
        [],
    ],
)
def test_dual_video_metadata_conflicts_or_invalid_legacy_are_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    legacy: object,
) -> None:
    """两份声明冲突或旧字段形状不合法时在结构层拒绝，不能因 info 可用就忽略旧字段。"""
    root = _product(
        tmp_path / "out",
        {
            "dtype": "video",
            "shape": [16, 32, 3],
            "info": {"video.codec": "h264", "video.width": 32},
            "video_info": legacy,
        },
    )
    _ffprobe(monkeypatch, "h264")
    report = check(root, "v3.0", tmp_path)
    assert [layer.result for layer in report.layers] == ["不通过", "未检查", "未检查", "未检查"]


@pytest.mark.parametrize("field", ["info", "video_info"])
@pytest.mark.parametrize(
    "observation",
    [
        ("png", "av1", 32, 1.0),
        ("libdav1d", "h264", 32, 1.0),
        ("libunknown", "unknown", 32, 1.0),
        ("libdav1d", "av1", 64, 1.0),
        ("libdav1d", "av1", 32, 2.0),
    ],
)
def test_video_compatibility_preserves_codec_size_and_duration_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    observation: tuple[str, str, int, float],
) -> None:
    """新旧字段均严格拒绝不同编码、未知 lib 前缀别名、错误尺寸和超过一帧的时长差。"""
    declared, actual, width, duration = observation
    root = _product(
        tmp_path / "out",
        {
            "dtype": "video",
            "shape": [16, 32, 3],
            field: {"video.codec": declared},
        },
    )
    _ffprobe(monkeypatch, actual, width=width, duration=duration)
    report = check(root, "v3.0", tmp_path)
    assert [layer.result for layer in report.layers] == ["通过", "通过", "不通过", "未检查"]
    assert report.layers[2].diagnostics[0].rule == "conversion.check.video"


@pytest.mark.parametrize(
    "current, legacy",
    [
        ({"video.codec": "h264"}, None),
        ({"video.codec": "h264"}, {"video.codec": "h264", "video.width": 32}),
        ({"video.codec": "h264"}, {"video.width": 32}),
        ({"video.width": 32}, {"video.codec": "h264"}),
    ],
)
def test_current_info_and_consistent_dual_fields_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    current: dict[str, Any],
    legacy: dict[str, Any] | None,
) -> None:
    """当前 MCAP info 形状不变；新旧字段的相同键一致、互补键合并时仍通过。"""
    feature: dict[str, Any] = {
        "dtype": "video",
        "shape": [16, 32, 3],
        "info": current,
        "names": ["height", "width", "channels"],
        "vendor_extension": "retained",
    }
    if legacy is not None:
        feature["video_info"] = legacy
    root = _product(tmp_path / "out", feature)
    _ffprobe(monkeypatch, "h264")
    report = check(root, "v3.0", tmp_path)
    assert [layer.result for layer in report.layers] == ["通过"] * 4


def test_feature_normalization_preserves_extra_fields() -> None:
    """旧别名进入规范 info，额外 feature 字段保留在内存序列化结果，不生成两份声明。"""
    feature = FeatureInfo.model_validate_json(
        json.dumps(
            {
                "dtype": "video",
                "shape": [16, 32, 1],
                "video_info": {"video.codec": "png"},
                "names": ["height", "width", "channels"],
                "vendor_extension": {"depth": True},
            }
        )
    )
    assert feature.model_dump(mode="json") == {
        "dtype": "video",
        "shape": [16, 32, 1],
        "info": {"video.codec": "png"},
        "names": ["height", "width", "channels"],
        "vendor_extension": {"depth": True},
    }


def _v21_cleaned_product(root: Path, declared_codec: str) -> Path:
    """构造两集 G2 清洗 v2.1 产物：ep 0 发生裁剪重编，ep 1 未裁保持原流。"""
    arrow = import_module("pyarrow")
    parquet = import_module("pyarrow.parquet")
    (root / "meta").mkdir(parents=True)
    (root / "data/chunk-000").mkdir(parents=True)
    vdir = root / "videos/chunk-000/observation.images.top_head"
    vdir.mkdir(parents=True)
    for idx in (0, 1):
        (vdir / f"episode_{idx:06d}.mp4").write_bytes(b"mp4-fixture")
        parquet.write_table(
            arrow.table(
                {
                    "episode_index": [idx, idx],
                    "observation.state": [[0.0], [1.0]],
                    "action": [[0.0], [1.0]],
                }
            ),
            root / f"data/chunk-000/episode_{idx:06d}.parquet",
        )
    (root / "meta/info.json").write_text(
        json.dumps(
            {
                "codebase_version": "v2.1",
                "robot_type": "g2a",
                "fps": 2,
                "chunks_size": 1000,
                "total_episodes": 2,
                "total_frames": 4,
                "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
                "video_path": (
                    "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4"
                ),
                "features": {
                    "observation.state": {"dtype": "float32", "shape": [1]},
                    "action": {"dtype": "float32", "shape": [1]},
                    "observation.images.top_head": {
                        "dtype": "video",
                        "shape": [16, 32, 3],
                        "video_info": {
                            "video.codec": declared_codec,
                            "video.is_depth_map": False,
                            "video.fps": 2.0,
                        },
                    },
                },
            }
        )
    )
    (root / "meta/tasks.jsonl").write_text('{"task_index": 0, "task": "测试"}\n')
    (root / "meta/episodes.jsonl").write_text(
        '{"episode_index": 0, "length": 2}\n{"episode_index": 1, "length": 2}\n'
    )
    (root / "meta/episodes_stats.jsonl").write_text(
        '{"episode_index": 0, "stats": {}}\n{"episode_index": 1, "stats": {}}\n'
    )
    (root / "meta/cleaning_provenance.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "episodes": [
                    {
                        "source_episode_index": 0,
                        "output_episode_index": 0,
                        "delete_ranges": [[0, 9]],
                    },
                    {"source_episode_index": 1, "output_episode_index": 1, "delete_ranges": []},
                ],
            }
        )
    )
    return root


@pytest.mark.parametrize("declared, native", [("libdav1d", "av1"), ("hevc", "hevc")])
def test_g2_cleaned_trimmed_episode_allows_h264_while_untrimmed_stays_strict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    declared: str,
    native: str,
) -> None:
    """验证契约：G2 清洗裁剪集允许 h264 重编码，同子集未裁集仍严格核对原编码。"""
    root = _v21_cleaned_product(tmp_path / f"out_{native}", declared)
    codecs_by_name = {"episode_000000.mp4": "h264", "episode_000001.mp4": native}

    def run(argv: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        name = Path(argv[-1]).name
        payload = {
            "streams": [
                {"codec_name": codecs_by_name[name], "width": 32, "height": 16, "duration": "1.0"}
            ],
            "format": {"duration": "1.0"},
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)
    scratch_pass = tmp_path / f"scratch_pass_{native}"
    scratch_fail = tmp_path / f"scratch_fail_{native}"
    scratch_pass.mkdir()
    scratch_fail.mkdir()
    passed = check(root, "v2.1", scratch_pass)
    assert [layer.result for layer in passed.layers] == ["通过"] * 4

    # 未裁集 ep 1 若编码失配仍必须被视频层拒绝。
    codecs_by_name["episode_000001.mp4"] = "h264"
    rejected = check(root, "v2.1", scratch_fail)
    assert [layer.result for layer in rejected.layers] == ["通过", "通过", "不通过", "未检查"]


def _v21_source_subset(root: Path, declared_codec: str, episode_indices: tuple[int, ...]) -> Path:
    """构造最小冻结源 v2.1 子集，验证未裁视频按源集号映射核对上游固有编码。"""
    (root / "meta").mkdir(parents=True)
    vdir = root / "videos/chunk-000/observation.images.top_head"
    vdir.mkdir(parents=True)
    for idx in episode_indices:
        (vdir / f"episode_{idx:06d}.mp4").write_bytes(b"source-mp4-fixture")
    (root / "meta/info.json").write_text(
        json.dumps(
            {
                "codebase_version": "v2.1",
                "robot_type": "g2a",
                "fps": 2,
                "chunks_size": 1000,
                "total_episodes": len(episode_indices),
                "total_frames": len(episode_indices) * 2,
                "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
                "video_path": (
                    "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4"
                ),
                "features": {
                    "observation.state": {"dtype": "float32", "shape": [1]},
                    "action": {"dtype": "float32", "shape": [1]},
                    "observation.images.top_head": {
                        "dtype": "video",
                        "shape": [16, 32, 3],
                        "video_info": {
                            "video.codec": declared_codec,
                            "video.is_depth_map": False,
                            "video.fps": 2.0,
                        },
                    },
                },
            }
        )
    )
    return root


def test_g2_untrimmed_episode_matching_frozen_source_codec_warns_and_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证契约：G2 上游子集固有混编（如 libdav1d 声明下未裁原集为 hevc）经冻结源证实后警告放行。"""
    out = _v21_cleaned_product(tmp_path / "out", "libdav1d")
    # 故意让未裁集源集号 5 != 输出集号 1，验证按 cleaning_provenance.json 映射源视频而非复用输出编号。
    (out / "meta/cleaning_provenance.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "episodes": [
                    {
                        "source_episode_index": 2,
                        "output_episode_index": 0,
                        "delete_ranges": [[0, 9]],
                    },
                    {
                        "source_episode_index": 5,
                        "output_episode_index": 1,
                        "delete_ranges": [],
                    },
                ],
            }
        )
    )
    src = _v21_source_subset(tmp_path / "src", "libdav1d", (2, 5))
    codecs_by_path = {
        str(out / "videos/chunk-000/observation.images.top_head/episode_000000.mp4"): "h264",
        str(out / "videos/chunk-000/observation.images.top_head/episode_000001.mp4"): "hevc",
        str(src / "videos/chunk-000/observation.images.top_head/episode_000005.mp4"): "hevc",
    }

    def run(argv: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        target = argv[-1]
        payload = {
            "streams": [
                {"codec_name": codecs_by_path[target], "width": 32, "height": 16, "duration": "1.0"}
            ],
            "format": {"duration": "1.0"},
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)
    scratch_warn = tmp_path / "scratch_warn"
    scratch_warn.mkdir()
    report = check(out, "v2.1", scratch_warn, source_root=src)
    assert report.result == "有警告"
    assert [layer.result for layer in report.layers] == ["通过", "通过", "有警告", "通过"]
    assert "冻结源一致" in report.layers[2].diagnostics[0].actual
    assert "episode_000001.mp4" in report.layers[2].diagnostics[0].actual
    assert "hevc" in report.layers[2].diagnostics[0].actual

    # 若冻结源原本为 av1，但未裁输出被改写为 hevc，仍必须严格拒绝。
    codecs_by_path[str(src / "videos/chunk-000/observation.images.top_head/episode_000005.mp4")] = (
        "av1"
    )
    scratch_reject = tmp_path / "scratch_reject"
    scratch_reject.mkdir()
    rejected = check(out, "v2.1", scratch_reject, source_root=src)
    assert [layer.result for layer in rejected.layers] == ["通过", "通过", "不通过", "未检查"]


@pytest.mark.parametrize("width, duration", [(64, 1.0), (32, 2.0)])
def test_g2_untrimmed_source_matched_codec_still_enforces_size_and_duration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    width: int,
    duration: float,
) -> None:
    """验证契约：即使未裁视频编码与冻结源一致，分辨率或时长超差仍必须在视频层拒绝。"""
    out = _v21_cleaned_product(tmp_path / f"out_{width}_{duration}", "libdav1d")
    src = _v21_source_subset(tmp_path / f"src_{width}_{duration}", "libdav1d", (0, 1))
    codecs_by_path = {
        str(out / "videos/chunk-000/observation.images.top_head/episode_000000.mp4"): (
            "h264",
            32,
            1.0,
        ),
        str(out / "videos/chunk-000/observation.images.top_head/episode_000001.mp4"): (
            "hevc",
            width,
            duration,
        ),
        str(src / "videos/chunk-000/observation.images.top_head/episode_000001.mp4"): (
            "hevc",
            32,
            1.0,
        ),
    }

    def run(argv: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        codec, w, dur = codecs_by_path[argv[-1]]
        payload = {
            "streams": [{"codec_name": codec, "width": w, "height": 16, "duration": str(dur)}],
            "format": {"duration": str(dur)},
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)
    scratch = tmp_path / f"scratch_{width}_{duration}"
    scratch.mkdir()
    rejected = check(out, "v2.1", scratch, source_root=src)
    assert [layer.result for layer in rejected.layers] == ["通过", "通过", "不通过", "未检查"]


def test_check_output_subprocess_forwards_source_root_for_real_mp4(tmp_path: Path) -> None:
    """验证契约：check_output 子进程 CLI 正确透传 source_root，并在真实 ffprobe 上完成核对。"""
    from tests.conversion.conversion_ingest_support import product, version_two

    out = product(tmp_path / "out")
    version_two(out)
    # 真实夹具 MP4 为 h264；将 info.json 改为声明 libdav1d，模拟上游混编未裁集。
    info_path = out / "meta/info.json"
    info = json.loads(info_path.read_text())
    info["robot_type"] = "g2a"
    for feat in info["features"].values():
        if feat["dtype"] == "video":
            feat["info"]["video.codec"] = "libdav1d"
    info_path.write_text(json.dumps(info))
    episodes: list[dict[str, object]] = [
        {
            "source_episode_index": idx,
            "output_episode_index": idx,
            "delete_ranges": [],
        }
        for idx in range(info["total_episodes"])
    ]
    (out / "meta/cleaning_provenance.json").write_text(
        json.dumps({"schema_version": 1, "episodes": episodes})
    )

    # 未提供 source_root 时必须严格拒绝。
    without_source = check_output(out, "v2.1")
    assert [layer.result for layer in without_source.layers] == ["通过", "通过", "不通过", "未检查"]

    # 构造同编码的冻结源后，子进程透传 source_root 应产生视频层警告并通过四层检查。
    src = tmp_path / "src"
    (src / "meta").mkdir(parents=True)
    (src / "meta/info.json").write_text(info_path.read_text())
    for mp4 in out.glob("videos/chunk-*/*/*.mp4"):
        dest = src / mp4.relative_to(out)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(mp4.read_bytes())

    with_source = check_output(out, "v2.1", source_root=src)
    assert with_source.result == "有警告"
    assert [layer.result for layer in with_source.layers] == ["通过", "通过", "有警告", "通过"]
    assert "冻结源一致" in with_source.layers[2].diagnostics[0].actual
