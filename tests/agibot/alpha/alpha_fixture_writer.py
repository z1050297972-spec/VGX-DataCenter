"""仅在工具解释器的测试沙箱内生成原生夹具；平台环境无需安装 H5、视频或图像依赖。"""

import json
import shutil
import sys
import tarfile
from importlib import import_module
from pathlib import Path


def _motion(episode: int) -> list[int]:
    """以可手算的首段、运动、仅中段静止区分三个原集。"""
    if episode == 1:
        return [0] * 121 + list(range(1, 61))
    if episode == 2:
        return list(range(60))
    return [*range(40), *([40] * 121), *range(41, 81)]


def _h5(root: Path, task: int, episode: int, motion: list[int]) -> None:
    """手列映射维度，不用待验转换器生成期望值；原始时间高于双精度整型精度。"""
    np = import_module("numpy")
    folder = root / "proprio_stats" / str(task) / str(episode)
    folder.mkdir(parents=True)
    with import_module("h5py").File(folder / "proprio_stats.h5", "x") as h5:
        h5["timestamp"] = 1700000000000000001 + np.arange(len(motion), dtype="int64") * 33333333
        for kind in ("state", "action"):
            for part, width in (
                ("joint", 14),
                ("effector", 12 if task == 475 else 2),
                ("head", 2),
                ("waist", 2),
            ):
                h5[f"{kind}/{part}/position"] = (
                    np.asarray(motion)[:, None] * 0.02 + np.arange(width) + episode
                ).astype("float32")
        h5["action/robot/velocity"] = np.zeros((len(motion), 2), dtype="float32")


def _observation(folder: Path, episode: int, motion: list[int]) -> None:
    """八路 RGB 和逐帧 16 位 PNG；运动区亮度随帧变化。"""
    av, np = import_module("av"), import_module("numpy")
    videos, depth = folder / "videos", folder / "depth"
    videos.mkdir(parents=True)
    depth.mkdir()
    for camera, name in enumerate(
        (
            "head",
            "hand_left",
            "hand_right",
            "head_center_fisheye",
            "head_left_fisheye",
            "head_right_fisheye",
            "back_left_fisheye",
            "back_right_fisheye",
        )
    ):
        with av.open(str(videos / f"{name}_color.mp4"), "w") as out:
            stream = out.add_stream("libx264", rate=30)
            stream.width = stream.height = 32
            stream.pix_fmt = "yuv420p"
            for value in motion:
                pixels = np.full(
                    (32, 32, 3), (value * 11 + camera + episode * 23) % 220, dtype="uint8"
                )
                out.mux(stream.encode(av.VideoFrame.from_ndarray(pixels, format="rgb24")))
            out.mux(stream.encode())
    for index in range(len(motion)):
        pixels = np.arange(16, dtype="uint16").reshape(4, 4) + 1200 + index
        import_module("PIL.Image").fromarray(pixels).save(depth / f"head_depth_{index:06}.png")


def _make(root: Path, task: int, episodes: tuple[int, ...]) -> None:
    """混合原生和归档布局；同名但来源不同的任务不可合并。"""
    info: list[dict[str, object]] = []
    for episode in episodes:
        motion = _motion(episode)
        _h5(root, task, episode, motion)
        _observation(root / "observations" / str(task) / str(episode), episode, motion)
        segments = [
            {"start_frame": 1, "end_frame": len(motion) - 5, "action_text": "移动", "skill": "移"}
        ]
        info.append(
            {
                "episode_id": episode,
                "task_name": "Move",
                "init_scene_text": str(task),
                "label_info": {"action_config": segments},
            }
        )
    (root / "task_info").mkdir(exist_ok=True)
    (root / "task_info" / f"task_{task}.json").write_text(json.dumps(info))


def _archive(root: Path) -> None:
    """只将 475 放进归档，允许同时观察无需解压与必须解压两条路径。"""
    for section in ("observations", "proprio_stats"):
        task = root / section / "475"
        folder = task / "2" if section == "observations" else task
        with tarfile.open(folder.parent / "fixture.tar", "x") as tar:
            tar.add(folder, arcname=folder.name)
        shutil.rmtree(folder)


if __name__ == "__main__":
    target = Path(sys.argv[1])
    _make(target, 327, (1, 2, 3))
    _make(target, 475, (2,))
    _archive(target)
