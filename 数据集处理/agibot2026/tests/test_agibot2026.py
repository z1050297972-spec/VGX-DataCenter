"""agibot2026 统一工具包全量单元测试（全部在 /tmp 临时目录运行，绝不触碰真实数据盘）。"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

TOOL_ROOT = Path(__file__).resolve().parent.parent
BIN = TOOL_ROOT / "bin" / "agibot2026"
sys.path.insert(0, str(TOOL_ROOT))

from agibot2026.cleaning import evaluate_episode_three_layer  # noqa: E402
from agibot2026.config import load_cleaning_config  # noqa: E402


def _write_synthetic_mp4(path: Path, frames_rgb: list[np.ndarray], fps: int = 30) -> None:
    from fractions import Fraction

    path.parent.mkdir(parents=True, exist_ok=True)
    h, w, _ = frames_rgb[0].shape
    tb = Fraction(1, fps)
    with av.open(str(path), mode="w") as container:
        stream = container.add_stream("libx264", rate=fps)
        stream.width = w
        stream.height = h
        stream.pix_fmt = "yuv420p"
        stream.time_base = tb
        stream.options = {"crf": "18", "preset": "ultrafast"}
        for idx, arr in enumerate(frames_rgb):
            frame = av.VideoFrame.from_ndarray(arr, format="rgb24")
            frame.pts = idx
            frame.time_base = tb
            for pkt in stream.encode(frame):
                container.mux(pkt)
        for pkt in stream.encode(None):
            container.mux(pkt)


def _create_v21_subset(
    root: Path,
    *,
    with_depth: bool = False,
    tasks: list[str] | None = None,
    ep_lengths: list[int] | None = None,
    make_static_head: bool = False,
) -> Path:
    """在临时目录构造合法的 G2 LeRobot v2.1 子集（含真实 MP4 与 Parquet）。"""
    tasks = tasks or ["Test task"]
    ep_lengths = ep_lengths or [150]
    meta = root / "meta"
    meta.mkdir(parents=True, exist_ok=True)

    st_desc = {
        "state/left_effector/position": {"indices": [0]},
        "state/right_effector/position": {"indices": [1]},
        "state/joint/position": {"indices": [2, 3]},
        "state/head/position": {"indices": [4]},
        "state/waist/position": {"indices": [5]},
        "state/robot/position": {"indices": [6, 7, 8]},
        "state/robot/orientation": {"indices": [9, 10, 11, 12]},
    }
    ac_desc = {
        "action/left_effector/position": {"indices": [0]},
        "action/right_effector/position": {"indices": [1]},
        "action/joint/position": {"indices": [2, 3]},
        "action/head/position": {"indices": [4]},
        "action/waist/position": {"indices": [5]},
        "action/robot/velocity": {"indices": [6, 7]},
    }
    cams = ["observation.images.top_head", "observation.images.hand_left", "observation.images.hand_right"]
    if with_depth:
        cams.append("observation.images.head_depth")

    features = {
        "observation.state": {"dtype": "float32", "shape": [13], "field_descriptions": st_desc},
        "action": {"dtype": "float32", "shape": [8], "field_descriptions": ac_desc},
        "episode_index": {"dtype": "int64", "shape": [1]},
        "frame_index": {"dtype": "int64", "shape": [1]},
        "index": {"dtype": "int64", "shape": [1]},
        "task_index": {"dtype": "int64", "shape": [1]},
        "timestamp": {"dtype": "float32", "shape": [1]},
    }
    for c in cams:
        is_d = c.endswith("_depth")
        features[c] = {
            "dtype": "video",
            "shape": [96, 160, 1 if is_d else 3],
            "video_info": {"video.is_depth_map": is_d, "video.fps": 30.0},
        }

    total_frames = sum(ep_lengths)
    info = {
        "codebase_version": "v2.1",
        "robot_type": "g2a",
        "fps": 30,
        "chunks_size": 1000,
        "total_episodes": len(ep_lengths),
        "total_frames": total_frames,
        "total_tasks": len(tasks),
        "total_chunks": 1,
        "total_videos": len(ep_lengths) * len(cams),
        "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
        "video_path": "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4",
        "features": features,
        "key_frame": {str(i): {"single": [], "dual": []} for i in range(len(ep_lengths))},
        "instruction_segments": {
            str(i): [{"start_frame_index": 0, "success_frame_index": n - 1, "end_frame_index": n - 1}]
            for i, n in enumerate(ep_lengths)
        },
        "take_over": {str(i): {} for i in range(len(ep_lengths))},
    }
    (meta / "info.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    (meta / "tasks.jsonl").write_text(
        "".join(json.dumps({"task_index": i, "task": t}) + "\n" for i, t in enumerate(tasks)),
        encoding="utf-8",
    )

    ep_lines, stat_lines = [], []
    global_idx = 0
    for ep_i, n in enumerate(ep_lengths):
        ep_lines.append(json.dumps({"episode_index": ep_i, "tasks": [tasks[0]], "length": n}) + "\n")
        st = np.zeros((n, 13), dtype=np.float32)
        st[:, 12] = 1.0  # unit quaternion w=1
        ac = np.zeros((n, 8), dtype=np.float32)
        if make_static_head and n >= 150:
            # 前 115 帧 (0..114) 完全静止，115..n-1 明显运动
            t_move = np.linspace(0.0, 1.0, n - 115, dtype=np.float32)
            st[115:, 2] = t_move
            ac[115:, 2] = t_move
        else:
            t_move = np.linspace(0.0, 1.0, n, dtype=np.float32)
            st[:, 2] = t_move
            ac[:, 2] = t_move

        pq_path = root / f"data/chunk-000/episode_{ep_i:06d}.parquet"
        pq_path.parent.mkdir(parents=True, exist_ok=True)
        table = pa.table(
            {
                "observation.state": pa.array(st.tolist(), type=pa.list_(pa.float32())),
                "action": pa.array(ac.tolist(), type=pa.list_(pa.float32())),
                "episode_index": pa.array([ep_i] * n, type=pa.int64()),
                "frame_index": pa.array(list(range(n)), type=pa.int64()),
                "index": pa.array(list(range(global_idx, global_idx + n)), type=pa.int64()),
                "task_index": pa.array([0] * n, type=pa.int64()),
                "timestamp": pa.array((np.arange(n, dtype=np.float32) / 30.0), type=pa.float32()),
            }
        )
        pq.write_table(table, pq_path)
        global_idx += n

        stat_dict = {k: {"count": [n]} for k in features}
        stat_lines.append(json.dumps({"episode_index": ep_i, "stats": stat_dict}) + "\n")

        # 生成合成视频帧：静止段纯灰静止，运动段亮度逐帧明显变化
        frames_rgb = []
        for f in range(n):
            img = np.full((96, 160, 3), 100, dtype=np.uint8)
            if not (make_static_head and f < 115):
                val = int((f * 13) % 200)
                img[20:60, 40:120, :] = val
            frames_rgb.append(img)
        for cam in cams:
            vpath = root / f"videos/chunk-000/{cam}/episode_{ep_i:06d}.mp4"
            _write_synthetic_mp4(vpath, frames_rgb)

    (meta / "episodes.jsonl").write_text("".join(ep_lines), encoding="utf-8")
    (meta / "episodes_stats.jsonl").write_text("".join(stat_lines), encoding="utf-8")
    return root


class TestAgibot2026(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="agibot2026-test-", dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def run_bin(self, *args, expected_rc: int = 0) -> str:
        proc = subprocess.run([str(BIN), *args], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, expected_rc, proc.stdout + proc.stderr)
        return proc.stdout + proc.stderr

    def test_four_consensus_synthetic_regressions(self):
        """验证与 GPT-6.2-Astra 达成共识的 4 个核心数值/事件边界回归样例。"""
        cfg = load_cleaning_config()
        st_desc = {
            "state/left_effector/position": {"indices": [0]},
            "state/right_effector/position": {"indices": [1]},
            "state/joint/position": {"indices": [2]},
            "state/head/position": {"indices": [3]},
            "state/waist/position": {"indices": [4]},
            "state/robot/position": {"indices": [5, 6, 7]},
            "state/robot/orientation": {"indices": [8, 9, 10, 11]},
        }
        ac_desc = {
            "action/left_effector/position": {"indices": [0]},
            "action/right_effector/position": {"indices": [1]},
            "action/joint/position": {"indices": [2]},
            "action/head/position": {"indices": [3]},
            "action/waist/position": {"indices": [4]},
            "action/robot/velocity": {"indices": [5, 6]},
        }

        def make_arr(n: int):
            st = np.zeros((n, 12), dtype=np.float64)
            st[:, 11] = 1.0
            ac = np.zeros((n, 7), dtype=np.float64)
            prot = np.zeros(n, dtype=bool)
            return st, ac, prot

        # 1. 第 118 帧夹爪指令跳变：滑窗不反向污染 0..117，留 15 帧缓冲后删 [0, 102] (102 步 >= 90)
        st, ac, prot = make_arr(300)
        ac[118:, 0] = 0.91
        ac[118:, 2] = np.linspace(0, 1.5, 182)
        st[118:, 2] = np.linspace(0, 1.5, 182)
        r1 = evaluate_episode_three_layer(st, ac, st_desc, ac_desc, prot, cfg)
        self.assertEqual(r1["raw_runs"], [(0, 117)])
        self.assertEqual(r1["delete_ranges"], [(0, 102)])

        # 2. 10 秒慢漂 (0.00009/step -> 2.7cm)：单步和 1s 滑窗均通过，但整段跨度门拦截
        st, ac, prot = make_arr(301)
        st[:, 5] = 0.00009 * np.arange(301)
        r2 = evaluate_episode_three_layer(st, ac, st_desc, ac_desc, prot, cfg)
        self.assertEqual(r2["delete_ranges"], [])
        self.assertEqual(r2["rejected_drift"], [(0, 300)])

        # 3. 段内受保护事件 [100..110] 切开 [0..250]，在 head-tail 模式下只删贴集首的子段 [0..84]（84步<90不删；扩到 120..130 则删 [0..104]）
        st, ac, prot = make_arr(400)
        st[251:, 2] = np.linspace(0, 1.0, 149)
        prot[120:131] = True
        r3 = evaluate_episode_three_layer(st, ac, st_desc, ac_desc, prot, cfg)
        self.assertEqual(r3["delete_ranges"], [(0, 104)])

        # 4. 20 帧带 done=1 保护短集：保护优先，绝不整集剔除
        st, ac, prot = make_arr(20)
        prot[19] = True
        r4 = evaluate_episode_three_layer(st, ac, st_desc, ac_desc, prot, cfg)
        self.assertEqual(r4["status"], "kept_protected_short")
        self.assertEqual(r4["delete_ranges"], [])

    def test_extract_remove_depth_rename_and_clean_end_to_end(self):
        """端到端测试 extract -> remove-depth -> rename-tasks -> info -> verify -> clean 全链路。"""
        # 1. 测试 extract (--skip-depth-patch + 断点续跑)
        src_arc = self.base / "src_archives"
        dst_ext = self.base / "extracted"
        payload = self.base / "raw_payload"
        _create_v21_subset(payload / "data", with_depth=True, tasks=["Demo Task."], ep_lengths=[160], make_static_head=True)

        tar_path = src_arc / "ImitationLearning/Home/task_100/001_002.tar.gz"
        tar_path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tar_path, "w:gz") as tf:
            tf.add(payload / "data", arcname="data")

        # 造一个仿真深度补包归档，验证 --skip-depth-patch 直接跳过
        patch_tar = src_arc / "simulation/demo/lite_depth_patch.tar.gz"
        patch_tar.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(patch_tar, "w:gz") as tf:
            tf.add(payload / "data/meta/info.json", arcname="info.json")

        out = self.run_bin("extract", "--src", str(src_arc), "--dst", str(dst_ext), "--skip-depth-patch", "--skip-mount-check")
        self.assertIn("跳过深度补包 1 个", out)
        subset_dir = dst_ext / "ImitationLearning/Home/task_100/001_002/data"
        self.assertTrue((subset_dir / "meta/info.json").is_file())
        self.assertFalse((dst_ext / "simulation").exists())

        # 2. 测试 remove-depth (--batch --apply -> --purge --confirm-permanent --remove-backup-dir)
        out = self.run_bin("remove-depth", str(dst_ext), "--batch", "--apply")
        self.assertIn("批量完成 1/1", out)
        out = self.run_bin("remove-depth", str(dst_ext), "--batch", "--purge", "--confirm-permanent", "--remove-backup-dir")
        self.assertIn("已永久删除", out)
        self.assertFalse((subset_dir.parent / ".data.depth-backup").exists())

        # 3. 测试 rename-tasks (--no-spaces --apply)
        out = self.run_bin("rename-tasks", str(dst_ext), "--no-spaces", "--apply")
        self.assertIn("全部改名完成", out)
        renamed_sub = dst_ext / "ImitationLearning/Home/Demo_Task/001_002/data"
        self.assertTrue((renamed_sub / "meta/info.json").is_file())

        # 4. 测试 info
        out = self.run_bin("info", str(renamed_sub))
        self.assertIn("已剔除 (0路)", out)

        # 5. 测试 verify（含第二层真实 MP4 8x8 局部视觉门 + 导出 6 路拼图 + JSON 报告）
        report_json = self.base / "verify_report.json"
        sheets_dir = self.base / "sheets"
        out = self.run_bin(
            "verify",
            "-v",
            "--result",
            str(report_json),
            "--export-contact-sheets",
            str(sheets_dir),
            str(renamed_sub),
        )
        self.assertIn("命中可裁 1 集", out)
        rep = json.loads(report_json.read_text(encoding="utf-8"))
        # 前 115 帧静止 (0..114)，留 15 帧缓冲后删 [0, 99] (100 帧 = 99 步 >= 90 步)
        del_ranges = rep["subsets"][0]["episodes"][0]["delete_ranges"]
        self.assertEqual(len(del_ranges), 1)
        self.assertEqual(del_ranges[0][0], 0)
        self.assertTrue(95 <= del_ranges[0][1] <= 105, f"unexpected cut end: {del_ranges}")
        self.assertTrue(list(sheets_dir.glob("*.png")))

        # 6. 测试 clean 输出干净 v2.1 子集
        cleaned_out = self.base / "cleaned_v21"
        out = self.run_bin("clean", "--from-report", str(report_json), str(renamed_sub), "-o", str(cleaned_out))
        self.assertIn("清洗完成", out)
        new_info = json.loads((cleaned_out / "meta/info.json").read_text(encoding="utf-8"))
        expected_remaining = 160 - (del_ranges[0][1] - del_ranges[0][0] + 1)
        self.assertEqual(new_info["total_frames"], expected_remaining)
        tbl = pq.read_table(cleaned_out / "data/chunk-000/episode_000000.parquet")
        self.assertEqual(len(tbl), expected_remaining)
        self.assertEqual(tbl["frame_index"].to_pylist(), list(range(expected_remaining)))
        self.assertTrue((cleaned_out / "meta/cleaning_provenance.json").is_file())
        # 核对裁剪后 MP4 实际可解码帧数与 Parquet 完全一致
        with av.open(str(cleaned_out / "videos/chunk-000/observation.images.top_head/episode_000000.mp4")) as c:
            decoded_frames = sum(1 for _ in c.decode(video=0))
        self.assertEqual(decoded_frames, expected_remaining)

    def test_extract_skip_depth_avoids_depth_payload_and_cleans_meta(self):
        """验证 extract --skip-depth 不落地深度 MP4，且 remove-depth --apply 能完整剔除元数据。"""
        src_arc = self.base / "src_skip_depth"
        dst_ext = self.base / "dst_skip_depth"
        payload = self.base / "payload_skip_depth"
        _create_v21_subset(payload / "data", with_depth=True, tasks=["Fast Extract."], ep_lengths=[60])
        tar_path = src_arc / "RichInteraction/Home/task_5015/001_002.tar.gz"
        tar_path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tar_path, "w:gz") as tf:
            tf.add(payload / "data", arcname="data")

        self.run_bin("extract", "--src", str(src_arc), "--dst", str(dst_ext), "--skip-depth", "--skip-mount-check")
        subset_dir = dst_ext / "RichInteraction/Home/task_5015/001_002/data"
        self.assertTrue((subset_dir / ".depth-skipped").is_file())
        self.assertFalse(list((subset_dir / "videos").rglob("*_depth/*.mp4")))

        out = self.run_bin("remove-depth", str(subset_dir), "--apply")
        self.assertIn("跳过深度视频写入", out)
        self.assertFalse((subset_dir / ".depth-skipped").exists())
        info = json.loads((subset_dir / "meta/info.json").read_text(encoding="utf-8"))
        self.assertNotIn("observation.images.head_depth", info["features"])
        self.assertEqual(info["total_videos"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
