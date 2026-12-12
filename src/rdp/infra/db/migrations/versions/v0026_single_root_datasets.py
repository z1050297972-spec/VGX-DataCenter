"""将可重建的目录索引改为单入口，保留数据集编号及其采集、血缘和准入记录。"""

from alembic import op

from rdp.infra.db.migrations.versions.v0001_error_reports import downgrade as _reject_downgrade

revision = "0026_single_root_datasets"
down_revision = "0025_standalone_model_weights"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """SQLite 重建入口表会级联删除三个子表，先在同一事务暂存其原始列。"""
    op.execute(
        "CREATE TEMP TABLE saved_dataset_documents AS SELECT * FROM dataset_documents WHERE entry_path IN (SELECT path FROM dataset_entries WHERE view='task')"
    )
    op.execute("DELETE FROM dataset_documents")
    op.execute(
        "CREATE TEMP TABLE saved_dataset_links AS SELECT * FROM dataset_links WHERE entry_path IN (SELECT path FROM dataset_entries WHERE view='task')"
    )
    op.execute("DELETE FROM dataset_links")
    op.execute(
        "CREATE TEMP TABLE saved_dataset_sources AS SELECT * FROM dataset_sources WHERE entry_path IN (SELECT path FROM dataset_entries WHERE view='task')"
    )
    op.execute("DELETE FROM dataset_sources")
    op.execute("DELETE FROM dataset_entries WHERE view='format'")
    # 自动大小回写还使用快照里的目录名。只更新结构化路径，绝不替换链接目标文本。
    op.execute("""UPDATE dataset_entries SET fingerprint=json_set(fingerprint,'$.path','数据集/' || substr(path,5))
        WHERE json_extract(fingerprint,'$.path') LIKE '按任务/%'""")
    op.execute("""UPDATE datasets SET fingerprint=json_set(fingerprint,'$.entries',
        (SELECT json_group_array(CASE WHEN json_extract(item.value,'$.path') LIKE '按任务/%'
            THEN json_set(item.value,'$.path','数据集/' || substr(json_extract(item.value,'$.path'),5))
            ELSE json(item.value) END)
        FROM json_each(datasets.fingerprint,'$.entries') AS item
        WHERE json_extract(item.value,'$.path') NOT LIKE '按格式/%'))
        WHERE EXISTS (SELECT 1 FROM json_each(datasets.fingerprint,'$.entries') AS item
            WHERE json_extract(item.value,'$.path') LIKE '按任务/%'
            OR json_extract(item.value,'$.path') LIKE '按格式/%')""")
    op.drop_index("ix_dataset_entries_tree", table_name="dataset_entries")
    # 数据集主表有 ON DELETE CASCADE 的采集和血缘外键，绝不删除或替换主记录。
    with op.batch_alter_table("dataset_entries") as batch:
        batch.drop_constraint(op.f("ck_dataset_entries_location"), type_="check")
    op.execute(
        "UPDATE dataset_entries SET view='dataset', path='数据集/' || substr(path,5) WHERE path LIKE '按任务/%'"
    )
    op.execute(
        "UPDATE datasets SET canonical_entry_path='数据集/' || substr(canonical_entry_path,5) WHERE canonical_entry_path LIKE '按任务/%'"
    )
    with op.batch_alter_table("dataset_entries") as batch:
        batch.create_check_constraint(
            op.f("ck_dataset_entries_location"),
            "view = 'dataset' AND format IS NULL AND version IS NULL",
        )
    op.execute(
        "UPDATE saved_dataset_documents SET entry_path='数据集/' || substr(entry_path,5) WHERE entry_path LIKE '按任务/%'"
    )
    op.execute("INSERT INTO dataset_documents SELECT * FROM saved_dataset_documents")
    op.execute("DROP TABLE saved_dataset_documents")
    op.execute(
        "UPDATE saved_dataset_links SET entry_path='数据集/' || substr(entry_path,5) WHERE entry_path LIKE '按任务/%'"
    )
    op.execute(
        "UPDATE saved_dataset_links SET derived_entry_path='数据集/' || substr(derived_entry_path,5) WHERE derived_entry_path LIKE '按任务/%'"
    )
    op.execute("INSERT INTO dataset_links SELECT * FROM saved_dataset_links")
    op.execute("DROP TABLE saved_dataset_links")
    op.execute(
        "UPDATE saved_dataset_sources SET entry_path='数据集/' || substr(entry_path,5) WHERE entry_path LIKE '按任务/%'"
    )
    op.execute(
        "UPDATE saved_dataset_sources SET derived_entry_path='数据集/' || substr(derived_entry_path,5) WHERE derived_entry_path LIKE '按任务/%'"
    )
    op.execute("INSERT INTO dataset_sources SELECT * FROM saved_dataset_sources")
    op.execute("DROP TABLE saved_dataset_sources")
    # 旧的跨目录比较和旧格式副本诊断移除，旧任务入口归属键对齐至单目录路径。
    op.execute(
        "DELETE FROM dataset_findings WHERE [group] = 'views' OR owner_key LIKE 'entry:按格式/%'"
    )
    op.execute(
        "UPDATE dataset_findings SET owner_key = 'entry:数据集/' || substr(owner_key, 11) WHERE owner_key LIKE 'entry:按任务/%'"
    )


def downgrade() -> None:
    """旧的格式目录不能从索引无损重建。"""
    _reject_downgrade()
