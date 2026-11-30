"""预览状态的契约测试（M1-07，L12）：记录与核对。

不再逐文件比较旧预览；保留新增目的地、编号和路径边界。假导航层只在 pytest 临时目录里。
"""

import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from rdp.infra.diagnostics import ConflictError, InputError
from rdp.jobs.datasets import _fingerprints
from rdp.jobs.errors import JobCancelledError
from rdp.jobs.navwrite.errors import nav_conflict_error
from rdp.jobs.navwrite.models import PreviewState
from rdp.jobs.navwrite.preview_state import (
    capture_preview_state,
    diff_preview_state,
    verify_preview_state,
)
from tests.navwrite.navwrite_support import dataset_id_of, noop, tree_state
from tests.support.nav_manifest import FakeNavigation

NAME = "EgoProDemo"


def _capture(fake_nav: FakeNavigation, name: str = NAME) -> PreviewState:
    """记下某个数据集的预览状态。"""
    return capture_preview_state(
        fake_nav.nav_root, (dataset_id_of(fake_nav, name),), None, checkpoint=noop
    )


def _assert_conflict_writes_nothing(
    fake_nav: FakeNavigation, state: PreviewState, mutate: None = None
) -> ConflictError:
    """核对必须以冲突失败，且核对本身没有改动导航层。"""
    before = tree_state(fake_nav.nav_root)
    with pytest.raises(ConflictError) as caught:
        verify_preview_state(fake_nav.nav_root, state, checkpoint=noop)
    assert tree_state(fake_nav.nav_root) == before
    return caught.value


def test_capture_keeps_entries_without_content_fingerprints(fake_nav: FakeNavigation) -> None:
    """契约：预览保存入口路径和链接事实，不采集逐文件内容摘要。"""
    state = _capture(fake_nav)
    assert state.nav_root == str(fake_nav.nav_root) and state.new_dataset is None
    (fingerprint,) = state.datasets
    assert fingerprint.dataset_id == dataset_id_of(fake_nav, NAME) and fingerprint.verifiable
    assert [e.path for e in fingerprint.entries] == [
        "按任务/EgoProDemo",
        "按格式/lerobot/3.0/EgoProDemo",
    ]
    for entry in fingerprint.entries:
        assert entry.json_files == ()
        assert entry.names and entry.links
    both = capture_preview_state(
        fake_nav.nav_root,
        (dataset_id_of(fake_nav, "libero_10"), dataset_id_of(fake_nav, NAME)),
        None,
        checkpoint=noop,
    )
    assert len(both.datasets) == 2
    ids = [d.dataset_id for d in both.datasets]
    assert ids == sorted(ids, key=str)


def test_capture_multiple_datasets_observes_navigation_once(fake_nav: FakeNavigation) -> None:
    """契约：多输入预览共用一次导航观察，不随数据集数量反复读取全导航身份信息。"""
    identifiers = (dataset_id_of(fake_nav, "libero_10"), dataset_id_of(fake_nav, NAME))
    with patch.object(_fingerprints, "collect", wraps=_fingerprints.collect) as collect:
        state = capture_preview_state(fake_nav.nav_root, identifiers, None, checkpoint=noop)
        collect.assert_called_once_with(fake_nav.nav_root, noop)
    assert tuple(dataset.dataset_id for dataset in state.datasets) == tuple(sorted(identifiers))
    assert all(dataset.entries for dataset in state.datasets)


def test_capture_new_dataset_records_destination_and_max_number(fake_nav: FakeNavigation) -> None:
    """L12：新增数据集另记目的目录不存在和当时的最大编号。"""
    state = capture_preview_state(fake_nav.nav_root, (), "按任务/新数据集", checkpoint=noop)
    assert state.datasets == ()
    assert state.new_dataset is not None
    assert state.new_dataset.destination_path == "按任务/新数据集"
    assert state.new_dataset.destination_absent is True
    assert state.new_dataset.max_number == 35  # 假导航层里最大的是 dataset-35
    taken = capture_preview_state(fake_nav.nav_root, (), "按任务/EgoProDemo", checkpoint=noop)
    assert taken.new_dataset is not None and taken.new_dataset.destination_absent is False


def test_capture_unknown_dataset_is_input_error(fake_nav: FakeNavigation) -> None:
    """契约 capture_preview_state：编号在导航层找不到入口时报 InputError。"""
    with pytest.raises(InputError):
        capture_preview_state(fake_nav.nav_root, ("dataset-999",), None, checkpoint=noop)


def test_verify_passes_when_nothing_changed(fake_nav: FakeNavigation) -> None:
    """契约 verify_preview_state：状态没变时通过，且不写任何文件。"""
    state = _capture(fake_nav)
    before = tree_state(fake_nav.nav_root)
    verify_preview_state(fake_nav.nav_root, state, checkpoint=noop)
    assert diff_preview_state(fake_nav.nav_root, state, checkpoint=noop) == ()
    assert tree_state(fake_nav.nav_root) == before


