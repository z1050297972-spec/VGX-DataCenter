"""L12指纹契约；只操作临时导航，结构观察不读取JSON内容。"""

import os
import shutil
from typing import Any

import pytest
from pydantic import ValidationError

from rdp.jobs.datasets import catalog
from rdp.jobs.datasets.fingerprint import DatasetFingerprint, fingerprint_dataset
from tests.datasets.datasets_support import checkpoint, edit_json, fingerprint
from tests.support.nav_manifest import FakeNavigation


def test_stable(fake_nav: FakeNavigation) -> None:
    """验收2：未改动时两个视图全部入口的指纹相等，不受枚举顺序或mtime改变影响。"""
    first = fingerprint_dataset(
        fake_nav.nav_root, "dataset-14", known_entry_paths=(), checkpoint=checkpoint
    )
    second = fingerprint_dataset(
        fake_nav.nav_root, "dataset-14", known_entry_paths=(), checkpoint=checkpoint
    )
    assert first == second and first.verifiable
    assert {item.path for item in first.entries} == {
        "按任务/libero_10",
        "按格式/lerobot/3.0/libero_10",
    }
    assert all(item.json_files == () for item in first.entries)


def test_json_bytes_change(fake_nav: FakeNavigation) -> None:
    """验收2：修改JSON原字节不产生内容指纹，兼容结构保持相同。"""
    before = fingerprint(fake_nav)
    for name in catalog.REQUIRED_DOCUMENTS:
        path = fake_nav.nav_root / "按任务/libero_10" / name
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        assert fingerprint(fake_nav) == before
        path.write_bytes(original)


def test_member_add_remove(fake_nav: FakeNavigation) -> None:
    """验收2：新增或删除一个直接目录项均改变指纹，隐藏项也包含在清单中。"""
    before = fingerprint(fake_nav)
    path = fake_nav.nav_root / "按任务/libero_10/.extra"
    path.touch()
    assert fingerprint(fake_nav) != before
    path.unlink()
    assert fingerprint(fake_nav) == before


def test_readlink_change(fake_nav: FakeNavigation) -> None:
    """验收2：改变一条实际链接的readlink字面目标改变指纹，断链和相对目标也不跟随。"""
    before = fingerprint(fake_nav)
    path = fake_nav.nav_root / "按任务/libero_10/原始数据"
    path.unlink()
    path.symlink_to("../different-missing")
    after = fingerprint(fake_nav)
    assert after != before
    assert any(
        link.target == "../different-missing" for entry in after.entries for link in entry.links
    )


def test_provenance_presence_hash(fake_nav: FakeNavigation) -> None:
    """L12：来源.json只记录目录项存在性，不读取或比较其内容。"""
    before = fingerprint(fake_nav)
    path = fake_nav.nav_root / "按任务/libero_10/来源.json"
    path.write_text("not JSON")
    added = fingerprint(fake_nav)
    assert added != before and added.verifiable
    path.write_text("different")
    assert fingerprint(fake_nav) == added
    path.unlink()
    assert fingerprint(fake_nav) == before


def test_all_format_entries(fake_nav: FakeNavigation) -> None:
    """L12：增加第二个格式入口、删除或改名已有入口、改JSON身份后仍通过旧路径并集检出变化。"""
    before = fingerprint(fake_nav)
    source = fake_nav.nav_root / "按格式/lerobot/3.0/libero_10"
    added = fake_nav.nav_root / "按格式/lerobot/2.1/libero_10"
    shutil.copytree(source, added, symlinks=True)
    after = fingerprint(fake_nav)
    assert len(after.entries) == 3 and after != before
    known = tuple(item.path for item in after.entries)
    shutil.rmtree(added)
    removed = fingerprint_dataset(
        fake_nav.nav_root, "dataset-14", known_entry_paths=known, checkpoint=checkpoint
    )
    assert removed != after and any(item.state.value == "missing" for item in removed.entries)
    for name in catalog.REQUIRED_DOCUMENTS:
        edit_json(source / name, lambda data: data.update(dataset_id="changed"))
    changed = fingerprint_dataset(
        fake_nav.nav_root, "dataset-14", known_entry_paths=known, checkpoint=checkpoint
    )
    assert changed == removed


