"""存储同步浅层读取契约，独立于准入工具安装及架构设置。"""

import ast
import json
from pathlib import Path

import pytest

from rdp.jobs._lerobot_inspect import inspect_lerobot_shallow
from tests._paths import REPO_ROOT


def _shallow_fixture(
    root: Path, version: str = "v2.1", *, language: bool = False, tools: bool = False
) -> Path:
    """浅层探测只需看文件是否存在，无需解码内容。"""
    files = (
        ["meta/episodes.jsonl", "meta/tasks.jsonl"]
        if version.startswith("v2")
        else ["meta/episodes/chunk-000/file-000.parquet", "meta/tasks.parquet"]
    )
    for path in [*files, "data/chunk-000/file-000.parquet"]:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(b"metadata only")
    (root / "videos").mkdir()
    features = {
        "observation.state": {"shape": [4]},
        "action": {"shape": [4]},
        **{f"cam{i}": {"dtype": "video", "shape": [480, 640, 3]} for i in range(3)},
    }
    info: dict[str, object] = {
        "features": features,
        "codebase_version": version,
        "robot_type": "r1lite",
        "total_frames": 300,
        "total_episodes": 5,
        "fps": 30,
    }
    if language:
        features["obs"] = {"dtype": "language"}
    if tools:
        info["tools"] = []
    (root / "meta/info.json").write_text(json.dumps(info))
    return root


def test_module_has_no_forbidden_imports() -> None:
    """契约：_lerobot_inspect.py 严禁导入 pandas/torch/lerobot/conversion/pillow/mcap，保证跨分支零冲突。"""
    source = (REPO_ROOT / "src/rdp/jobs/_lerobot_inspect.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "import_module"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            imported.add(node.args[0].value)
    for forbidden in (
        "pandas",
        "torch",
        "torchcodec",
        "lerobot",
        "rdp.jobs.conversion",
        "PIL",
        "pillow",
        "mcap",
    ):
        assert not any(mod == forbidden or mod.startswith(f"{forbidden}.") for mod in imported), (
            f"禁止导入 {forbidden}，实际导入：{sorted(imported)}"
        )


def test_shallow_clean_dataset(tmp_path: Path) -> None:
    """契约：v2.1 与 v3.0 浅层提取成功，无需安装校验工具。"""
    ds = _shallow_fixture(tmp_path / "clean_v21")

    shallow = inspect_lerobot_shallow(ds)
    assert shallow.codebase_version == "v2.1"
    assert shallow.normalized_version == "2.1"
    assert shallow.robot_type == "r1lite"
    assert shallow.fps == 30.0
    assert shallow.total_episodes == 5
    assert shallow.total_frames == 300
    assert shallow.state_shape == (4,)
    assert shallow.action_shape == (4,)
    assert len(shallow.cameras) == 3
    assert all(not cam.is_depth_map for cam in shallow.cameras)
    assert not shallow.has_language_dtype
    assert not shallow.has_path_whitespace
    assert shallow.is_complete
    assert shallow.missing_items == ()
    assert shallow.permission_error is None

    assert inspect_lerobot_shallow(_shallow_fixture(tmp_path / "v3", "v3.0")).is_complete


def test_detects_lerobot_06_language_and_tools_features(tmp_path: Path) -> None:
    """浅层扫描继续识别 language 与 tools 版本线索。"""
    shallow_lang = inspect_lerobot_shallow(_shallow_fixture(tmp_path / "lang", language=True))
    assert shallow_lang.has_language_dtype and shallow_lang.has_lerobot_06_features
    shallow_tools = inspect_lerobot_shallow(_shallow_fixture(tmp_path / "tools", tools=True))
    assert shallow_tools.has_tools_field and shallow_tools.has_lerobot_06_features


def test_missing_files_and_permission_error_do_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：缺核心元数据文件或遇到 PermissionError 时返回明确诊断，绝不抛出未捕获异常。"""
    empty_dir = tmp_path / "missing_all"
    empty_dir.mkdir()
    shallow_missing = inspect_lerobot_shallow(empty_dir)
    assert not shallow_missing.is_complete
    assert "meta/info.json" in shallow_missing.missing_items
    assert shallow_missing.permission_error is None

    # 缺 meta/episodes.jsonl 的 v2.1 目录
    partial = _shallow_fixture(tmp_path / "partial_v21")
    (partial / "meta/episodes.jsonl").unlink()
    shallow_partial = inspect_lerobot_shallow(partial)
    assert not shallow_partial.is_complete
    assert "meta/episodes.jsonl" in shallow_partial.missing_items

    # 模拟读取 meta/info.json 抛出 PermissionError
    def raise_perm(*_args: object, **_kwargs: object) -> bytes:
        raise PermissionError("simulated EACCES on NAS")

    monkeypatch.setattr("rdp.jobs._lerobot_inspect.read_bytes_limited", raise_perm)
    shallow_perm = inspect_lerobot_shallow(partial)
    assert not shallow_perm.is_complete
    assert shallow_perm.permission_error is not None
    assert "权限不足" in shallow_perm.permission_error


def test_lerobot_inspect_ignores_hidden_staging_dirs(tmp_path: Path) -> None:
    """契约（Contract C2）：LeRobot 探测拒绝直接检核 .incoming*/.rdp-staging，且忽略目录内同级隐藏暂存子目录。"""

    # 1. 直接指向 .incoming-tmp 或 .rdp-staging -> 浅层判定不完整，不认作正式数据集。
    staged = _shallow_fixture(tmp_path / ".incoming-tmp", "v3.0")
    shallow_staged = inspect_lerobot_shallow(staged)
    assert shallow_staged.is_complete is False
    assert shallow_staged.parse_error is not None and "隐藏归档暂存" in shallow_staged.parse_error

    # 原子改名为正式目录后正常通过。
    formal = staged.rename(tmp_path / "formal_after_mv")
    assert inspect_lerobot_shallow(formal).is_complete is True

    # 2. 正式数据集内部存在 .incoming/.rdp-staging 子目录（含 .parquet 与 .aria2）时统一忽略，不污染计数与残留检查。
    (formal / "data" / ".incoming_partial").mkdir(parents=True)
    (formal / "data" / ".incoming_partial" / "orphan.parquet").write_bytes(b"not-a-parquet")
    (formal / ".rdp-staging").mkdir(parents=True)
    (formal / ".rdp-staging" / "download.aria2").write_text("tmp", encoding="utf-8")

    assert inspect_lerobot_shallow(formal).is_complete
