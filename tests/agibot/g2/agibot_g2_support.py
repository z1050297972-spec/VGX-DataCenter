"""G2 实物夹具：仅在 bwrap 私有写区生成微型数据，工具目录始终只读。"""

import json
import shlex
import tarfile
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Any

from rdp.infra.config import ToolsConfig
from rdp.jobs.agibot_g2._runtime import raw
from rdp.jobs.agibot_g2.evidence import PreparedSubset, RegisteredSource, ToolIdentity
from rdp.jobs.agibot_g2.report import EpisodePlan
from rdp.jobs.agibot_g2.validation import EpisodeOutput
from rdp.jobs.conversion._process import run_bounded
from rdp.jobs.sandbox import SandboxSpec, sandbox_argv
from rdp.tools.registry import source_tree_sha256

# 从平台工具库定位本票指定的只读程序；数据、登记包和入库位置均为临时夹具。
TOOL = ToolsConfig().library_root / "agibot2026"


@lru_cache(maxsize=4)
def _interpreter_for(tool_root: Path) -> Path:
    """按工具目录缓存解释器路径，避免重复读取解析启动器。"""
    launch = raw(tool_root / "bin/agibot2026", 65536).decode()
    command = shlex.split(launch.splitlines()[-1])
    assert command[0] == "exec" and command[2:] == ["-B", "-m", "agibot2026", "$@"]
    path = Path(command[1])
    assert path.is_absolute() and path.is_file()
    return path


def _interpreter() -> Path:
    """从真实启动器读取解释器，避免测试依赖某位用户的 conda 路径。"""
    return _interpreter_for(TOOL)


def native(private: Path, *args: str) -> str:
    """命令和测试生成器共用同一只读沙箱；绝不在宿主导入外部工具。"""
    command = sandbox_argv(
        (
            "/usr/bin/env",
            "-i",
            "PATH=/usr/bin:/bin",
            "PYTHONDONTWRITEBYTECODE=1",
            f"PYTHONPATH={TOOL.resolve()}",
            str(_interpreter()),
            "-B",
            *args,
        ),
        SandboxSpec((private,)),
        readonly_roots=(TOOL,),
    )
    out, err, rc = run_bounded(command)
    assert rc == 0, (out + err).decode()
    return out.decode()


def info(root: Path) -> dict[str, Any]:
    """读取临时子集的实际元数据。"""
    return json.loads((root / "meta/info.json").read_bytes())


def clean_fixture(private: Path) -> EpisodeOutput:
    """复用工具随附的视频/Parquet 生成器；裁剪计划完全由真实 verify 给出。"""
    src = private / "task_1/subset/data"
    dst = private / "cleaned"
    fixture = TOOL / "tests/test_agibot2026.py"
    native(
        private,
        "-c",
        'import runpy,sys; from pathlib import Path; runpy.run_path(sys.argv[1])["_create_v21_subset"](Path(sys.argv[2]), ep_lengths=[160], make_static_head=True, with_depth=True)',
        str(fixture),
        str(src),
    )
    data = info(src)
    for feature in data["features"].values():
        if feature["dtype"] == "video":
            feature["video_info"]["video.codec"] = "h264"
    data["key_frame"]["0"] = {
        "single": [130, {"frame": 130, "score": 130}],
        "dual": [
            {"start": 115, "end": 116, "frame_type_name": "Intervention Frame"},
            {"start": 135, "end": 139, "frame_type_name": "Success Frame"},
        ],
    }
    data["take_over"]["0"] = [{"start": 141, "end": 143, "code": 130}]
    (src / "meta/info.json").write_text(json.dumps(data))
    report = private / "verify.json"
    native(
        private,
        "-m",
        "agibot2026",
        "verify",
        str(src),
        "--result",
        str(report),
        "--export-contact-sheets",
        str(private / "sheets"),
    )
    raw = json.loads(report.read_bytes())["subsets"][0]["episodes"][0]
    assert raw["delete_ranges"] == [[0, 99]]
    native(
        private, "-m", "agibot2026", "clean", str(src), "-o", str(dst), "--from-report", str(report)
    )
    plan = EpisodePlan(
        source_episode=0,
        status=raw["status"],
        before=160,
        after=60,
        kept=tuple(range(100, 160)),
        intervals=(),
        diagnostics=(),
    )
    return EpisodeOutput(
        PreparedSubset("task_1", "subset/data", (), src, (), None, "0" * 64), dst, 0, plan
    )


def registered(path: Path) -> RegisteredSource:
    """构造不扩展到父目录的测试登记源。"""
    return RegisteredSource("source", "disk", path, path)


@lru_cache(maxsize=1)
def archive_bytes() -> bytes:
    """只写内存中的合法微型 tar.gz，测试时按原始字节切分。"""
    raw_buf = BytesIO()
    with tarfile.open(fileobj=raw_buf, mode="w:gz") as archive:
        content = b'{"codebase_version":"v2.1"}'
        member = tarfile.TarInfo("data/meta/info.json")
        member.size = len(content)
        archive.addfile(member, BytesIO(content))
    return raw_buf.getvalue()


