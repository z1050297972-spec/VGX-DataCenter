"""单目录索引升级与浏览统计契约。用真实迁移链和分页接口验证。"""

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import update

from rdp.infra.config import PlatformConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.db.migration import migrate, migration_config
from rdp.infra.state import initialize_state, state_paths
from rdp.jobs.datasets.models import DatasetRow, SourceRow
from tests.datasets.dataset_api_support import ENTRY, browser_case
from tests.ops.ops_support import NOW
from tests.support.nav_manifest import FakeNavigation


def test_upgrade_preserves_data_and_relationships(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧库的采集登记、血缘、来源版本及链接观测值保留，只删除格式入口及其子记录。"""
    source = migration_config().get_main_option("script_location")
    assert source is not None
    historical = tmp_path / "historical/migrations"
    shutil.copytree(source, historical, ignore=shutil.ignore_patterns("v0026*"))
    paths = state_paths(PlatformConfig(state_dir=tmp_path / "state"), ())
    initialize_state(paths)
    with monkeypatch.context() as patch:
        patch.setattr("rdp.infra.db.migration.__file__", str(historical.parent / "migration.py"))
        assert migrate(paths, now=NOW).current_revision == "0025_standalone_model_weights"
    with closing(sqlite3.connect(paths.database)) as db, db:
        db.executescript("""
            PRAGMA foreign_keys=ON;
            INSERT INTO dataset_scans VALUES(1,NULL,'all',NULL,'a','b','c',0,0,'not_run',1);
            INSERT INTO datasets(dataset_id,name,canonical_entry_path,scan_id,fingerprint,data_origin)
                VALUES('d1','样本','按任务/样本',1,'{"entries":[{"path":"按任务/样本"},{"path":"按格式/mcap/样本"}]}','real');
            INSERT INTO dataset_entries(path,dataset_id,scan_id,view,format,name,dataset_roots,provenance_present,fingerprint)
                VALUES('按任务/样本','d1',1,'task',NULL,'样本','[]',1,'{"path":"按任务/样本"}'),
                      ('按格式/mcap/样本','d1',1,'format','mcap','样本','[]',0,'{}');
            INSERT INTO dataset_collections VALUES('d1','done',NULL,NULL);
            INSERT INTO dataset_lineage VALUES('d1',0,1,'upstream','保留',0);
            INSERT INTO dataset_documents(entry_path,name) SELECT path,'子任务.json' FROM dataset_entries;
            INSERT INTO dataset_links(entry_path,ordinal,name,source_path,source_type,derived_entry_path,status)
                SELECT path,0,'内容','/example','directory',path || '/内容','unchecked' FROM dataset_entries;
            INSERT INTO dataset_sources(entry_path,ordinal,source_id,original_path,direct_path,derived_entry_path,format,version,status)
                SELECT path,0,'s1','/original','/example/part',path || '/内容/part','lerobot','3.0','unchecked' FROM dataset_entries;
        """)
    assert migrate(paths, now=NOW).changed
    with closing(sqlite3.connect(paths.database)) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT view,path FROM dataset_entries").fetchall() == [
            ("dataset", "数据集/样本")
        ]
        assert db.execute("SELECT canonical_entry_path FROM datasets").fetchone() == (
            "数据集/样本",
        )
        assert db.execute("SELECT dataset_id,status FROM dataset_collections").fetchall() == [
            ("d1", "done")
        ]
        assert db.execute("SELECT input_dataset_id,note FROM dataset_lineage").fetchall() == [
            ("upstream", "保留")
        ]
        assert db.execute("SELECT entry_path,name FROM dataset_documents").fetchall() == [
            ("数据集/样本", "子任务.json")
        ]
        assert db.execute("SELECT entry_path,derived_entry_path FROM dataset_links").fetchall() == [
            ("数据集/样本", "数据集/样本/内容")
        ]
        assert db.execute(
            "SELECT entry_path,derived_entry_path,version FROM dataset_sources"
        ).fetchall() == [("数据集/样本", "数据集/样本/内容/part", "3.0")]
        assert json.loads(db.execute("SELECT fingerprint FROM datasets").fetchone()[0])[
            "entries"
        ] == [{"path": "数据集/样本"}]
        assert (
            json.loads(db.execute("SELECT fingerprint FROM dataset_entries").fetchone()[0])["path"]
            == "数据集/样本"
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE dataset_entries SET view='format',format='mcap'")


def test_aggregates_across_pages_and_formats(tmp_path: Path, fake_nav: FakeNavigation) -> None:
    """多标签交叉计数不乘上来源数，实测总量不随分页或场景数翻倍。"""
    root = fake_nav.nav_root / "数据集"
    with browser_case(tmp_path / "case", fake_nav) as case:
        with session_scope(case.engine) as session:
            original = session.get(DatasetRow, "dataset-14")
            assert original is not None
            for i in range(103):
                name = f"other-{i}"
                path = f"{root.name}/{name}"
                session.add(
                    DatasetRow(
                        dataset_id=name,
                        name=name,
                        scan_id=original.scan_id,
                        canonical_entry_path=path,
                        fingerprint={},
                        scene=["lab", "kitchen"],
                        tasks=["fold", "tidy"],
                        size_bytes=10,
                        size_checked_at=NOW,
                        data_origin="real",
                    )
                )
            session.flush()
            from rdp.jobs.datasets.models import EntryRow

            for i in range(103):
                name = f"other-{i}"
                session.add(
                    EntryRow(
                        path=f"{root.name}/{name}",
                        name=name,
                        view="dataset",
                        dataset_id=name,
                        scan_id=original.scan_id,
                        dataset_roots=[],
                        provenance_present=False,
                        fingerprint={},
                    )
                )
            session.execute(
                update(SourceRow)
                .where(SourceRow.entry_path == ENTRY)
                .values(version=None, codebase_version="v3.0")
            )
            for i, fmt in enumerate(
                (
                    "mcap",
                    "mcap",
                    "hdf5",
                    "lerobot",
                    "custom",
                    "agibot_native",
                    "pika_native",
                    "archives",
                ),
                start=1,
            ):
                session.add(
                    SourceRow(
                        entry_path=ENTRY,
                        ordinal=i,
                        source_id=f"s{i}",
                        direct_path="/sample",
                        original_path="/sample",
                        derived_entry_path=ENTRY + "/sample",
                        format=fmt,
                        version="v2.1" if fmt == "lerobot" else "1" if fmt == "custom" else None,
                        status="unchecked",
                    )
                )
        client = case.client
        first = client.get("/api/datasets", params={"limit": 100}).json()
        assert first["total"] == 108 and len(first["items"]) == 100
        summary = client.get("/api/datasets/filters").json()
        assert summary["total_datasets"] == 108 and summary["total_known_bytes"] == 1030
        lab = next(term for term in summary["scenes"] if term["value"] == "lab")
        assert lab["known_bytes"] == 1030 and lab["dataset_count"] == 103
        assert summary["scene_task_counts"]["lab"] == {"fold": 103, "tidy": 103}
        assert summary["scene_task_counts"]["unlabeled"]["unlabeled"] == 5
        assert (
            client.get("/api/datasets", params={"scene": "lab", "tasks": ["fold", "tidy"]}).json()[
                "total"
            ]
            == 103
        )
        assert client.get("/api/datasets", params={"format": "unlabeled"}).json()["total"] == 103
        result = client.get("/api/datasets", params={"q": "libero_10", "format": "lerobot"}).json()
        formats = {term["code"]: term["name"] for term in result["items"][0]["formats"]}
        assert formats == {
            "lerobot:3.0": "LeRobot 3.0",
            "lerobot:2.1": "LeRobot 2.1",
            "mcap": "MCAP",
            "hdf5": "HDF5",
            "custom:1": "custom 1",
            "archives": "压缩归档 (tar/tar.gz)",
            "agibot_native": "AgiBot 原生",
            "pika_native": "Pika 原生",
        }
        for code in formats:
            assert (
                client.get("/api/datasets", params={"format": code, "q": "libero_10"}).json()[
                    "total"
                ]
                == 1
            )
        assert client.get("/api/datasets", params={"format": "lerobot:9.9"}).json()["total"] == 0
        assert client.get("/api/datasets", params={"q": "实验室"}).json()["total"] == 103


def test_historical_bookmarks_cannot_escape_index(tmp_path: Path, fake_nav: FakeNavigation) -> None:
    """裸名称和旧路径都只解析到同一索引项，拒绝被规范化后可能隐藏的穿越与空路径段。"""
    with browser_case(tmp_path / "case", fake_nav) as case:
        for path in (
            ENTRY,
            "libero_10",
            "按任务/libero_10",
            "按格式/lerobot/3.0/libero_10",
            "按格式/mcap/libero_10",
        ):
            result = case.client.get("/api/datasets/detail", params={"entry_path": path})
            assert result.status_code == 200 and result.json()["entry"]["entry_path"] == ENTRY
        for path in (
            "../libero_10",
            "按格式/../libero_10",
            "按任务//libero_10",
            "数据集/./libero_10",
            "/libero_10",
            "其他/libero_10",
            "按格式/xxx\\y/libero_10",
        ):
            assert case.client.get(
                "/api/datasets/detail", params={"entry_path": path}
            ).status_code in {404, 422}
