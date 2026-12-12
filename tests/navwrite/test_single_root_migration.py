"""离线迁移只使用历史微型夹具与临时状态目录，校验备份、锁和中断恢复。"""

import gzip
import io
import json
import shutil
import tarfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from rdp.infra.config import PlatformConfig
from rdp.infra.diagnostics import ConflictError, ExternalError, InputError
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.jobs.datasets.reading import discover_entries
from rdp.jobs.navwrite.single_root_migration import migrate_nav
from rdp.jobs.worker import worker_lock
from rdp.ops.cli import Console, run_cli
from tests._paths import FIXTURES_DIR
from tests.navwrite.navwrite_support import tree_state
from tests.ops.ops_support import NOW, runtime_inputs
from tests.support.nav_manifest import expand_fake_nav


def _paths(root: Path) -> StatePaths:
    """迁移仅需状态目录和独占锁，不要求先建库。"""
    paths = state_paths(PlatformConfig(state_dir=root / "state", nav_root=root / "nav"), ())
    initialize_state(paths)
    return paths


def test_legacy_navigation_backup_and_idempotence(tmp_path: Path) -> None:
    """两种软链接深度不同的 EgoProStandard 始终使用原任务记录，归档能还原两者。"""
    nav = expand_fake_nav(tmp_path, fixture_dir=FIXTURES_DIR / "nav")
    paths = _paths(tmp_path)
    root = nav.nav_root
    old = root / "按任务/EgoProStandard"
    new = root / "数据集/EgoProStandard"
    info = old / "数据集信息.json"
    payload = json.loads(info.read_bytes())
    payload.update(
        scene=["实验室", "lab", "kitchen", "实验室"],
        tasks=["fold", "叠衣服", "tidy", "开冰箱", "洗碗", "多任务聚合", "多任务合集"],
    )
    payload["fields"][5]["value_markdown"] = "实验室：洗碗、叠衣服"
    info.write_text(json.dumps(payload, ensure_ascii=False))
    (paths.nav_previews / "123.json.gz").write_bytes(
        gzip.compress(b'{"format_version":1,"plan":{}}')
    )
    (paths.nav_previews / "124.json.gz").write_bytes(
        gzip.compress(b'{"format_version":2,"plan":{}}')
    )
    (paths.nav_previews / "README").write_text("保留")
    for directory in ("工具", "解压样本"):
        (root / directory / "unrelated").write_text("不要打包")
    target = nav.storage_roots[0].path / "EgoProStandard"
    before = tree_state(target)
    result = migrate_nav(root, paths, now=NOW)
    assert result.moved == 5 and result.normalized >= 6 and result.removed == 1
    assert result.backup and result.backup.parent == paths.backups
    assert result.backup.name.startswith("nav-pre-single-root-") and result.backup.name.endswith(
        ".tar.gz"
    )
    with tarfile.open(result.backup) as archive:
        assert archive.getmember("按任务/EgoProStandard/原始数据__dataset1").linkname == str(target)
        assert archive.getmember("按格式/mcap/EgoProStandard/原始数据__dataset1").linkname == str(
            target / "mcap"
        )
        assert not any(name.startswith(("工具", "解压样本")) for name in archive.getnames())
        assert not any("/原始数据__dataset1/" in name for name in archive.getnames())
    assert not old.parent.exists() and not (root / "按格式").exists()
    assert (new / "原始数据__dataset1").readlink() == target
    assert tree_state(target) == before
    assert len(discover_entries(root).entries) == 5
    assert {p.name for p in paths.nav_previews.iterdir()} == {"README", "124.json.gz"}
    updated = json.loads((new / info.name).read_bytes())
    assert updated == {
        **payload,
        "scene": ["lab", "kitchen"],
        "tasks": ["fold", "tidy", "articulated", "wipe_clean", "multi_task"],
    }
    manifest = json.loads((new / "原始路径.json").read_bytes())
    assert manifest["links"][0]["entry_path"] == "数据集/EgoProStandard/原始数据__dataset1"
    assert (
        manifest["sources"][0]["entry_path"]
        == "数据集/EgoProStandard/原始数据__dataset1/mcap/Adjust Seal Sticker"
    )
    assert manifest["sources"][0]["format"] == "mcap"
    for name in ("原始路径.json", "子任务.json"):
        assert not {"view", "version", "format"} & json.loads((new / name).read_bytes()).keys()
    tasks = json.loads((root / "数据集/libero_10/子任务.json").read_bytes())["tasks"]
    assert tasks[0]["entry_path"] == "数据集/libero_10"
    assert tasks[1]["entry_paths"] == ["数据集/libero_10", "数据集/libero_90"]
    assert tasks[1]["subtask_json_paths"][-1] == "数据集/libero_90/子任务.json"
    baseline = tree_state(root)
    second = migrate_nav(root, paths, now=NOW)
    assert second.backup is None and second.moved == second.normalized == second.removed == 0
    assert tree_state(root) == baseline
    assert list(paths.backups.iterdir()) == [result.backup]


