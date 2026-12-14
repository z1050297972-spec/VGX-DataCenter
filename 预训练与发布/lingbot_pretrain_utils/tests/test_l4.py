"""Regression tests for unified L4 norm-stats (FP64) & real-pipeline smoke-test / verify-group."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import numpy as np
import pytest
import yaml

TOOL_DIR = Path(__file__).resolve().parent.parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

try:
    import pyarrow as pa
    import pyarrow.parquet as pq
    import torch

    import compute_norm_stats as cns
    import dataset_seal as ds_seal
    import smoke_test as st_mod
    import verify_lingbot_group as vg_mod

    _HAS_L4_DEPS = True
except ImportError:  # pragma: no cover - when run outside lingbotvla env
    pa = None  # type: ignore[assignment]
    pq = None  # type: ignore[assignment]
    torch = None  # type: ignore[assignment]
    cns = None  # type: ignore[assignment]
    ds_seal = None  # type: ignore[assignment]
    st_mod = None  # type: ignore[assignment]
    vg_mod = None  # type: ignore[assignment]
    _HAS_L4_DEPS = False

pytestmark = pytest.mark.skipif(
    not _HAS_L4_DEPS,
    reason="L4 tests require lingbotvla Python environment (torch + pyarrow + lerobot)",
)

REPO_ROOT = "/home/shawn/桌面/lingbot-vla-v2"
BIN_CLI = TOOL_DIR / "bin/lingbot_pretrain_utils"


def _write_h264_mp4(mp4_path: Path, num_frames: int, fps: int = 10, width: int = 64, height: int = 64) -> None:
    import av

    mp4_path.parent.mkdir(parents=True, exist_ok=True)
    container = av.open(str(mp4_path), mode="w")
    try:
        stream = container.add_stream("libx264", rate=fps)
        stream.width = width
        stream.height = height
        stream.pix_fmt = "yuv420p"
        stream.options = {"g": "1", "bf": "0", "preset": "ultrafast"}
        for i in range(num_frames):
            img = np.full((height, width, 3), 80 + (i * 11) % 140, dtype=np.uint8)
            img[:, :, 1] = 120
            img[:, :, 2] = 180
            frame = av.VideoFrame.from_ndarray(img, format="rgb24")
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    finally:
        container.close()


def _write_parquet_shards(
    ds_root: Path,
    *,
    states_list: list[np.ndarray],
    actions_list: list[np.ndarray],
    episodes_list: list[np.ndarray],
    frames_list: list[np.ndarray],
    fps: int = 10,
    tasks: list[str] | None = None,
    camera_keys: list[str] | None = None,
    write_videos: bool = False,
) -> Path:
    """Create a LeRobot v3.0 dataset with one or more data parquet shards (optionally with real MP4s)."""
    ds_root.mkdir(parents=True, exist_ok=True)
    (ds_root / "meta/episodes/chunk-000").mkdir(parents=True, exist_ok=True)
    (ds_root / "data/chunk-000").mkdir(parents=True, exist_ok=True)

    tasks = tasks or ["pick up the red block"]
    camera_keys = camera_keys or []

    all_ep = np.concatenate(episodes_list)
    all_fi = np.concatenate(frames_list)
    total_frames = int(len(all_ep))
    state_dim = int(states_list[0].shape[1])
    action_dim = int(actions_list[0].shape[1])

    global_idx = 0
    for shard_i, (st, ac, ep, fi) in enumerate(zip(states_list, actions_list, episodes_list, frames_list)):
        n = len(ep)
        idx_arr = np.arange(global_idx, global_idx + n, dtype=np.int64)
        global_idx += n
        ts_arr = (fi.astype(np.float32)) / float(fps)
        task_idx_arr = np.zeros(n, dtype=np.int64)
        tbl = pa.table({
            "observation.state": pa.FixedSizeListArray.from_arrays(
                pa.array(st.astype(np.float32).reshape(-1), type=pa.float32()), state_dim
            ),
            "action": pa.FixedSizeListArray.from_arrays(
                pa.array(ac.astype(np.float32).reshape(-1), type=pa.float32()), action_dim
            ),
            "timestamp": pa.array(ts_arr, type=pa.float32()),
            "frame_index": pa.array(fi.astype(np.int64), type=pa.int64()),
            "episode_index": pa.array(ep.astype(np.int64), type=pa.int64()),
            "index": pa.array(idx_arr, type=pa.int64()),
            "task_index": pa.array(task_idx_arr, type=pa.int64()),
        })
        pq.write_table(tbl, ds_root / f"data/chunk-000/file-{shard_i:03d}.parquet", compression="NONE")

    # Compute contiguous episode ranges
    change = np.flatnonzero(all_ep[1:] != all_ep[:-1]) + 1
    starts = np.concatenate(([0], change))
    ends = np.concatenate((change, [total_frames]))
    total_episodes = int(len(starts))

    ep_cols: dict[str, list] = {
        "episode_index": [],
        "data/chunk_index": [],
        "data/file_index": [],
        "dataset_from_index": [],
        "dataset_to_index": [],
        "tasks": [],
        "length": [],
        "meta/episodes/chunk_index": [],
        "meta/episodes/file_index": [],
    }
    for ck in camera_keys:
        ep_cols[f"videos/{ck}/chunk_index"] = []
        ep_cols[f"videos/{ck}/file_index"] = []
        ep_cols[f"videos/{ck}/from_timestamp"] = []
        ep_cols[f"videos/{ck}/to_timestamp"] = []

    t_cursor = 0.0
    for ep_pos, (s_i, e_i) in enumerate(zip(starts.tolist(), ends.tolist())):
        ep_len = e_i - s_i
        ep_id = int(all_ep[s_i])
        ep_cols["episode_index"].append(ep_id)
        ep_cols["data/chunk_index"].append(0)
        ep_cols["data/file_index"].append(0)
        ep_cols["dataset_from_index"].append(s_i)
        ep_cols["dataset_to_index"].append(e_i)
        ep_cols["tasks"].append([tasks[ep_pos % len(tasks)]])
        ep_cols["length"].append(ep_len)
        ep_cols["meta/episodes/chunk_index"].append(0)
        ep_cols["meta/episodes/file_index"].append(0)
        for ck in camera_keys:
            ep_cols[f"videos/{ck}/chunk_index"].append(0)
            ep_cols[f"videos/{ck}/file_index"].append(0)
            ep_cols[f"videos/{ck}/from_timestamp"].append(t_cursor)
            ep_cols[f"videos/{ck}/to_timestamp"].append(t_cursor + ep_len / float(fps))
        t_cursor += ep_len / float(fps)

    pq.write_table(pa.table(ep_cols), ds_root / "meta/episodes/chunk-000/file-000.parquet", compression="NONE")

    # tasks.parquet matching LeRobot v3 (pandas index='task', column='task_index')
    import pandas as pd

    tasks_df = pd.DataFrame({"task_index": list(range(len(tasks)))}, index=pd.Index(tasks, name="task"))
    tasks_df.to_parquet(ds_root / "meta/tasks.parquet")

    if write_videos:
        for ck in camera_keys:
            _write_h264_mp4(ds_root / f"videos/{ck}/chunk-000/file-000.mp4", num_frames=total_frames, fps=fps)

    features: dict[str, dict] = {
        "observation.state": {
            "dtype": "float32",
            "shape": [state_dim],
            "names": [f"s{i}" for i in range(state_dim)],
            "fps": fps,
        },
        "action": {
            "dtype": "float32",
            "shape": [action_dim],
            "names": [f"a{i}" for i in range(action_dim)],
            "fps": fps,
        },
        "timestamp": {"dtype": "float32", "shape": [1], "names": None, "fps": fps},
        "frame_index": {"dtype": "int64", "shape": [1], "names": None, "fps": fps},
        "episode_index": {"dtype": "int64", "shape": [1], "names": None, "fps": fps},
        "index": {"dtype": "int64", "shape": [1], "names": None, "fps": fps},
        "task_index": {"dtype": "int64", "shape": [1], "names": None, "fps": fps},
    }
    for ck in camera_keys:
        features[ck] = {
            "dtype": "video",
            "shape": [64, 64, 3],
            "names": ["height", "width", "channels"],
            "info": {
                "video.fps": float(fps),
                "video.height": 64,
                "video.width": 64,
                "video.channels": 3,
                "video.codec": "h264",
                "video.pix_fmt": "yuv420p",
                "video.is_depth_map": False,
                "has_audio": False,
            },
        }

    info = {
        "codebase_version": "v3.0",
        "robot_type": "test_arm",
        "total_episodes": total_episodes,
        "total_frames": total_frames,
        "total_tasks": len(tasks),
        "chunks_size": 1000,
        "fps": fps,
        "splits": {"train": f"0:{total_episodes}"},
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
        "features": features,
    }
    (ds_root / "meta/info.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    return ds_root


def _make_synthetic_hf_tokenizer(out_dir: Path) -> Path:
    """Create a real, offline-loadable HuggingFace PreTrainedTokenizerFast with Qwen3 chat template."""
    from tokenizers import Tokenizer, models, pre_tokenizers
    from transformers import PreTrainedTokenizerFast

    vocab: dict[str, int] = {
        "<pad>": 0,
        "<unk>": 1,
        "<|im_start|>": 2,
        "<|im_end|>": 3,
        "user": 4,
        "\n": 5,
    }
    words = [
        "pick", "up", "the", "red", "blue", "green", "block", "cup", "table", "place",
        "on", "tray", "carefully", "then", "move", "arm", "back", "home", "ultra",
        "long", "sequence", "token", "final", "subset", "task", "alpha", "beta",
    ]
    for w in words:
        if w not in vocab:
            vocab[w] = len(vocab)
    for i in range(64):
        vocab[f"w{i}"] = len(vocab)

    tok_backend = Tokenizer(models.WordLevel(vocab=vocab, unk_token="<unk>"))
    tok_backend.pre_tokenizer = pre_tokenizers.Whitespace()
    hf_tok = PreTrainedTokenizerFast(
        tokenizer_object=tok_backend,
        unk_token="<unk>",
        pad_token="<pad>",
        additional_special_tokens=["<|im_start|>", "<|im_end|>"],
    )
    hf_tok.chat_template = (
        "{% for message in messages %}<|im_start|>{{ message['role'] }}\n"
        "{{ message['content'] }}<|im_end|>\n{% endfor %}"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    hf_tok.save_pretrained(str(out_dir))
    return out_dir


def _make_minimal_pretrain_yaml(path: Path, pretrain_root: Path, tok_max_len: int = 24) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    cfg = {
        "model": {
            "model_path": "/nonexistent/placeholder/model",
            "tokenizer_path": "/nonexistent/placeholder/tokenizer",
        },
        "data": {
            "datasets_type": "vla",
            "data_name": "multi",
            "train_path": str(pretrain_root / "manifests/pretrain_all.txt"),
            "robot_config_root": str(pretrain_root / "robot_configs"),
            "joints": [
                {"arm.position": 6},
                {"effector.position": 2},
            ],
            "cameras": ["camera_top", "camera_wrist_left"],
            "norm_type": [
                {"arm.position": "meanstd"},
                {"effector.position": "meanstd"},
            ],
            "num_workers": 0,
            "use_future_image": True,
        },
        "train": {
            "output_dir": "/nonexistent/placeholder/output",
            "tokenizer_max_length": tok_max_len,
            "action_dim": 12,
            "max_action_dim": 12,
            "max_state_dim": 12,
        },
    }
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return path


def _make_robot_config_yaml(
    path: Path,
    norm_stats_path: Path,
    *,
    arm_dim: int = 4,
    subtract_state: bool = True,
    relative_type: str = "linear",
    cameras: list[tuple[str, str]] | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    action_entry: dict = {
        "origin_keys": [{"action": {"start": 0, "end": arm_dim}}],
        "subtract_state": subtract_state,
    }
    if subtract_state:
        action_entry["relative_type"] = relative_type
    cfg: dict = {
        "states": [
            {
                "observation.state.arm.position": {
                    "origin_keys": [{"observation.state": {"start": 0, "end": arm_dim}}]
                }
            }
        ],
        "actions": [{"action.arm.position": action_entry}],
        "norm_stats": str(norm_stats_path),
    }
    if cameras:
        cfg["images"] = [{tgt: {"origin_keys": orig}} for tgt, orig in cameras]
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. FP64 norm-stats regression tests
# ---------------------------------------------------------------------------


def test_fp64_cross_shard_constant_dim_single_frame_drop_and_numpy_benchmark(tmp_path: Path) -> None:
    """Cross-shard FP64 stats match NumPy FP64, constant dim has exact std==0.0,
    and single-frame 0.33->0.0 drop triggers extreme z-score (>500) with exact coordinates.
    """
    pretrain_root = tmp_path / "pretrain"
    ds_dir = pretrain_root / "datasets/synth/sub_spike"

    # Build 2 episodes totaling 260,000 frames split across 2 parquet shards (ep 1 crosses shard boundary!)
    # ep 0: 130,000 frames (frames 0..129999)
    # ep 1: 130,000 frames (frames 0..129999), split at shard boundary 150,000 (20k in shard 0, 110k in shard 1)
    n_ep0 = 130_000
    n_ep1 = 130_000
    total_n = n_ep0 + n_ep1
    split_at = 150_000  # crosses inside episode 1!

    rng = np.random.default_rng(12345)
    t_idx = np.arange(total_n, dtype=np.float64)

    state = np.empty((total_n, 4), dtype=np.float32)
    # dim 0: smooth varying values
    state[:, 0] = (0.5 * np.sin(t_idx * 0.001) + rng.normal(0.0, 0.05, size=total_n)).astype(np.float32)
    # dim 1: STRICT constant non-power-of-two value across all 260k frames & 2 shards
    state[:, 1] = np.float32(0.33)
    # dim 2: single-frame drop-to-zero 0.33 -> 0.0 inside episode 1, frame 42_123 (in shard 1!)
    state[:, 2] = np.float32(0.33)
    drop_ep = 1
    drop_frame = 42_123
    drop_global = n_ep0 + drop_frame
    state[drop_global, 2] = np.float32(0.0)
    # dim 3: high-offset, tiny-variance dim (where legacy float32 E[x^2]-E[x]^2 catastrophically fails!)
    state[:, 3] = (10000.0 + 0.002 * np.cos(t_idx * 0.01)).astype(np.float32)

    action = state.copy()
    action[:, 0] = (state[:, 0] + np.float32(0.1)).astype(np.float32)

    ep_ids = np.concatenate([np.zeros(n_ep0, dtype=np.int64), np.ones(n_ep1, dtype=np.int64)])
    frame_ids = np.concatenate([np.arange(n_ep0, dtype=np.int64), np.arange(n_ep1, dtype=np.int64)])

    _write_parquet_shards(
        ds_dir,
        states_list=[state[:split_at], state[split_at:]],
        actions_list=[action[:split_at], action[split_at:]],
        episodes_list=[ep_ids[:split_at], ep_ids[split_at:]],
        frames_list=[frame_ids[:split_at], frame_ids[split_at:]],
    )
    sealed = ds_seal.write_dataset_seal(ds_dir)

    cfg_root = pretrain_root / "robot_configs"
    out_json = pretrain_root / "norm_stats/synth_arm.json"
    _make_robot_config_yaml(
        cfg_root / "synth_arm.yaml",
        out_json,
        arm_dim=4,
        subtract_state=False,
    )

    chunk_size = 4
    res = cns.compute_one_robot(
        robot_name="synth_arm",
        ds_paths=[ds_dir],
        robot_config_root=cfg_root,
        out_path=out_json,
        repo_root=REPO_ROOT,
        device_str="cpu",
        chunk_size=chunk_size,
        ratio=1.0,
        seed=42,
        io_workers=2,
        base_dir=pretrain_root,
        require_seal=True,
        extreme_z_threshold=500.0,
    )

    payload = json.loads(out_json.read_text(encoding="utf-8"))
    st_stats = payload["norm_stats"]["observation.state.arm.position"]
    ac_stats = payload["norm_stats"]["action.arm.position"]

    # Independent NumPy FP64 population benchmark for state
    state_f64 = state.astype(np.float64)
    np_mean = state_f64.mean(axis=0)
    np_std = state_f64.std(axis=0, ddof=0)
    np_min = state_f64.min(axis=0)
    np_max = state_f64.max(axis=0)

    np.testing.assert_allclose(st_stats["mean"], np_mean, rtol=1e-9, atol=1e-9)
    np.testing.assert_allclose(st_stats["std"], np_std, rtol=1e-7, atol=1e-9)
    np.testing.assert_allclose(st_stats["min"], np_min, rtol=0, atol=0)
    np.testing.assert_allclose(st_stats["max"], np_max, rtol=0, atol=0)

    # Constant dim 1 MUST have exact std == 0.0
    assert st_stats["std"][1] == 0.0
    assert ac_stats["std"][1] == 0.0
    assert st_stats["min"][1] == st_stats["max"][1]

    # Single-frame drop-to-zero (0.33 -> 0.0) triggers extreme z-score > 500 with EXACT coordinates!
    state_extremes = [
        e for e in res["extreme_z_scores"] if e["feature"] == "observation.state.arm.position" and e["dim"] == 2
    ]
    assert len(state_extremes) == 1
    ext = state_extremes[0]
    assert ext["z_score"] > 500.0
    assert ext["side"] == "min"
    assert ext["subset"] == "datasets/synth/sub_spike"
    assert ext["episode_index"] == drop_ep
    assert ext["frame_index"] == drop_frame
    assert ext["dim"] == 2
    assert ext["value"] == 0.0

    # Provenance fields & action chunk count expansion
    prov = payload["provenance"]
    assert prov["inputs"] == [["datasets/synth/sub_spike", sealed["F"]]]
    assert prov["algo_version"] == cns.ALGO_VERSION
    assert prov["ratio"] == 1.0
    assert prov["seed"] == 42
    assert prov["chunk_size"] == chunk_size
    assert prov["total_frames"] == total_n
    assert prov["used_anchor_frames"] == total_n
    assert prov["feature_counts"]["observation.state.arm.position"] == total_n
    assert prov["feature_counts"]["action.arm.position"] == total_n * chunk_size
    assert payload["count"] == total_n

    # 100% compatible with lingbotvla.utils.normalize.deserialize_json
    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)
    import lingbotvla.utils.normalize as normalize

    loaded = normalize.deserialize_json(out_json.read_text(encoding="utf-8"))
    assert "observation.state.arm.position" in loaded
    assert "action.arm.position" in loaded

    # --fail-on-extreme-z raises ValueError naming exact coordinates
    with pytest.raises(ValueError, match=r"episode_index=1.*frame_index=42123.*dim=2"):
        cns.compute_one_robot(
            robot_name="synth_arm",
            ds_paths=[ds_dir],
            robot_config_root=cfg_root,
            out_path=out_json,
            repo_root=REPO_ROOT,
            device_str="cpu",
            chunk_size=chunk_size,
            ratio=1.0,
            seed=42,
            base_dir=pretrain_root,
            fail_on_extreme_z=True,
        )


def test_fp64_math_assertions_and_quaternion_relative(tmp_path: Path) -> None:
    """Hard assertions reject NaN/Inf, const dim with std!=0, and Popoviciu violations;
    quaternion_local relative transform matches lingbotvla relative_pose_quaternion + NumPy FP64.
    """
    # 1. Hard math assertion tests on validate_norm_stats_dict
    base_good = {
        "mean": [0.5, 1.0],
        "std": [0.1, 0.0],
        "min": [0.0, 1.0],
        "max": [1.0, 1.0],
        "q01": [0.01, 1.0],
        "q02": [0.02, 1.0],
        "q98": [0.98, 1.0],
        "q99": [0.99, 1.0],
    }
    cns.validate_norm_stats_dict({"f": base_good})

    # Constant dim with std != 0 -> hard fail
    bad_const = {**base_good, "std": [0.1, 1e-9]}
    with pytest.raises(ValueError, match="constant dims"):
        cns.validate_norm_stats_dict({"f": bad_const})

    # Popoviciu violation: std > (max - min) / 2 -> hard fail
    bad_pop = {**base_good, "std": [0.51, 0.0]}
    with pytest.raises(ValueError, match="Popoviciu"):
        cns.validate_norm_stats_dict({"f": bad_pop})

    # Non-finite value -> hard fail
    bad_nan = {**base_good, "mean": [float("nan"), 1.0]}
    with pytest.raises(ValueError, match="non-finite"):
        cns.validate_norm_stats_dict({"f": bad_nan})

    # Non-finite tensor fed into Float64RunningStats -> immediate hard fail
    acc = cns.Float64RunningStats(device=torch.device("cpu"), feature_name="test_feat")
    with pytest.raises(ValueError, match="Non-finite value"):
        acc.update_tensor(torch.tensor([[1.0, float("inf")], [2.0, 3.0]]))

    # 2. Quaternion relative pose transform test
    ds_dir = tmp_path / "datasets/quat_ds"
    n = 30
    rng = np.random.default_rng(7)
    xyz_s = rng.normal(0.0, 0.5, size=(n, 3)).astype(np.float32)
    q_s = rng.normal(0.0, 1.0, size=(n, 4)).astype(np.float32)
    q_s /= np.linalg.norm(q_s, axis=-1, keepdims=True)
    state = np.concatenate([xyz_s, q_s], axis=-1)

    xyz_a = (xyz_s + rng.normal(0.0, 0.05, size=(n, 3))).astype(np.float32)
    q_a = (q_s + rng.normal(0.0, 0.05, size=(n, 4))).astype(np.float32)
    q_a /= np.linalg.norm(q_a, axis=-1, keepdims=True)
    action = np.concatenate([xyz_a, q_a], axis=-1)

    _write_parquet_shards(
        ds_dir,
        states_list=[state],
        actions_list=[action],
        episodes_list=[np.zeros(n, dtype=np.int64)],
        frames_list=[np.arange(n, dtype=np.int64)],
    )
    ds_seal.write_dataset_seal(ds_dir)

    cfg_root = tmp_path / "robot_configs"
    cfg_root.mkdir()
    out_json = tmp_path / "norm_stats/quat_bot.json"
    (cfg_root / "quat_bot.yaml").write_text(
        yaml.safe_dump(
            {
                "states": [
                    {"observation.state.end.position": {"origin_keys": [{"observation.state": {"start": 0, "end": 7}}]}}
                ],
                "actions": [
                    {
                        "action.end.position": {
                            "origin_keys": [{"action": {"start": 0, "end": 7}}],
                            "subtract_state": True,
                            "relative_type": "quaternion_local",
                        }
                    }
                ],
                "norm_stats": str(out_json),
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    cns.compute_one_robot(
        robot_name="quat_bot",
        ds_paths=[ds_dir],
        robot_config_root=cfg_root,
        out_path=out_json,
        repo_root=REPO_ROOT,
        device_str="cpu",
        chunk_size=5,
        ratio=1.0,
        seed=42,
        base_dir=tmp_path,
    )
    got = json.loads(out_json.read_text(encoding="utf-8"))["norm_stats"]["action.end.position"]

    # Reference computation via lingbotvla relative_pose_quaternion + NumPy FP64
    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)
    from lingbotvla.data.vla_data.ee_pose_transform import relative_pose_quaternion

    ref_chunks = []
    s_t = torch.tensor(state, dtype=torch.float32)
    a_t = torch.tensor(action, dtype=torch.float32)
    for t in range(n):
        idx = [min(t + k, n - 1) for k in range(5)]
        rel = relative_pose_quaternion(a_t[idx], s_t[t].unsqueeze(0).expand(5, -1), relative_type="quaternion_local")
        ref_chunks.append(rel.numpy().astype(np.float64))
    ref_all = np.concatenate(ref_chunks, axis=0)
    np.testing.assert_allclose(got["mean"], ref_all.mean(axis=0), rtol=1e-6, atol=1e-6)
    np.testing.assert_allclose(got["std"], ref_all.std(axis=0, ddof=0), rtol=1e-6, atol=1e-6)


def test_provenance_skip_existing_invalidation_and_rdp_json_filters(tmp_path: Path) -> None:
    """--skip-existing skips only when provenance matches exactly; mutating source F invalidates it;
    RDP JSON manifest filtering (--pass-only/--only-ready/--exclude-stale) filters inputs accurately.
    """
    pretrain_root = tmp_path / "pretrain"
    ds_ok = pretrain_root / "datasets/grp/sub_ok"
    ds_warn = pretrain_root / "datasets/grp/sub_warn"
    ds_stale = pretrain_root / "datasets/grp/sub_stale"
    ds_not_ready = pretrain_root / "datasets/grp/sub_not_ready"

    for ds_p, base_val in [(ds_ok, 1.0), (ds_warn, 50.0), (ds_stale, 100.0), (ds_not_ready, 200.0)]:
        arr = np.full((20, 4), base_val, dtype=np.float32)
        arr[0, 0] = base_val + 1.0
        _write_parquet_shards(
            ds_p,
            states_list=[arr],
            actions_list=[arr],
            episodes_list=[np.zeros(20, dtype=np.int64)],
            frames_list=[np.arange(20, dtype=np.int64)],
        )
        ds_seal.write_dataset_seal(ds_p)

    cfg_root = pretrain_root / "robot_configs"
    out_json = pretrain_root / "norm_stats/bot_a.json"
    _make_robot_config_yaml(cfg_root / "bot_a.yaml", out_json, arm_dim=4, subtract_state=False)

    # Build RDP PassedManifestExport JSON
    rdp_json = tmp_path / "rdp_export.json"
    rdp_json.write_text(
        json.dumps({
            "schema_version": "1.0",
            "datasets": [
                {
                    "dataset_id": "ds_ready_fresh",
                    "pipeline_decision": "ready",
                    "freshness": "fresh",
                    "passed_subsets": [
                        {"subset_path": str(ds_ok), "subset_rel_path": "datasets/grp/sub_ok", "verdict": "pass"},
                        {"subset_path": str(ds_warn), "subset_rel_path": "datasets/grp/sub_warn", "verdict": "warn"},
                    ],
                },
                {
                    "dataset_id": "ds_ready_stale",
                    "pipeline_decision": "ready",
                    "freshness": "stale_data",
                    "passed_subsets": [
                        {"subset_path": str(ds_stale), "subset_rel_path": "datasets/grp/sub_stale", "verdict": "pass"},
                    ],
                },
                {
                    "dataset_id": "ds_pending",
                    "pipeline_decision": "pending_review",
                    "freshness": "fresh",
                    "passed_subsets": [
                        {
                            "subset_path": str(ds_not_ready),
                            "subset_rel_path": "datasets/grp/sub_not_ready",
                            "verdict": "pass",
                        },
                    ],
                },
            ],
        }),
        encoding="utf-8",
    )

    # 1. Run via CLI with RDP JSON + --pass-only --only-ready --exclude-stale -> ONLY ds_ok included!
    env = {**os.environ, "CUDA_VISIBLE_DEVICES": "", "TMPDIR": "/var/tmp"}
    subprocess.run(
        [
            str(BIN_CLI),
            "norm-stats",
            "--robot-name",
            "bot_a",
            "--manifest",
            str(rdp_json),
            "--robot-config-root",
            str(cfg_root),
            "--norm-path",
            str(out_json),
            "--base-dir",
            str(pretrain_root),
            "--device",
            "cpu",
            "--chunk-size",
            "4",
            "--pass-only",
            "--only-ready",
            "--exclude-stale",
            "--require-seal",
        ],
        check=True,
        env=env,
    )
    p1 = json.loads(out_json.read_text(encoding="utf-8"))
    f_before = ds_seal.read_seal_header(ds_ok)["F"]
    assert p1["provenance"]["inputs"] == [["datasets/grp/sub_ok", f_before]]
    assert p1["count"] == 20
    assert abs(p1["norm_stats"]["observation.state.arm.position"]["mean"][1] - 1.0) < 1e-6

    # 2. Second run with --skip-existing -> MUST skip without rewriting
    r_skip = cns.compute_one_robot(
        robot_name="bot_a",
        ds_paths=[ds_ok],
        robot_config_root=cfg_root,
        out_path=out_json,
        repo_root=REPO_ROOT,
        device_str="cpu",
        chunk_size=4,
        ratio=1.0,
        seed=42,
        base_dir=pretrain_root,
        skip_existing=True,
    )
    assert r_skip["skipped"] is True

    # 3. Mutate ds_ok data and re-seal (changes F!) -> --skip-existing MUST recompute!
    arr2 = np.full((20, 4), 3.0, dtype=np.float32)
    arr2[0, 0] = 4.0
    _write_parquet_shards(
        ds_ok,
        states_list=[arr2],
        actions_list=[arr2],
        episodes_list=[np.zeros(20, dtype=np.int64)],
        frames_list=[np.arange(20, dtype=np.int64)],
    )
    sealed_after = ds_seal.write_dataset_seal(ds_ok)
    assert sealed_after["F"] != f_before

    r_recomp = cns.compute_one_robot(
        robot_name="bot_a",
        ds_paths=[ds_ok],
        robot_config_root=cfg_root,
        out_path=out_json,
        repo_root=REPO_ROOT,
        device_str="cpu",
        chunk_size=4,
        ratio=1.0,
        seed=42,
        base_dir=pretrain_root,
        skip_existing=True,
    )
    assert r_recomp["skipped"] is False
    p2 = json.loads(out_json.read_text(encoding="utf-8"))
    assert p2["provenance"]["inputs"] == [["datasets/grp/sub_ok", sealed_after["F"]]]
    assert abs(p2["norm_stats"]["observation.state.arm.position"]["mean"][1] - 3.0) < 1e-6

    # 3b. Changing ratio or seed MUST also invalidate --skip-existing
    r_ratio = cns.compute_one_robot(
        robot_name="bot_a",
        ds_paths=[ds_ok],
        robot_config_root=cfg_root,
        out_path=out_json,
        repo_root=REPO_ROOT,
        device_str="cpu",
        chunk_size=4,
        ratio=0.5,
        seed=42,
        base_dir=pretrain_root,
        skip_existing=True,
    )
    assert r_ratio["skipped"] is False
    assert r_ratio["provenance"]["ratio"] == 0.5

    r_seed = cns.compute_one_robot(
        robot_name="bot_a",
        ds_paths=[ds_ok],
        robot_config_root=cfg_root,
        out_path=out_json,
        repo_root=REPO_ROOT,
        device_str="cpu",
        chunk_size=4,
        ratio=0.5,
        seed=99,
        base_dir=pretrain_root,
        skip_existing=True,
    )
    assert r_seed["skipped"] is False
    assert r_seed["provenance"]["seed"] == 99

    # 3c. --all batch mode on .txt manifest with --skip-existing
    txt_m = pretrain_root / "manifests/pretrain_all.txt"
    txt_m.parent.mkdir(parents=True, exist_ok=True)
    txt_m.write_text(f"bot_a {ds_ok}\n", encoding="utf-8")
    assert cns.main([
        "--all",
        "--manifest", str(txt_m),
        "--robot-config-root", str(cfg_root),
        "--out-dir", str(pretrain_root / "norm_stats"),
        "--devices", "cpu",
        "--workers", "1",
        "--chunk-size", "4",
        "--ratio", "1.0",
        "--skip-existing",
    ]) == 0

    # 4. Unsealed dataset: --require-seal fails; ordinary mode writes "unsealed" and does NOT skip
    (ds_ok / ds_seal.SEAL_FILENAME).unlink()
    with pytest.raises(ds_seal.SealError, match="Missing required"):
        cns.compute_one_robot(
            robot_name="bot_a",
            ds_paths=[ds_ok],
            robot_config_root=cfg_root,
            out_path=out_json,
            repo_root=REPO_ROOT,
            device_str="cpu",
            chunk_size=4,
            base_dir=pretrain_root,
            require_seal=True,
        )
    r_unsealed = cns.compute_one_robot(
        robot_name="bot_a",
        ds_paths=[ds_ok],
        robot_config_root=cfg_root,
        out_path=out_json,
        repo_root=REPO_ROOT,
        device_str="cpu",
        chunk_size=4,
        base_dir=pretrain_root,
        skip_existing=True,
    )
    assert r_unsealed["skipped"] is False
    assert r_unsealed["provenance"]["inputs"] == [["datasets/grp/sub_ok", "unsealed"]]


# ---------------------------------------------------------------------------
# 2. Anti-false-green smoke-test & unified verify-group real-pipeline tests
# ---------------------------------------------------------------------------


def _build_l4_fixture(tmp_path: Path) -> dict[str, Path]:
    """Build a complete self-contained pretrain root with real H.264 MP4s, FP64 norm_stats,
    4 subsets (long task ONLY in the final subset!), and a real synthetic HF tokenizer.
    """
    pretrain_root = tmp_path / "pretrain_root"
    cfg_root = pretrain_root / "robot_configs"
    norm_dir = pretrain_root / "norm_stats"
    manifests_dir = pretrain_root / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)

    tok_dir = _make_synthetic_hf_tokenizer(tmp_path / "hf_tok")
    # tokenizer_max_length=16 so normal short tasks fit, while ultra-long task in last subset exceeds 16!
    _make_minimal_pretrain_yaml(pretrain_root / "train_configs/pretrain.yaml", pretrain_root, tok_max_len=16)

    # Robot A (1 camera: camera_top) with 4 subsets -> representative sampling skips middle subsets,
    # while task truncation audit MUST scan ALL 4 subsets and catch the ultra-long task in sub_3 (last subset)!
    long_task = " ".join(["pick", "up", "the", "red", "block", "ultra", "long", "sequence"] + [f"w{i}" for i in range(25)])
    robot_a_subsets = []
    for idx, task_text in enumerate([
        "pick up the red block",
        "pick up the red block",  # duplicate task to test deduplication
        "place cup on table",
        long_task,  # ONLY in the final subset!
    ]):
        ds_p = pretrain_root / f"datasets/bot_a/sub_{idx}"
        n = 12
        rng = np.random.default_rng(100 + idx)
        st = rng.normal(0.0, 0.2, size=(n, 4)).astype(np.float32)
        ac = (st + 0.05).astype(np.float32)
        _write_parquet_shards(
            ds_p,
            states_list=[st],
            actions_list=[ac],
            episodes_list=[np.array([0] * 6 + [1] * 6, dtype=np.int64)],
            frames_list=[np.array(list(range(6)) + list(range(6)), dtype=np.int64)],
            fps=10,
            tasks=[task_text],
            camera_keys=["observation.images.cam_high"],
            write_videos=True,
        )
        ds_seal.write_dataset_seal(ds_p)
        robot_a_subsets.append(ds_p)

    # Robot B (2 cameras: camera_top + camera_wrist_left) to exercise heterogeneous cross-robot collation
    ds_b = pretrain_root / "datasets/bot_b/sub_0"
    n_b = 12
    rng_b = np.random.default_rng(200)
    st_b = rng_b.normal(0.1, 0.3, size=(n_b, 4)).astype(np.float32)
    ac_b = (st_b - 0.02).astype(np.float32)
    _write_parquet_shards(
        ds_b,
        states_list=[st_b],
        actions_list=[ac_b],
        episodes_list=[np.array([0] * 6 + [1] * 6, dtype=np.int64)],
        frames_list=[np.array(list(range(6)) + list(range(6)), dtype=np.int64)],
        fps=10,
        tasks=["move arm back home"],
        camera_keys=["observation.images.cam_high", "observation.images.cam_left"],
        write_videos=True,
    )
    ds_seal.write_dataset_seal(ds_b)

    _make_robot_config_yaml(
        cfg_root / "bot_a.yaml",
        norm_dir / "bot_a.json",
        arm_dim=4,
        subtract_state=True,
        relative_type="linear",
        cameras=[("observation.images.camera_top", "observation.images.cam_high")],
    )
    _make_robot_config_yaml(
        cfg_root / "bot_b.yaml",
        norm_dir / "bot_b.json",
        arm_dim=4,
        subtract_state=False,
        cameras=[
            ("observation.images.camera_top", "observation.images.cam_high"),
            ("observation.images.camera_wrist_left", "observation.images.cam_left"),
        ],
    )

    # Compute real FP64 norm_stats JSONs
    cns.compute_one_robot(
        robot_name="bot_a",
        ds_paths=robot_a_subsets,
        robot_config_root=cfg_root,
        out_path=norm_dir / "bot_a.json",
        repo_root=REPO_ROOT,
        device_str="cpu",
        chunk_size=4,
        base_dir=pretrain_root,
    )
    cns.compute_one_robot(
        robot_name="bot_b",
        ds_paths=[ds_b],
        robot_config_root=cfg_root,
        out_path=norm_dir / "bot_b.json",
        repo_root=REPO_ROOT,
        device_str="cpu",
        chunk_size=4,
        base_dir=pretrain_root,
    )

    manifest_txt = manifests_dir / "pretrain_all.txt"
    lines = [f"bot_a {p}" for p in robot_a_subsets] + [f"bot_b {ds_b}"]
    manifest_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return {
        "pretrain_root": pretrain_root,
        "manifest_txt": manifest_txt,
        "tok_dir": tok_dir,
        "last_subset": robot_a_subsets[-1],
        "long_task": long_task,
    }


def test_smoke_test_anti_false_green_and_full_task_truncation_report(tmp_path: Path) -> None:
    """Verify anti-false-green gates (empty manifest, empty robot-filter, skipped collator,
    missing real tokenizer) ALL exit non-zero; real tokenizer succeeds with release_ready=true
    and catches the ultra-long task in the final subset; dummy tokenizer marks release_ready=false.
    """
    fx = _build_l4_fixture(tmp_path)
    pretrain_root = fx["pretrain_root"]
    manifest_txt = fx["manifest_txt"]
    tok_dir = fx["tok_dir"]
    cache_dir = tmp_path / "ephemeral_cache"

    # 1) Empty manifest -> non-zero exit
    empty_manifest = tmp_path / "empty.txt"
    empty_manifest.write_text("# only comment\n\n", encoding="utf-8")
    rc_empty = st_mod.main([
        "--pretrain-root", str(pretrain_root),
        "--manifest", str(empty_manifest),
        "--tokenizer-path", str(tok_dir),
        "--chunk-size", "4",
        "--cache-dir", str(cache_dir),
    ])
    assert rc_empty != 0

    # 2) Non-matching --robot-filter -> non-zero exit
    rc_nomatch = st_mod.main([
        "--pretrain-root", str(pretrain_root),
        "--manifest", str(manifest_txt),
        "--robot-filter", "nonexistent_robot",
        "--tokenizer-path", str(tok_dir),
        "--chunk-size", "4",
        "--cache-dir", str(cache_dir),
    ])
    assert rc_nomatch != 0

    # 2b) Empty string --robot-filter -> non-zero exit
    rc_empty_filter = st_mod.main([
        "--pretrain-root", str(pretrain_root),
        "--manifest", str(manifest_txt),
        "--robot-filter", "   ",
        "--tokenizer-path", str(tok_dir),
        "--chunk-size", "4",
        "--cache-dir", str(cache_dir),
    ])
    assert rc_empty_filter != 0

    # 3) Missing real tokenizer/processor (default release mode) -> non-zero exit
    rc_notok = st_mod.main([
        "--pretrain-root", str(pretrain_root),
        "--manifest", str(manifest_txt),
        "--chunk-size", "4",
        "--cache-dir", str(cache_dir),
    ])
    assert rc_notok != 0

    # 4) Skipped collator -> non-zero exit
    rc_nocoll = st_mod.main([
        "--pretrain-root", str(pretrain_root),
        "--manifest", str(manifest_txt),
        "--tokenizer-path", str(tok_dir),
        "--chunk-size", "4",
        "--cache-dir", str(cache_dir),
        "--skip-collator",
    ])
    assert rc_nocoll != 0

    # 5) Explicit --allow-dummy-tokenizer -> passes ok=True, but MUST mark release_ready=False
    dummy_report_path = tmp_path / "dummy_report.json"
    rc_dummy = st_mod.main([
        "--pretrain-root", str(pretrain_root),
        "--manifest", str(manifest_txt),
        "--robot-filter", "bot_b",
        "--allow-dummy-tokenizer",
        "--chunk-size", "4",
        "--cache-dir", str(cache_dir),
        "--report-json", str(dummy_report_path),
    ])
    assert rc_dummy == 0
    dummy_rep = json.loads(dummy_report_path.read_text(encoding="utf-8"))
    assert dummy_rep["ok"] is True
    assert dummy_rep["release_ready"] is False
    assert dummy_rep["real_tokenizer"] is False
    assert dummy_rep["collator_executed"] is True

    # 6) Real synthetic HF tokenizer -> passes ok=True, release_ready=True, heterogeneous collation,
    #    AND full deduplicated task truncation report catches ultra-long task in LAST subset!
    real_report_path = tmp_path / "real_report.json"
    rc_real = st_mod.main([
        "--pretrain-root", str(pretrain_root),
        "--manifest", str(manifest_txt),
        "--tokenizer-path", str(tok_dir),
        "--strict-fp64-bounds",
        "--chunk-size", "4",
        "--cache-dir", str(cache_dir),
        "--report-json", str(real_report_path),
    ])
    assert rc_real == 0
    rep = json.loads(real_report_path.read_text(encoding="utf-8"))
    assert rep["ok"] is True
    assert rep["release_ready"] is True
    assert rep["real_tokenizer"] is True
    assert rep["collator_executed"] is True
    assert rep["collated_batch_size"] >= 2  # cross-robot 1-cam + 2-cam collation!

    tr = rep["task_truncation_report"]
    assert tr["total_datasets_scanned"] == 5  # ALL 4 bot_a + 1 bot_b subsets scanned
    assert tr["total_unique_tasks"] == 4  # deduplicated (duplicate in sub_0 & sub_1 collapsed)
    assert tr["tokenizer_max_length"] == 16
    assert tr["truncated_count"] == 1
    assert tr["max_token_length"] > 16
    trunc_item = tr["truncated_tasks"][0]
    assert trunc_item["task"] == fx["long_task"]
    assert str(fx["last_subset"]) in trunc_item["subsets"]

    # Ephemeral cache directory has zero leaked case_* dirs
    assert list(cache_dir.glob("case_*")) == []


def test_verify_group_shares_real_kernel_with_smoke_test(tmp_path: Path) -> None:
    """verify-group calls smoke_test.run_l4_verification directly (no hardcoded (50, 51) or manual diff)."""
    vg_source = (TOOL_DIR / "verify_lingbot_group.py").read_text(encoding="utf-8")
    assert "from smoke_test import run_l4_verification" in vg_source
    assert "(50, 51)" not in vg_source
    assert "conv[af] - conv[" not in vg_source

    fx = _build_l4_fixture(tmp_path)
    report_path = tmp_path / "vg_report.json"
    cache_dir = tmp_path / "vg_cache"

    # Run verify-group via CLI wrapper against bot_a (all 4 subsets!)
    env = {**os.environ, "CUDA_VISIBLE_DEVICES": "", "TMPDIR": "/var/tmp"}
    subprocess.run(
        [
            str(BIN_CLI),
            "verify-group",
            "--robot-name",
            "bot_a",
            "--manifest",
            str(fx["manifest_txt"]),
            "--pretrain-root",
            str(fx["pretrain_root"]),
            "--tokenizer-path",
            str(fx["tok_dir"]),
            "--strict-fp64-bounds",
            "--chunk-size",
            "4",
            "--cache-dir",
            str(cache_dir),
            "--report-json",
            str(report_path),
        ],
        check=True,
        env=env,
    )
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    assert rep["ok"] is True
    assert rep["release_ready"] is True
    assert rep["tested_cases"] == 4  # verify-group checks EVERY subset in the group
    assert rep["passed_cases"] == 4
    assert rep["collator_executed"] is True
    assert rep["task_truncation_report"]["truncated_count"] == 1
    assert str(fx["last_subset"]) in rep["task_truncation_report"]["truncated_tasks"][0]["subsets"]

    # Without real tokenizer -> verify-group MUST fail non-zero
    rc_fail = vg_mod.main([
        "--robot-name", "bot_b",
        "--manifest", str(fx["manifest_txt"]),
        "--pretrain-root", str(fx["pretrain_root"]),
        "--chunk-size", "4",
        "--cache-dir", str(cache_dir),
    ])
    assert rc_fail != 0

    # verify-group also consumes RDP PassedManifestExport JSON directly
    rdp_j = tmp_path / "vg_rdp.json"
    rdp_j.write_text(
        json.dumps({
            "schema_version": "1.0",
            "datasets": [
                {
                    "dataset_id": "ds_b",
                    "pipeline_decision": "ready",
                    "freshness": "fresh",
                    "passed_subsets": [
                        {"subset_path": str(fx["pretrain_root"] / "datasets/bot_b/sub_0"), "verdict": "pass"},
                    ],
                }
            ],
        }),
        encoding="utf-8",
    )
    rc_rdp = vg_mod.main([
        "--robot-name", "bot_b",
        "--manifest", str(rdp_j),
        "--pretrain-root", str(fx["pretrain_root"]),
        "--tokenizer-path", str(fx["tok_dir"]),
        "--only-ready",
        "--exclude-stale",
        "--pass-only",
        "--chunk-size", "4",
        "--cache-dir", str(cache_dir),
    ])
    assert rc_rdp == 0

    # Verify read_dataset_tasks also handles legacy meta/tasks.jsonl cleanly
    ds_jsonl = tmp_path / "ds_jsonl_only"
    (ds_jsonl / "meta").mkdir(parents=True)
    (ds_jsonl / "meta/tasks.jsonl").write_text(
        json.dumps({"task_index": 0, "task": "open drawer"}) + "\n",
        encoding="utf-8",
    )
    assert st_mod.read_dataset_tasks(ds_jsonl) == ["open drawer"]
