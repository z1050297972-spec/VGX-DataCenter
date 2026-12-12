"""测试公共边界的清理，保证日志配置不会污染后续测试或遗留打开的文件。"""

import logging
import os
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import cast

import pytest

from rdp.accounts import models as _accounts_models
from rdp.audit import models as _audit_models
from rdp.collection import index_models as _collection_index_models
from rdp.collection import models as _collection_models
from rdp.infra import logging as runtime_logging
from rdp.infra.config import PlatformConfig
from rdp.infra.db import migration as db_migration
from rdp.infra.db._constants import BACKUPS_DIRECTORY_NAME
from rdp.infra.state import STATE_DIRECTORY_MODE, StatePaths, initialize_state, state_paths
from rdp.jobs import models as _jobs_models
from rdp.jobs import scheduling_models as _scheduling_models
from rdp.jobs.dataset_browser import preference_models as _preference_models
from rdp.jobs.datasets import lineage_models as _lineage_models
from rdp.jobs.datasets import models as _datasets_models
from rdp.jobs.navwrite import marker as _navwrite_marker_models
from rdp.models import models as _model_registry_models
from rdp.storage_access import models as _storage_access_models
from tests._paths import FIXTURES_DIR
from tests.support.nav_manifest import FakeNavigation, expand_fake_nav

# 保证任意子集 pytest（如 pytest tests/infra 或 pytest tests/datasets）运行 compare_metadata 时，
# 全部领域 ORM 表声明都已登记到共享 Base.metadata，不因测试收集范围不同而产生假性表缺失差异。
_REGISTERED_ORM_MODULES = (
    _accounts_models,
    _audit_models,
    _collection_index_models,
    _collection_models,
    _jobs_models,
    _scheduling_models,
    _preference_models,
    _lineage_models,
    _datasets_models,
    _navwrite_marker_models,
    _model_registry_models,
    _storage_access_models,
)

_TEMPLATE_MIGRATION_TIME = datetime(2026, 10, 28, 12, tzinfo=UTC)
_DEFAULT_MIGRATION_FILE = Path(db_migration.__file__).resolve()


@lru_cache(maxsize=1)
def migrated_database_bytes() -> bytes:
    """在隔离临时目录执行一次真实 Alembic 全量迁移并截断 WAL，返回可复用的单文件空库字节。"""
    with tempfile.TemporaryDirectory(prefix="rdp-migrated-template-") as raw_dir:
        paths = state_paths(PlatformConfig(state_dir=Path(raw_dir) / "state"), ())
        initialize_state(paths)
        db_migration.migrate(paths, now=_TEMPLATE_MIGRATION_TIME)
        with closing(sqlite3.connect(paths.database)) as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return paths.database.read_bytes()


def seed_migrated_database(paths: StatePaths, *, now: datetime) -> None:
    """为非迁移专项测试快速写入已迁移到最新 head 的 0600 空 SQLite 数据库文件。"""
    if (
        paths.database.exists()
        or paths.database.is_symlink()
        or Path(db_migration.__file__).resolve() != _DEFAULT_MIGRATION_FILE
    ):
        db_migration.migrate(paths, now=now)
        return
    backups = paths.root / BACKUPS_DIRECTORY_NAME
    if not backups.exists():
        backups.mkdir(mode=STATE_DIRECTORY_MODE)
        backups.chmod(STATE_DIRECTORY_MODE)
    payload = migrated_database_bytes()
    descriptor = os.open(
        paths.database,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
    )
    try:
        os.fchmod(descriptor, 0o600)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(descriptor, view[written:])
    finally:
        os.close(descriptor)


@pytest.fixture
def fake_nav(tmp_path: Path) -> FakeNavigation:
    """给单个测试提供仅在临时目录内可变的导航层。

    Args:
        tmp_path: pytest 创建的私有绝对路径，不传真实存储根或真实 home。

    Returns:
        expand_fake_nav 的结果，样本位置固定为本仓库 tests/fixtures/nav；每次独立展开。

    Raises:
        ValueError: 清单或样本不满足 expand_fake_nav 的安全、引用和形态契约。
        OSError: 仓库夹具读取或临时文件创建失败。

    Side Effects:
        只读仓库夹具并写 tmp_path；不读 .scratch，测试结束由 pytest 清理成功现场。

    Time Semantics:
        function scope，不缓存跨测试状态，不读取真实挂载表。
    """
    return single_root_fixture(expand_fake_nav(tmp_path, fixture_dir=FIXTURES_DIR / "nav"))


def single_root_fixture(nav: FakeNavigation) -> FakeNavigation:
    """历史夹具保留原件供迁移对拍。业务用例独立构造单目录，不调用被测迁移命令。"""
    import json
    import shutil
    from dataclasses import replace

    (nav.nav_root / "按任务").rename(nav.nav_root / "数据集")
    shutil.rmtree(nav.nav_root / "按格式")
    entries = tuple(
        entry.model_copy(update={"path": entry.path.replace("按任务/", "数据集/")})
        for entry in nav.manifest.entries
        if entry.path.startswith("按任务/")
    )
    for entry in entries:
        for filename in ("原始路径.json", "子任务.json"):
            path = nav.nav_root / entry.path / filename
            payload = json.loads(path.read_text().replace("按任务/", "数据集/"))
            for key in ("view", "format", "version"):
                payload.pop(key, None)
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return replace(nav, manifest=nav.manifest.model_copy(update={"entries": entries}))


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    """保存并恢复 root/uvicorn 日志状态，关闭测试中新安装的 handler。"""
    loggers = [
        logging.getLogger(name) for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access")
    ]
    saved = [
        (item, list(item.handlers), item.level, item.propagate, item.disabled) for item in loggers
    ]
    # 测试同时回滚模块的资源登记，不能让下一项测试继承已关闭的 handler 引用。
    module_state = cast(dict[str, object], vars(runtime_logging))
    installed_handlers = cast(tuple[logging.Handler, ...], module_state["_installed_handlers"])
    original_handlers = {handler for _, handlers, _, _, _ in saved for handler in handlers}
    original_handlers.update(installed_handlers)
    exceptions = logging.raiseExceptions
    disabled = logging.root.manager.disable
    try:
        yield
    finally:
        current_handlers = {handler for item in loggers for handler in item.handlers}
        current_handlers.update(
            cast(tuple[logging.Handler, ...], module_state["_installed_handlers"])
        )
        for handler in current_handlers - original_handlers:
            handler.close()
        for item, handlers, level, propagate, is_disabled in saved:
            item.handlers = handlers
            item.setLevel(level)
            item.propagate = propagate
            item.disabled = is_disabled
        module_state["_installed_handlers"] = installed_handlers
        logging.raiseExceptions = exceptions
        logging.disable(disabled)