def test_cli_normalizes_existing_root_preserving_corrupt_files(tmp_path: Path) -> None:
    """单目录旧字段也触发归档。合法字符串分类转数组，坏文档逐一提示并保留原件。"""
    inputs = runtime_inputs(tmp_path, migrated=False)
    entry = inputs.home / "nav/数据集/样本"
    entry.mkdir(parents=True)
    (entry / "数据集信息.json").write_text('{"scene":"实验室","tasks":["洗碗","wipe_clean"]}')
    (entry / "子任务.json").write_text('{"view":"task","extra":123}')
    (entry / "原始路径.json").write_text("{broken")
    out = io.StringIO()
    console = Console(out, io.StringIO(), lambda _: "")
    for _ in range(2):
        assert (
            run_cli(["migrate-nav"], inputs=inputs, console=console, web=Mock(), signals=Mock())
            == 0
        )
    assert "nav-pre-single-root-" in out.getvalue() and "无需备份" in out.getvalue()
    assert "规整标签" in out.getvalue() and "已保留原件" in out.getvalue()
    assert json.loads((entry / "数据集信息.json").read_bytes()) == {
        "scene": ["lab"],
        "tasks": ["wipe_clean"],
    }
    assert json.loads((entry / "子任务.json").read_bytes()) == {"extra": 123}
    assert (entry / "原始路径.json").read_text() == "{broken"


def test_migration_worker_lock_and_collision(tmp_path: Path) -> None:
    """持锁前不读写导航，同名冲突完整拒绝，相同目录可安全归并。"""
    paths = _paths(tmp_path)
    root = tmp_path / "nav"
    old = root / "按任务/A"
    old.mkdir(parents=True)
    current = root / "数据集/A"
    current.mkdir(parents=True)
    (old / "自定义").write_text("保留")
    initial = tree_state(root)
    lock = worker_lock(paths)
    try:
        with pytest.raises(ConflictError):
            migrate_nav(root, paths, now=NOW)
    finally:
        lock.finish(())
    with pytest.raises(InputError):
        migrate_nav(root, paths, now=NOW)
    assert tree_state(root) == initial
    shutil.copyfile(old / "自定义", current / "自定义")
    migrate_nav(root, paths, now=NOW)
    assert (current / "自定义").read_text() == "保留"
    assert not old.parent.exists()


@pytest.mark.parametrize("name", ["数据集", "按任务", "按格式", "按任务/样本", "数据集/样本"])
def test_migration_refuses_directory_links(tmp_path: Path, name: str) -> None:
    """旧格式根、任务根、入口均不能借软链接让清理或改写逃出导航目录。"""
    paths = _paths(tmp_path)
    root = tmp_path / "nav"
    external = tmp_path / "真实数据"
    external.mkdir()
    info = external / "数据集信息.json"
    info.write_text('{"scene":"实验室"}')
    link = root / name
    link.parent.mkdir(parents=True)
    link.symlink_to(external)
    with pytest.raises((InputError, ExternalError)):
        migrate_nav(root, paths, now=NOW)
    assert link.is_symlink() and info.read_text() == '{"scene":"实验室"}'
