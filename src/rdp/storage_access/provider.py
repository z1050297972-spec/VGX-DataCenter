"""动态存储根提供器与静态配置种子导入（纯 DB 层，Platform v2 M0）。

实时读取 storage_roots 表并返回不可变 StorageRootSnapshot；严禁访问系统挂载表、
文件系统或上层领域。表为空时支持从 config.toml 幂等导入种子，并为既有 member 账号初始化权限。
"""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from rdp.accounts.models import AccountRow
from rdp.infra.config import PlatformConfig, StorageRootConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import DefectError
from rdp.infra.timeutil import ensure_utc
from rdp.storage_access.models import (
    DynamicStorageRoot,
    StoragePermission,
    StorageRootPermissionRow,
    StorageRootRow,
    StorageRootSnapshot,
    StorageUsageKind,
)


def _utc_moment(now: datetime) -> datetime:
    """将注入时钟规范为 aware UTC；非法值按输入错误拒绝。"""
    try:
        return ensure_utc(now)
    except (TypeError, ValueError, OverflowError) as error:
        raise invalid_field("now", "带有效时区的 UTC 时刻") from error


class StorageRootProvider:
    """实时查询 storage_roots 的纯数据库提供器；表为空时可退回 fallback_roots。"""

    def __init__(
        self,
        engine: Engine,
        fallback_roots: Sequence[StorageRootConfig] = (),
    ) -> None:
        if engine.dialect.name != "sqlite":
            raise DefectError()
        self._engine = engine
        self._fallback_roots = tuple(fallback_roots)

    @property
    def engine(self) -> Engine:
        """绑定的受管 SQLite 引擎。"""
        return self._engine

    @property
    def fallback_roots(self) -> tuple[StorageRootConfig, ...]:
        """当数据库表尚为空时使用的只读回退根列表。"""
        return self._fallback_roots

    def snapshot(self, session: Session | None = None) -> StorageRootSnapshot:
        """读取全部动态存储根并返回不可变快照；不访问文件系统。"""
        if session is not None:
            return self._read_snapshot(session)
        with session_scope(self._engine, read_only=True) as read_session:
            return self._read_snapshot(read_session)

    def get(self, name: str, session: Session | None = None) -> DynamicStorageRoot | None:
        """按稳定名获取单个存储根快照；未登记返回 None。"""
        return self.snapshot(session).get(name)

    def to_config_roots(self, session: Session | None = None) -> tuple[StorageRootConfig, ...]:
        """导出与现有挂载检查器兼容的不可变 StorageRootConfig 元组。"""
        return self.snapshot(session).to_config_roots()

    def seed_from_config(self, config_roots: Sequence[StorageRootConfig], *, now: datetime) -> int:
        """在 storage_roots 表为空时幂等导入静态配置种子。"""
        return seed_storage_roots_from_config(self._engine, config_roots, now)

    def _read_snapshot(self, session: Session) -> StorageRootSnapshot:
        """在同一只读事务中加载已登记存储根；表空时回退到 fallback_roots。"""
        rows = tuple(session.scalars(select(StorageRootRow).order_by(StorageRootRow.name)))
        if rows:
            return StorageRootSnapshot(tuple(DynamicStorageRoot.from_row(row) for row in rows))
        if self._fallback_roots:
            return StorageRootSnapshot(
                tuple(DynamicStorageRoot.from_config(item) for item in self._fallback_roots)
            )
        return StorageRootSnapshot(())


def seed_storage_roots_from_config(
    engine: Engine,
    config_roots: Sequence[StorageRootConfig],
    now: datetime,
) -> int:
    """在 storage_roots 表为空时幂等导入 config.toml 种子，并为已有 member 账号初始化权限。

    行为契约：
    - storage_roots 非空时立即返回 0，绝不覆写管理员通过界面修改或删除后的动态配置；
    - 导入时为每个已存在的 member 账号写入初始权限：只读根 `read`、可写根 `read_write`；
    - 管理员账号天然具备全部访问权限，不写入冗余权限行；
    - 整批写入在单个写事务内原子提交。

    Returns:
        本次新导入的存储根数量；表已非空或配置为空时返回 0。
    """
    if engine.dialect.name != "sqlite":
        raise DefectError()
    utc_now = _utc_moment(now)
    roots = tuple(config_roots)
    if not roots:
        return 0
    try:
        PlatformConfig.validate_storage_roots(roots)
    except ValueError as error:
        raise invalid_field("storage_roots", "名字唯一且路径不嵌套的合法存储根配置") from error

    with session_scope(engine) as session:
        existing_count = int(session.scalar(select(func.count()).select_from(StorageRootRow)) or 0)
        if existing_count > 0:
            return 0

        for root in roots:
            default_perm = StoragePermission.READ_WRITE if root.writable else StoragePermission.READ
            mount_point = (
                str(root.mount_point)
                if root.mount_point is not None
                else (
                    str(root.path)
                    if (root.uuid is not None or root.nfs_export is not None)
                    else None
                )
            )
            session.add(
                StorageRootRow(
                    name=root.name,
                    path=str(root.path),
                    mount_point=mount_point,
                    uuid=root.uuid,
                    nfs_export=root.nfs_export,
                    writable=root.writable,
                    usage_kind=StorageUsageKind.DATASET.value,
                    default_member_permission=default_perm.value,
                    created_at=utc_now,
                    updated_at=utc_now,
                )
            )
        # 先 flush 存储根行，确保外键约束在写入成员初始权限时立即可见。
        session.flush()

        member_ids = tuple(
            session.scalars(
                select(AccountRow.account_id)
                .where(AccountRow.role == "member")
                .order_by(AccountRow.account_id)
            )
        )
        for account_id in member_ids:
            for root in roots:
                perm = StoragePermission.READ_WRITE if root.writable else StoragePermission.READ
                session.add(
                    StorageRootPermissionRow(
                        account_id=account_id,
                        storage_root_name=root.name,
                        permission=perm.value,
                        updated_at=utc_now,
                        updated_by_account_id=None,
                    )
                )
        session.flush()
        return len(roots)