def test_additional_json(fake_nav: FakeNavigation) -> None:
    """L12：额外.json只记录文件名，不读取原字节或生成摘要。"""
    before = fingerprint(fake_nav)
    path = fake_nav.nav_root / "按任务/libero_10/extra.json"
    path.write_bytes(b"")
    after = fingerprint(fake_nav)
    assert after != before
    assert all(entry.json_files == () for entry in after.entries)


def test_roundtrip_immutable(fake_nav: FakeNavigation) -> None:
    """L12：model_dump_json/model_validate_json往返相等，嵌套字段及元组不可变，编码版本未知拒绝。"""
    value = fingerprint(fake_nav)
    assert DatasetFingerprint.model_validate_json(value.model_dump_json()) == value
    with pytest.raises(ValidationError):
        value.entries[0].path = "changed"
    with pytest.raises(ValidationError):
        DatasetFingerprint.model_validate(value.model_dump() | {"schema_version": 2})


def test_json_link_structure(fake_nav: FakeNavigation) -> None:
    """L12：JSON软链接只记录实际链接，不读取目标或用内容核验授权替换。"""
    path = fake_nav.nav_root / "按任务/libero_10/数据集信息.json"
    path.unlink()
    path.symlink_to("absent")
    value = fingerprint_dataset(
        fake_nav.nav_root,
        "dataset-14",
        known_entry_paths=("按任务/libero_10",),
        checkpoint=checkpoint,
    )
    assert value.verifiable
    assert any(
        link.name == "数据集信息.json" and link.target == "absent"
        for entry in value.entries
        for link in entry.links
    )


def test_no_storage_read(fake_nav: FakeNavigation, monkeypatch: pytest.MonkeyPatch) -> None:
    """L12：指纹只观察导航；目标、目录层软链接或JSON软链接不能导致访问假存储根。"""
    original = os.open

    def guarded(path: Any, *args: Any, **kwargs: Any) -> int:
        assert str(path) not in {str(root.path) for root in fake_nav.storage_roots}
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", guarded)
    assert fingerprint(fake_nav).verifiable


def test_large_navigation_fingerprint(fake_nav: FakeNavigation) -> None:
    """导航JSON累计超过128MiB时仍可观察结构，额外JSON不进行内容读取。"""
    # 每份额外JSON恰好32MiB，满足单文件契约；四份加原有元数据会超过旧累计上限。
    document_bytes = 32 * 1024 * 1024
    entry_paths = ("按任务/libero_10", "按格式/lerobot/3.0/libero_10")
    for entry_path in entry_paths:
        for index in range(2):
            path = fake_nav.nav_root / entry_path / f"large-{index}.json"
            # 稀疏文件减少测试磁盘写入，无需为了结构观察读取大文件内容。
            with path.open("wb") as stream:
                stream.truncate(document_bytes)

    value = fingerprint(fake_nav)

    assert value.verifiable
    assert {entry.path for entry in value.entries} == set(entry_paths)
    assert all(entry.json_files == () for entry in value.entries)


def test_no_extra_json_read(fake_nav: FakeNavigation, monkeypatch: pytest.MonkeyPatch) -> None:
    """兼容结构采集只按信息文件关联身份，其他JSON和巨大附加文件不读取。"""
    original = os.open
    opened: list[str] = []

    def guarded(path: Any, *args: Any, **kwargs: Any) -> int:
        if isinstance(path, str) and path.endswith(".json"):
            opened.append(path)
            assert path == "数据集信息.json"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", guarded)
    assert fingerprint(fake_nav).verifiable
    assert opened
