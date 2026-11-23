"""通过已安装的独立 Pika 环境构建临时真实验收样本；不写工具、NAS 或导航层。"""

import shutil
import sys
from importlib import import_module
from pathlib import Path
from tempfile import mkdtemp

from rdp.tools.pika_managed._spec import COLOR_NAMES, DEPTH_NAMES, HEIGHT, POSE_NAMES, WIDTH


def _sample(root: Path) -> None:
    """两集合格、等长、一个坏集；混合历史引用与相对路径，深度大于 8 位。"""
    h5py = import_module("h5py")
    np = import_module("numpy")
    image = import_module("PIL.Image")
    for number in (2, 10):
        ep = root / f"episode{number}"
        ep.mkdir(parents=True)
        with h5py.File(ep / "data.hdf5", "w") as h5:
            h5["size"] = 3
            if number == 2:
                h5["instruction"] = "Pick up sample"
            for arm in POSE_NAMES:
                h5[f"localization/pose/{arm}"] = [[1.0, 2, 3, 0, 0, np.pi / 2]] * 3
                h5[f"gripper/encoderAngle/{arm}"] = [0.125, 0.25, 0.375]
            for mode, names in (("color", COLOR_NAMES), ("depth", DEPTH_NAMES)):
                for camera in names:
                    files: list[str] = []
                    for index in range(3):
                        relative = f"camera/{mode}/{camera}/{index}.png"
                        location = ep / relative
                        location.parent.mkdir(parents=True, exist_ok=True)
                        if mode == "depth":
                            pixels = np.full((HEIGHT, WIDTH), index + 1000, dtype=np.uint16)
                        else:
                            pixels = np.full((HEIGHT, WIDTH, 3), index + 40, dtype=np.uint8)
                        image.fromarray(pixels).save(location)
                        files.append(
                            f"/home/agilex/data/{ep.name}/{relative}" if not index else relative
                        )
                    h5[f"camera/{mode}/{camera}"] = files
    (root / "episode7").mkdir()


def _make(tool: Path) -> Path:
    """只写全新本机临时目录；解释器指向调用者提供的已固定工具环境。"""
    root = Path(mkdtemp(prefix="rdp-pika-test-kit-")).resolve()
    scripts = root / "scripts"
    scripts.mkdir()
    package = Path(__file__).resolve().parents[2] / "src/rdp/tools/pika_managed"
    shutil.copytree(package, scripts / "pika_managed")
    shutil.copyfile(tool / "scripts/hdf5_to_lerobot_v30.py", scripts / "hdf5_to_lerobot_v30.py")
    config = (tool / "config/multi_pika_data_params.yaml").read_text()
    (root / "pika.yaml").write_text(config + '\nrdp:\n  fallback_task: "Grab the tube"\n')
    (root / ".venv").symlink_to((tool / ".venv").resolve(strict=True), target_is_directory=True)
    _sample(root / "raw")
    return root


if __name__ == "__main__":
    sys.stdout.write(str(_make(Path(sys.argv[1]))) + "\n")
