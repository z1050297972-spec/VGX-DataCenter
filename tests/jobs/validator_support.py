"""在临时导航层安装独立工具工作树的真实清单与入口，避免在平台复制任何校验实现。"""

import os
import shutil
import sys
from functools import cache
from importlib import import_module
from io import BytesIO
from pathlib import Path

from tests._paths import REPO_ROOT


def install_validator(nav_root: Path) -> Path:
    """支持非相邻检出通过 RDP_TEST_VALIDATOR_DIR 指定工具源码目录。"""
    source = Path(
        os.environ.get(
            "RDP_TEST_VALIDATOR_DIR", REPO_ROOT.parent / "tool-ensemble" / "lerobot_validator"
        )
    )
    target = nav_root / "工具" / "lerobot_validator"
    shutil.copytree(
        source, target, ignore=shutil.ignore_patterns("tests", "__pycache__", ".venv", ".*")
    )
    # 让真实启动器使用当前项目已安装的 PyArrow 与 PyAV，联测不依赖工作站的 conda。
    (target / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    return nav_root


@cache
def tiny_mp4() -> bytes:
    """真实 30 fps 的短视频；容器完整即可，时长与集长度独立。"""
    av = import_module("av")
    video = BytesIO()
    with av.open(video, "w", format="mp4") as container:
        stream = container.add_stream("libx264", rate=30)
        stream.width = stream.height = 16
        stream.pix_fmt = "yuv420p"
        for _ in range(4):
            frame = av.VideoFrame(16, 16, "yuv420p")
            for plane in frame.planes:
                plane.update(bytes(plane.buffer_size))
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    return video.getvalue()
