"""Wave 2 数据集索引省略死载荷 DocumentRow.payload、清理陈旧扫描根与统计快照批量查询契约测试。"""

from pathlib import Path
from typing import Any

from sqlalchemy import event, select

from rdp.infra.db.connection import session_scope
from rdp.jobs.datasets import _sizing_index
from rdp.jobs.datasets.models import DatasetScanRow, DocumentRow, ScanRootRow
from tests.datasets.datasets_execution_support import dataset_case
from tests.datasets.datasets_storage_support import enable_storage
from tests.support.nav_manifest import FakeNavigation


def test_rescan_omits_dead_document_payload_and_cleans_obsolete_scan_roots(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：重扫入库时 dataset_documents.payload 置空以消除死 JSON 膨胀，且旧代次扫描行与扫描根被完整回收。"""
    with dataset_case(tmp_path / "state", fake_nav) as case:
        enable_storage(case)
        first = case.run()
        assert first.summary is not None and not first.summary.aborted
        second = case.run()
        assert second.summary is not None and not second.summary.aborted

        with session_scope(case.engine, read_only=True) as session:
            docs = tuple(session.scalars(select(DocumentRow)))
            assert len(docs) == 30
            assert all(doc.payload is None for doc in docs)
            assert all(doc.schema_version == 1 for doc in docs)

            scans = tuple(session.scalars(select(DatasetScanRow)))
            assert len(scans) == 1 and scans[0].is_current is True
            active_scan_id = scans[0].scan_id

            scan_roots = tuple(session.scalars(select(ScanRootRow)))
            assert len(scan_roots) > 0
            assert all(root.scan_id == active_scan_id for root in scan_roots)


def test_sizing_snapshot_uses_four_bulk_selects_across_datasets(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：_sizing_index.snapshot 以 4 条批量 SELECT 装配全部数据集、入口、链接与来源，消除逐集逐入口 N+1。"""
    with dataset_case(tmp_path / "state", fake_nav) as case:
        enable_storage(case)
        case.run()

        select_statements: list[str] = []

        def count_selects(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            if statement.lstrip().upper().startswith("SELECT"):
                select_statements.append(statement)

        event.listen(case.engine, "before_cursor_execute", count_selects)
        try:
            with session_scope(case.engine, read_only=True) as session:
                all_items = _sizing_index.snapshot(session, None, fake_nav.nav_root)
        finally:
            event.remove(case.engine, "before_cursor_execute", count_selects)

        assert len(all_items) == 5
        assert sum(len(ds.entries) for ds in all_items) == 10
        assert sum(len(entry.links) for ds in all_items for entry in ds.entries) == 18
        assert len(select_statements) == 4