@lru_cache(maxsize=4)
def _tool_identity_for(tool_root: Path) -> ToolIdentity:
    """按工具根目录缓存源码树哈希与规则配置摘要，省去重复遍历计算 SHA256。"""
    rules = raw(tool_root / "configs/agibot_g2.cleaning.toml", 1048576)
    config = raw(tool_root / "configs/agibot_g2.toml", 1048576)
    launcher = tool_root / "bin/agibot2026"
    return ToolIdentity(
        "0.1.0",
        launcher,
        sha256(raw(launcher, 65536)).hexdigest(),
        _interpreter_for(tool_root),
        tool_root,
        source_tree_sha256(tool_root, "agibot2026"),
        config,
        sha256(config).hexdigest(),
        rules,
        sha256(rules).hexdigest(),
    )


def tool_identity() -> ToolIdentity:
    """从只读真实启动器、源码、配置和规则取证，不使用写死的摘要。"""
    return _tool_identity_for(TOOL)


def moving(private: Path) -> Path:
    """生成全程运动的真视频和表格，让保留深度路径无需裁剪。"""
    src = private / "moving"
    native(
        private,
        "-c",
        'import runpy,sys; from pathlib import Path; runpy.run_path(sys.argv[1])["_create_v21_subset"](Path(sys.argv[2]), ep_lengths=[60], with_depth=True)',
        str(TOOL / "tests/test_agibot2026.py"),
        str(src),
    )
    # 十位亮度中相邻的深度码在八位量化时会合并；夹具可以区分精度损失。
    depth = src / "videos/chunk-000/observation.images.head_depth/episode_000000.mp4"
    _, err, code = run_bounded(
        (
            "/usr/bin/ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "nullsrc=size=160x96:rate=30,format=yuv420p10le,geq=lum=300+X+N:cb=512:cr=512",
            "-frames:v",
            "60",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-qp",
            "0",
            str(depth),
        )
    )
    assert code == 0, err.decode()
    meta = info(src)
    for f in meta["features"].values():
        if f["dtype"] == "video":
            f["video_info"]["video.codec"] = "h264"
    meta["features"]["observation.images.head_depth"]["video_info"]["video.pix_fmt"] = "yuv420p10le"
    (src / "meta/info.json").write_text(json.dumps(meta))
    return src


def cameras(root: Path) -> None:
    """补齐测试源六路真实可解码的相机流、声明与统计。"""
    import shutil
    import tomllib

    meta = info(root)
    stats_path = root / "meta/episodes_stats.jsonl"
    stats = json.loads(stats_path.read_bytes())
    rgb = "observation.images.top_head"
    for camera in tomllib.loads(tool_identity().rules.decode())["layer2_visual"]["all_cameras"]:
        if camera not in meta["features"]:
            shutil.copytree(root / "videos/chunk-000" / rgb, root / "videos/chunk-000" / camera)
            meta["features"][camera] = meta["features"][rgb]
            stats["stats"][camera] = stats["stats"][rgb]
            meta["total_videos"] += 1
    stats_path.write_text(json.dumps(stats))
    (root / "meta/info.json").write_text(json.dumps(meta))


def patch_archives(src: Path, dest: Path) -> None:
    """将完整子集分为实际 lite 和无 parquet 的独立深度补包，补包再切成两卷。"""
    import shutil

    key = "observation.images.head_depth"
    base = src.parent / "lite"
    shutil.copytree(src, base)
    native(src.parent, "-m", "agibot2026", "remove-depth", str(base), "--apply")
    dest.mkdir(parents=True)
    with tarfile.open(dest / "lite.tar.gz", "w:gz") as archive:
        for name in ("data", "meta", "videos"):
            archive.add(base / name, arcname=name)
    wrapped = BytesIO()
    with tarfile.open(fileobj=wrapped, mode="w:gz") as archive:
        archive.add(src / "meta", arcname="lite_depth_patch/meta")
        rel = "videos/chunk-000/" + key
        archive.add(src / rel, arcname="lite_depth_patch/" + rel)
    content = wrapped.getvalue()
    for i, part in enumerate((content[:511], content[511:])):
        (dest / f"lite_depth_patch.tar.gz.{i:03d}").write_bytes(part)


def immutable_state(paths: list[Path]) -> dict[Path, tuple[int, int, int, int, int, str]]:
    """通过 NOATIME 取证，覆盖目录身份、权限、纳秒时间和文件内容。"""
    import os

    result: dict[Path, tuple[int, int, int, int, int, str]] = {}
    for file in paths:
        st = file.stat()
        digest = ""
        if file.is_file():
            with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOATIME), "rb") as stream:
                digest = sha256(stream.read()).hexdigest()
        result[file] = (st.st_ino, st.st_mode, st.st_size, st.st_atime_ns, st.st_mtime_ns, digest)
    return result
