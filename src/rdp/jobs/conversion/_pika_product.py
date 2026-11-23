"""有界 Pika 产物子进程；核对内容，不负责作业发布或导航层写入。"""

import hashlib
import json
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from rdp.jobs.conversion._check_data import MAX_INFO_BYTES, files, stream_rows
from rdp.jobs.conversion.check_models import LeRobotInfo
from rdp.tools.pika_managed._io import open_regular, read_regular
from rdp.tools.pika_managed._spec import (
    COLOR_NAMES,
    DEPTH_NAMES,
    FPS,
    HEIGHT,
    MAX_EPISODE_FRAMES,
    MAX_EPISODES,
    MAX_PROVENANCE_BYTES,
    POSE_NAMES,
    PROVENANCE,
    STATE_DIMS,
    WIDTH,
)


class _Episode(BaseModel):
    """产物映射的身份字段；不允许类型强制转换。"""

    model_config = ConfigDict(strict=True)
    source_episode: str = Field(pattern=r"^episode(0|[1-9][0-9]*)$")
    episode_index: int = Field(ge=0, lt=MAX_EPISODES)
    frames: int = Field(ge=1, le=MAX_EPISODE_FRAMES)
    hdf5_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class _Identity(BaseModel):
    """使用同一模型解析冻结期待值和实际溯源，允许溯源附带任务等说明。"""

    model_config = ConfigDict(strict=True)
    source_directory: str
    config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    converter_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    episode_mapping: list[_Episode] = Field(min_length=1, max_length=MAX_EPISODES)


class _Provenance(_Identity):
    """独立核对工具对时间和动作策略的声明。"""

    gripper_field: Literal["encoderAngle"]
    action_mode: Literal["same_step"]
    timestamp_policy: Literal["frame_index / fps"]
    convert_to_pose6d: bool
    use_row_pose6d: bool
    convert_to_world_frame: bool


def _check_features(info: LeRobotInfo) -> None:
    """防止 20 维但位姿轴或开合顺序不同，或者把深度降成 RGB 视频。"""
    names = [f"localization.pose.{arm}.{dim}" for arm in POSE_NAMES for dim in STATE_DIMS]
    for key in ("observation.state", "action"):
        feat = info.features[key]
        if (
            feat.dtype != "float32"
            or feat.shape != (len(names),)
            or ((feat.model_extra or {}).get("names") != names)
        ):
            raise ValueError(f"Pika 状态字段不匹配：{key}")
    expected_videos = {f"observation.images.{cam}" for cam in COLOR_NAMES}
    if {key for key, feat in info.features.items() if feat.dtype == "video"} != expected_videos:
        raise ValueError("Pika 四路 RGB 视频特征不匹配")
    for key in expected_videos:
        if info.features[key].shape != (HEIGHT, WIDTH, 3):
            raise ValueError(f"Pika 视频维度不匹配：{key}")
    expected_depths = {f"observation.depths.{cam}" for cam in DEPTH_NAMES}
    if {key for key, feat in info.features.items() if feat.dtype == "image"} != expected_depths:
        raise ValueError("Pika 两路深度图像特征不匹配")
    for key in expected_depths:
        feat = info.features[key]
        if (
            feat.shape != (HEIGHT, WIDTH, 1)
            or feat.info.get("is_depth_map") is not True
            or (feat.info.get("depth_unit") != "mm")
        ):
            raise ValueError(f"Pika 深度格式不匹配：{key}")


def _check_index(stage: Path, mapping: list[_Episode]) -> None:
    """允许索引跨文件物理排序；每个逻辑集编号、帧数必须完全匹配。"""
    root = stage / "out"
    remaining = {index: ep.frames for index, ep in enumerate(mapping)}
    for count, path in enumerate(files(root, "meta/episodes/chunk-*/file-*.parquet"), start=1):
        if count > len(mapping):
            raise ValueError("Pika 集索引文件数超过集数")
        with open_regular(stage, str(path.relative_to(stage))) as stream:
            for row in stream_rows(stream, ["episode_index", "length"]):
                index, length = row["episode_index"], row["length"]
                if (
                    type(index) is not int
                    or type(length) is not int
                    or (remaining.pop(index, None) != length)
                ):
                    raise ValueError("Pika 集索引有额外、重复或帧数不符的集")
    if remaining:
        raise ValueError("Pika 集索引缺少已选的集")


def _verify(stage: Path, expected: _Identity) -> str:
    """绑定溯源原字节、预览证据和实际索引，绝不按总数猜测源集身份。"""
    raw = read_regular(stage, PROVENANCE, MAX_PROVENANCE_BYTES)
    product = _Provenance.model_validate_json(raw)
    if expected.model_dump() != product.model_dump(include=set(_Identity.model_fields)):
        raise ValueError("Pika 溯源来源、集顺序、帧数或指纹不一致")
    if not product.convert_to_pose6d or product.use_row_pose6d or product.convert_to_world_frame:
        raise ValueError("Pika 溯源姿态策略不一致")
    info = LeRobotInfo.model_validate_json(
        read_regular(stage, "out/meta/info.json", MAX_INFO_BYTES)
    )
    mapping = expected.episode_mapping
    if (
        info.codebase_version != "v3.0"
        or info.fps != FPS
        or (
            info.total_episodes != len(mapping)
            or info.total_frames != sum(ep.frames for ep in mapping)
        )
    ):
        raise ValueError("Pika 版本、帧率或总数不一致")
    _check_features(info)
    _check_index(stage, mapping)
    return hashlib.sha256(raw).hexdigest()


def _main(stage: Path, expected: Path, result: Path) -> None:
    """用排他写入返回摘要；错误不生成摘要文件。"""
    identity = _Identity.model_validate_json(
        read_regular(expected.parent, expected.name, MAX_PROVENANCE_BYTES)
    )
    digest = _verify(stage, identity)
    with result.open("x", encoding="ascii") as stream:
        stream.write(digest)


if __name__ == "__main__":
    try:
        _main(*(Path(arg) for arg in sys.argv[1:]))
    except (OSError, ValueError, KeyError) as error:
        sys.stderr.write(json.dumps({"error": str(error)[:256]}, ensure_ascii=False) + "\n")
        sys.exit(1)