def test_verify_does_not_reopen_dataset_files(
    fake_nav: FakeNavigation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：执行前只核对计划边界；JSON、目录清单和链接变更不触发全数据集复读。"""
    state = _capture(fake_nav)
    root = fake_nav.nav_root / "按任务" / NAME
    (root / "子任务.json").write_bytes(b"{}\n")
    (root / "多出来.txt").write_text("x", encoding="utf-8")
    link = root / "原始数据"
    link.unlink()
    link.symlink_to(fake_nav.nav_root.parent / "roots" / "dataset1")
    shutil.rmtree(fake_nav.nav_root / "按格式/lerobot/3.0" / NAME)
    before = tree_state(fake_nav.nav_root)

    def forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("执行前不得重新打开导航文件或全量枚举入口")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", forbidden)
        patch.setattr(Path, "read_text", forbidden)
        patch.setattr("os.scandir", forbidden)
        patch.setattr("os.open", forbidden)
        verify_preview_state(fake_nav.nav_root, state, checkpoint=noop)
        assert diff_preview_state(fake_nav.nav_root, state, checkpoint=noop) == ()
    assert tree_state(fake_nav.nav_root) == before


def test_verify_conflicts_when_destination_appears(fake_nav: FakeNavigation) -> None:
    """L12：新增数据集的目的目录在预览之后出现，冲突失败。"""
    state = capture_preview_state(fake_nav.nav_root, (), "按任务/新数据集", checkpoint=noop)
    verify_preview_state(fake_nav.nav_root, state, checkpoint=noop)
    destination = fake_nav.nav_root / "按任务" / "新数据集"
    destination.mkdir()
    for name in ("原始路径.json", "数据集信息.json", "子任务.json"):
        (destination / name).write_text('{"dataset_id": "dataset-12"}', encoding="utf-8")
    _assert_conflict_writes_nothing(fake_nav, state)
    (difference,) = diff_preview_state(fake_nav.nav_root, state, checkpoint=noop)
    assert difference.kind == "destination_exists" and difference.dataset_id is None


def test_verify_conflicts_when_max_number_changes(fake_nav: FakeNavigation) -> None:
    """L12：新增数据集的最大编号在预览之后变了，冲突失败。"""
    state = capture_preview_state(fake_nav.nav_root, (), "按任务/新数据集", checkpoint=noop)
    (fake_nav.nav_root / "已移除" / "dataset-50_旧").mkdir(parents=True)
    _assert_conflict_writes_nothing(fake_nav, state)
    (difference,) = diff_preview_state(fake_nav.nav_root, state, checkpoint=noop)
    assert difference.kind == "max_number_changed"
    assert "35" in difference.expected and "50" in difference.actual


def test_legacy_unverifiable_flag_is_not_a_write_gate(fake_nav: FakeNavigation) -> None:
    """契约：历史预览里的 verifiable 字段只为兼容，不再阻断写入。"""
    state = _capture(fake_nav)
    legacy = state.model_copy(
        update={"datasets": (state.datasets[0].model_copy(update={"verifiable": False}),)}
    )
    verify_preview_state(fake_nav.nav_root, legacy, checkpoint=noop)
    assert diff_preview_state(fake_nav.nav_root, legacy, checkpoint=noop) == ()


def test_verify_rejects_other_nav_root(fake_nav: FakeNavigation, tmp_path: Path) -> None:
    """契约 diff_preview_state：nav_root 与预览所用不同时整体视为差异。"""
    state = _capture(fake_nav)
    other = tmp_path / "other-root"
    shutil.copytree(fake_nav.nav_root, other, symlinks=True)
    differences = diff_preview_state(other, state, checkpoint=noop)
    assert differences and all(d.kind == "nav_root_changed" for d in differences)
    with pytest.raises(ConflictError):
        verify_preview_state(other, state, checkpoint=noop)


def test_conflict_diagnostic_lists_differences(fake_nav: FakeNavigation) -> None:
    """契约：新增目的地冲突诊断列出位置及预期，并明确一行没写和重新预览。"""
    state = capture_preview_state(fake_nav.nav_root, (), "按任务/新数据集", checkpoint=noop)
    (fake_nav.nav_root / "按任务/新数据集").mkdir()
    error = _assert_conflict_writes_nothing(fake_nav, state)
    (diagnostic,) = error.diagnostics
    rendered = " ".join(f"{o.key}={o.value}" for o in diagnostic.objects)
    assert "按任务/新数据集" in rendered and "destination_exists" in rendered
    assert "一行都没写" in diagnostic.consequence and "重新预览" in diagnostic.next_step


def test_verify_rejects_escaping_entry_path(fake_nav: FakeNavigation) -> None:
    """契约：移除指纹门禁后，旧预览里的路径仍不得逃逸导航根。"""
    state = _capture(fake_nav)
    dataset = state.datasets[0]
    entry = dataset.entries[0].model_copy(update={"path": "../outside"})
    escaped = state.model_copy(
        update={"datasets": (dataset.model_copy(update={"entries": (entry,)}),)}
    )
    with pytest.raises(InputError):
        verify_preview_state(fake_nav.nav_root, escaped, checkpoint=noop)


def test_verify_checkpoint_cancellation_propagates(fake_nav: FakeNavigation) -> None:
    """契约 verify_preview_state：非保护段的 checkpoint 抛出的取消和停止异常原样传播。"""
    state = _capture(fake_nav)

    def cancel() -> None:
        raise JobCancelledError(nav_conflict_error("X", "取消").diagnostics)

    with pytest.raises(JobCancelledError):
        verify_preview_state(fake_nav.nav_root, state, checkpoint=cancel)
