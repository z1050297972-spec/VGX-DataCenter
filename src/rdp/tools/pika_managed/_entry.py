"""Pika 独立托管入口；仅在 RDP 隔离作业中运行，不改变旧 CLI 的 NAS 禁令。"""

import argparse
import ctypes
import hashlib
import json
import os
import re
import sys
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any

from ._io import open_regular, read_regular
from ._scan import (
    DriftError,
    InputProblemError,
    emit,
    inspect_episode,
    parse_numbers,
    scan,
    valid_task,
)
from ._spec import (
    COLOR_NAMES,
    CONFIG_BYTES,
    DEPTH_NAMES,
    DIAGNOSTIC_TEXT,
    FPS,
    HEIGHT,
    POSE_NAMES,
    WIDTH,
)


def _settings(path: Path) -> tuple[str, str]:
    """使用本次打开的生效配置，并拒绝从 YAML 改变平台固定的数据语义。"""
    data = read_regular(path.parent, path.name, CONFIG_BYTES)
    yaml = import_module("yaml")
    try:
        config = yaml.safe_load(data)
        info = config["/**"]["ros__parameters"]["dataInfo"]
        camera = info["camera"]
        if (
            camera["color"]["names"] != list(COLOR_NAMES)
            or camera["depth"]["names"] != list(DEPTH_NAMES)
            or info["localization"]["pose"]["names"] != list(POSE_NAMES)
            or info["gripper"]["encoder"]["names"] != list(POSE_NAMES)
        ):
            raise ValueError("登记 YAML 的相机和左右夹爪顺序与托管格式不符")
        fallback = config["rdp"]["fallback_task"]
        if not isinstance(fallback, str) or not valid_task(fallback):
            raise ValueError("rdp.fallback_task 必须是 1 至 200 字的有效任务文本")
    except (KeyError, TypeError, yaml.YAMLError) as error:
        raise InputProblemError("Pika 登记 YAML 结构无效或缺少 rdp.fallback_task") from error
    return fallback, hashlib.sha256(data).hexdigest()


def _target(root: Path, output: Path) -> Path:
    """Worker 的写根归属由 RDP 校验；入口另核对独占工作目录、形状和重叠。"""
    stage = output.parent
    if (
        output.name != "out"
        or stage.parts[-3:-1] != ("暂存", "转换")
        or not re.fullmatch(r"[1-9][0-9]*", stage.name)
        or not stage.is_absolute()
        or stage.resolve(strict=True) != stage
        or Path.cwd() != stage
        or not root.is_absolute()
        or root.resolve(strict=True) != root
        or root.is_relative_to(stage)
        or stage.is_relative_to(root)
        or os.path.lexists(output)
    ):
        raise InputProblemError("Pika 转换输出必须是本作业独占受管暂存目录的新 out")
    return stage


def _publish(new: Path, output: Path) -> None:
    """Linux renameat2 排他发布；不支持该能力时失败，不降级为可覆盖 rename。"""
    # os.rename 在目标为空目录时会覆盖；RDP 的 bwrap worker 固定为 Linux。
    libc = ctypes.CDLL(None, use_errno=True)
    at_fdcwd = -100
    rename_noreplace = 1
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(at_fdcwd, os.fsencode(new), at_fdcwd, os.fsencode(output), rename_noreplace) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno), str(output))


def _encode_episode(
    legacy: Any, args: SimpleNamespace, dataset: Any, root: Path, number: int
) -> tuple[int, str, str]:
    """复用独立版旋转与图像算法，只在打开输入、选集和任务处理上改变边界。"""
    episode = inspect_episode(root, number, args.defaultTask, for_conversion=True)
    evidence, paths = episode.evidence, episode.paths
    if paths is None or evidence.hdf5_sha256 is None:
        raise ValueError("Pika 转换缺少本集证据")
    np = import_module("numpy")
    states = np.asarray(
        [
            legacy.convert_poses_to_pose6d(row, False)
            for row in np.concatenate(episode.values, axis=1)
        ],
        dtype=np.float32,
    )
    if not np.isfinite(states).all():
        raise ValueError("Pika 位姿转换到 float32 后含非有限值")
    ep = root / f"episode{number}"
    for index, state in enumerate(states):
        frame = {"observation.state": state, "action": state, "task": episode.task}
        for mode, _, key in legacy.cameras(args):
            try:
                with open_regular(ep, paths[key][index]) as image:
                    frame[key] = legacy.read_image(image, mode, HEIGHT, WIDTH)
            except (OSError, ValueError) as error:
                raise ValueError(f"{ep.name} 第 {index} 帧的 {key} 无法解码") from error
        dataset.add_frame(frame)
    dataset.save_episode(parallel_encoding=True)
    return len(states), episode.task, evidence.hdf5_sha256


def _convert(root: Path, output: Path, config: Path, numbers: tuple[int, ...]) -> None:
    """只编码 worker 已选的集，完成后在同一挂载点排他发布。"""
    stage = _target(root, output)
    fallback, config_sha256 = _settings(config)
    # 安装时与原独立脚本放在同一已登记源码树。禁止调用其 process/safe_paths，
    # 因为独立 CLI 与 worker 的文件系统授权不同。
    legacy = import_module("hdf5_to_lerobot_v30")
    if legacy.__file__ is None:
        raise InputProblemError("无法定位 Pika 登记转换脚本")
    converter = Path(legacy.__file__)
    if converter != Path(__file__).resolve().parents[1] / "hdf5_to_lerobot_v30.py":
        raise InputProblemError("实际加载的转换脚本不在托管入口的登记源码树")
    with open_regular(converter.parent, converter.name) as stream:
        converter_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    args = SimpleNamespace(
        cameraColorNames=COLOR_NAMES,
        cameraDepthNames=DEPTH_NAMES,
        localizationPoseNames=POSE_NAMES,
        gripperField="encoderAngle",
        defaultTask=fallback,
        convert_to_pose6d=True,
        use_row_pose6d=False,
        imageHeight=HEIGHT,
        imageWidth=WIDTH,
    )
    with TemporaryDirectory(prefix=".pika-work-", dir=stage) as temp:
        new = Path(temp) / "new"
        dataset = legacy.LeRobotDataset.create(
            "rdp/pika",
            FPS,
            legacy.features(args),
            root=new,
            robot_type="multi_pika",
            rgb_encoder=legacy.RGBEncoderConfig(vcodec="h264", pix_fmt="yuv420p"),
            image_writer_threads=8,
            encoder_threads=4,
        )
        mapping: list[dict[str, object]] = []
        for index, number in enumerate(numbers):
            count, task, digest = _encode_episode(legacy, args, dataset, root, number)
            mapping.append(
                dict(
                    source_episode=f"episode{number}",
                    episode_index=index,
                    frames=count,
                    hdf5_sha256=digest,
                    task=task,
                )
            )
            emit("convert", index + 1, len(numbers))
        dataset.finalize()
        provenance = dict(
            source_directory=str(root),
            converter_sha256=converter_sha256,
            config_sha256=config_sha256,
            episode_mapping=mapping,
            gripper_field=args.gripperField,
            action_mode="same_step",
            convert_to_pose6d=True,
            use_row_pose6d=False,
            convert_to_world_frame=False,
            timestamp_policy="frame_index / fps",
            default_task=fallback,
        )
        with (new / "meta/conversion_provenance.json").open("x", encoding="utf-8") as stream:
            json.dump(provenance, stream, ensure_ascii=False)
        # 按独立转换器的语义只清理空目录；不掩盖未被 LeRobot 消费的图片。
        images = new / "images"
        if images.exists():
            for directory in sorted(
                images.rglob("*"), key=lambda path: len(path.parts), reverse=True
            ):
                directory.rmdir()
            images.rmdir()
        _publish(new, output)


def _main() -> None:
    """解析 ABI；预检仅在 worker 提供的相同目录内返回一个有界的 JSON 文件。"""
    parser = argparse.ArgumentParser(allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    preview = commands.add_parser("preview", allow_abbrev=False)
    convert = commands.add_parser("convert", allow_abbrev=False)
    for command in (preview, convert):
        command.add_argument("--config", type=Path, required=True)
        command.add_argument("--episodes", type=parse_numbers, required=command is convert)
        command.add_argument("input", type=Path)
    preview.add_argument("--result", type=Path, required=True)
    convert.add_argument("--output", type=Path, required=True)
    convert.add_argument("--format", choices=("v3.0",), required=True)
    args = parser.parse_args()
    if args.command == "convert":
        _convert(args.input, args.output, args.config, args.episodes)
        return
    if args.result != Path.cwd() / "scan.json":
        raise InputProblemError("Pika 预检结果必须在 worker 的私有工作目录")
    try:
        fallback, before = _settings(args.config)
        data = scan(args.input, args.episodes, fallback)
        if _settings(args.config)[1] != before:
            raise DriftError("Pika 配置在预检中变化")
        result = {"status": "ok", "episodes": data}
    except (InputProblemError, DriftError) as error:
        result = {
            "status": "conflict" if isinstance(error, DriftError) else "input",
            "message": str(error)[:DIAGNOSTIC_TEXT],
        }
    with args.result.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False)


if __name__ == "__main__":
    try:
        _main()
    except (ValueError, OSError) as error:
        sys.stderr.write(
            json.dumps(dict(error=str(error)[:DIAGNOSTIC_TEXT]), ensure_ascii=False) + "\n"
        )
        sys.exit(1)
