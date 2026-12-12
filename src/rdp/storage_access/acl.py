"""存储根访问控制（ACL）的纯数据库判定与维护（Platform v2 M0）。

核心不变量：
- administrator 对全部已登记存储根天然可读，对 writable=True 的存储根可写；
- member 按 storage_root_permissions 显式记录生效，无记录时回退至存储根的 default_member_permission；
- 只读存储根（writable=False）永远不得生效或授予 read_write，读写上限被收敛为 read；
- 数据集可见性遵循彻底隔离：成员只能看到「所涉全部已登记存储根均可读」的数据集，跨根涉及无权限根的数据集对成员完全不可见。
"""

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast

from sqlalchemy import bindparam, select, text
from sqlalchemy.orm import Session

from rdp.accounts.errors import AuthorizationError
from rdp.accounts.models import AccountRow
from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
)
from rdp.infra.timeutil import ensure_utc
from rdp.storage_access.models import (
    StoragePermission,
    StorageRootPermissionRow,
    StorageRootRow,
)

# SQLite 单条语句参数数量上限受控，分批查询避免大列表触及 SQLITE_MAX_VARIABLE_NUMBER。
_DATASET_QUERY_CHUNK_SIZE = 500
# 禁访路径与血缘邻接不可见数据集的统一脱敏占位文案。
REDACTED_PATH_LABEL = "[无权访问的路径]"
REDACTED_DATASET_LABEL = "无权访问的数据集"
# 正文中词法路径分隔边界，保证前缀替换不误伤共享前缀的兄弟目录名。
_PATH_BOUNDARY_CHARS = r"\s\"'`<>()\[\]{}，。；：、）】\\"


@dataclass(frozen=True)
class DatasetAccessScope:
    """单个数据集对指定账号的可见性与裁剪判定结果。

    Attributes:
        visible: 当前账号是否可见该数据集。
        cropped: 是否属于历史存量跨根数据集或混含未登记路径，需对禁访侧链接/数据块裁剪与脱敏。
        involved_roots: 数据集所涉全部已登记存储根名集合。
        readable_roots: 所涉已登记根中当前账号可读的根名集合。
        denied_roots: 所涉已登记根中当前账号禁访的根名集合。
        has_unregistered_only: 是否存在路径/链接引用但全部未匹配任何已登记存储根（仅管理员可见）。
    """

    visible: bool
    cropped: bool
    involved_roots: frozenset[str]
    readable_roots: frozenset[str]
    denied_roots: frozenset[str]
    has_unregistered_only: bool


def _utc_moment(now: datetime) -> datetime:
    """将注入时刻规范为 aware UTC，拒绝无时区时间。"""
    try:
        return ensure_utc(now)
    except (TypeError, ValueError, OverflowError) as error:
        raise invalid_field("now", "带有效时区的 UTC 时刻") from error


def _resolve_role(session: Session, account_id: int, role: str | None) -> str | None:
    """优先使用调用方已重验的角色；未传时在同事务中按 account_id 查询当前角色。"""
    if role is not None:
        return role
    return session.scalar(select(AccountRow.role).where(AccountRow.account_id == account_id))


def _clamp_permission(permission: StoragePermission, *, writable: bool) -> StoragePermission:
    """只读存储根的生效权限上限收敛为 read，避免只读配置被权限行绕过。"""
    if not writable and permission is StoragePermission.READ_WRITE:
        return StoragePermission.READ
    return permission


def effective_permission(
    session: Session,
    *,
    account_id: int,
    root_name: str,
    role: str | None = None,
) -> StoragePermission:
    """计算指定账号对单个存储根的最终生效权限。"""
    resolved_role = _resolve_role(session, account_id, role)
    if resolved_role is None:
        return StoragePermission.NONE
    root = session.get(StorageRootRow, root_name)
    if root is None:
        return StoragePermission.NONE
    if resolved_role == "administrator":
        return StoragePermission.READ_WRITE if root.writable else StoragePermission.READ
    override = session.get(StorageRootPermissionRow, (account_id, root_name))
    raw = (
        StoragePermission(override.permission)
        if override is not None
        else StoragePermission(root.default_member_permission)
    )
    return _clamp_permission(raw, writable=bool(root.writable))


def readable_root_names(
    session: Session,
    *,
    account_id: int,
    role: str | None = None,
) -> frozenset[str]:
    """返回指定账号可读（read 或 read_write）的全部已登记存储根名称集合。"""
    resolved_role = _resolve_role(session, account_id, role)
    if resolved_role is None:
        return frozenset()
    roots = tuple(session.scalars(select(StorageRootRow)))
    if not roots:
        return frozenset()
    if resolved_role == "administrator":
        return frozenset(root.name for root in roots)
    overrides = {
        row.storage_root_name: StoragePermission(row.permission)
        for row in session.scalars(
            select(StorageRootPermissionRow).where(
                StorageRootPermissionRow.account_id == account_id
            )
        )
    }
    readable: set[str] = set()
    for root in roots:
        raw = overrides.get(root.name, StoragePermission(root.default_member_permission))
        perm = _clamp_permission(raw, writable=bool(root.writable))
        if perm in {StoragePermission.READ, StoragePermission.READ_WRITE}:
            readable.add(root.name)
    return frozenset(readable)


def writable_root_names(
    session: Session,
    *,
    account_id: int,
    role: str | None = None,
) -> frozenset[str]:
    """返回指定账号可写（且存储根自身 writable=True）的存储根名称集合。"""
    resolved_role = _resolve_role(session, account_id, role)
    if resolved_role is None:
        return frozenset()
    roots = tuple(session.scalars(select(StorageRootRow)))
    if not roots:
        return frozenset()
    if resolved_role == "administrator":
        return frozenset(root.name for root in roots if root.writable)
    overrides = {
        row.storage_root_name: StoragePermission(row.permission)
        for row in session.scalars(
            select(StorageRootPermissionRow).where(
                StorageRootPermissionRow.account_id == account_id
            )
        )
    }
    writable: set[str] = set()
    for root in roots:
        if not root.writable:
            continue
        raw = overrides.get(root.name, StoragePermission(root.default_member_permission))
        if raw is StoragePermission.READ_WRITE:
            writable.add(root.name)
    return frozenset(writable)


def has_dynamic_storage_roots(session: Session) -> bool:
    """判断 storage_roots 动态存储根表是否非空；空表时保持向后兼容全量放行。"""
    return session.scalar(select(StorageRootRow.name).limit(1)) is not None


def storage_access_denied(
    detail: str,
    *,
    stage: str = "存储权限校验",
    rule: str = "STORAGE_ROOT_ACL",
    objects: tuple[DiagnosticObject, ...] = (),
) -> AuthorizationError:
    """构造统一 HTTP 403 存储访问拒绝异常，绝不回显禁访根真实路径或名称。"""
    return AuthorizationError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.INPUT,
                stage=stage,
                source="平台",
                objects=objects,
                rule=rule,
                actual=detail,
                expected="当前账号具备目标存储根或数据集的访问权限",
                consequence="请求被拒绝，未读取或修改任何数据",
                next_step="如需访问请联系管理员在存储根或账号权限页面授权",
            ),
        )
    )


def _sorted_root_paths(roots: tuple[StorageRootRow, ...]) -> tuple[tuple[str, Path], ...]:
    """按路径层级由深到浅排列，确保最长前缀匹配优先。"""
    return tuple(
        sorted(
            ((root.name, Path(root.path)) for root in roots),
            key=lambda item: len(item[1].parts),
            reverse=True,
        )
    )


def is_acl_enforced_for_member(
    session: Session,
    *,
    account_id: int,
    role: str | None = None,
) -> bool:
    """判断当前账号是否处于需要执行成员级存储根隔离的状态。

    storage_roots 表为空或当前角色为 administrator 时返回 False；
    表非空且为 member（或账号不存在）时返回 True（失败关闭）。
    """
    if not has_dynamic_storage_roots(session):
        return False
    return _resolve_role(session, account_id, role) != "administrator"


def denied_root_paths(
    session: Session,
    *,
    account_id: int,
    role: str | None = None,
) -> tuple[Path, ...]:
    """返回指定账号无权读取的全部已登记存储根路径（由长到短排序）。"""
    roots = tuple(session.scalars(select(StorageRootRow)))
    if not roots:
        return ()
    resolved_role = _resolve_role(session, account_id, role)
    if resolved_role == "administrator":
        return ()
    readable = (
        frozenset[str]()
        if resolved_role is None
        else readable_root_names(session, account_id=account_id, role=resolved_role)
    )
    paths = [Path(root.path) for root in roots if root.name not in readable]
    return tuple(sorted(paths, key=lambda item: (len(item.parts), len(str(item))), reverse=True))


def readable_root_paths(
    session: Session,
    *,
    account_id: int,
    role: str | None = None,
) -> tuple[tuple[str, Path], ...]:
    """返回指定账号可读的已登记存储根 (名称, 路径) 元组（由深到浅排序）。"""
    roots = tuple(session.scalars(select(StorageRootRow)))
    if not roots:
        return ()
    readable = readable_root_names(session, account_id=account_id, role=role)
    return _sorted_root_paths(tuple(root for root in roots if root.name in readable))


def is_path_readable(
    session: Session,
    path: str | Path,
    *,
    account_id: int,
    role: str | None = None,
) -> bool:
    """按词法前缀动态判断路径所在存储根是否对指定账号可读。

    storage_roots 表为空时向后兼容返回 True；表非空时未匹配任何已登记根返回 False。
    """
    roots = tuple(session.scalars(select(StorageRootRow)))
    if not roots:
        return True
    resolved_role = _resolve_role(session, account_id, role)
    if resolved_role is None:
        return False
    matched = _match_root_by_path(str(path), _sorted_root_paths(roots))
    if matched is None:
        return False
    return can_read_root(session, account_id=account_id, root_name=matched, role=resolved_role)


def is_path_writable(
    session: Session,
    path: str | Path,
    *,
    account_id: int,
    role: str | None = None,
) -> bool:
    """按词法前缀动态判断路径所在存储根是否对指定账号可写（writable=True 且 read_write）。

    storage_roots 表为空时向后兼容返回 True；表非空时未匹配任何已登记根返回 False。
    """
    roots = tuple(session.scalars(select(StorageRootRow)))
    if not roots:
        return True
    resolved_role = _resolve_role(session, account_id, role)
    if resolved_role is None:
        return False
    matched = _match_root_by_path(str(path), _sorted_root_paths(roots))
    if matched is None:
        return False
    return can_write_root(session, account_id=account_id, root_name=matched, role=resolved_role)


def redact_denied_path(path: str, denied_paths: Sequence[Path]) -> str:
    """将落在禁访存储根下的绝对路径脱敏为固定占位文案。"""
    if not path or not denied_paths or not path.startswith("/") or "\x00" in path:
        return path
    target = Path(path)
    for root_path in denied_paths:
        if target.is_relative_to(root_path):
            return REDACTED_PATH_LABEL
    return path


def redact_denied_text(content: str, denied_paths: Sequence[Path]) -> str:
    """将正文或原始 JSON 文本中出现的禁访根路径片段脱敏，避免跨根数据集泄露路径。"""
    if not content or not denied_paths:
        return content
    ordered = sorted(
        (str(path).rstrip("/") for path in denied_paths if str(path).startswith("/")),
        key=len,
        reverse=True,
    )
    updated = content
    for prefix in ordered:
        if not prefix:
            continue
        pattern = re.compile(
            re.escape(prefix) + rf"(?:/[^{_PATH_BOUNDARY_CHARS}]*|(?=$|[{_PATH_BOUNDARY_CHARS}]))"
        )
        updated = pattern.sub(REDACTED_PATH_LABEL, updated)
    return updated


def redact_denied_json_value(value: object, denied_paths: Sequence[Path]) -> object:
    """递归脱敏 JSON 值中的所有禁访根路径（支持含空格的纯路径及正文内嵌路径）。"""
    if not denied_paths:
        return value
    if isinstance(value, str):
        replaced = redact_denied_path(value, denied_paths)
        if replaced != value:
            return replaced
        return redact_denied_text(value, denied_paths)
    if isinstance(value, list):
        return [redact_denied_json_value(item, denied_paths) for item in cast(list[object], value)]
    if isinstance(value, dict):
        return {
            key: redact_denied_json_value(item, denied_paths)
            for key, item in cast(dict[object, object], value).items()
        }
    return value


def resolve_dataset_access(
    session: Session,
    dataset_ids: Iterable[str],
    *,
    account_id: int,
    role: str | None = None,
) -> dict[str, DatasetAccessScope]:
    """计算批量数据集对指定账号的精细可见性与跨根裁剪范围。

    规则：
    - storage_roots 表空或 administrator：全部 visible=True, cropped=False；
    - 不存在的账号：全部 visible=False；
    - 纯无链接规划中采集数据集（无任何根/链接/数据块引用）：visible=True, cropped=False；
    - 仅落在未登记根的数据集：仅管理员可见，成员 visible=False, has_unregistered_only=True；
    - 常规单根（或全禁访根）数据集落在禁访根：visible=False；
    - 历史存量跨根单数据集（同时涉及可读根与禁访根）：visible=True, cropped=True。
    """
    requested = tuple(dict.fromkeys(dataset_ids))
    if not requested:
        return {}
    roots = tuple(session.scalars(select(StorageRootRow)))
    if not roots:
        full_allow = DatasetAccessScope(
            visible=True,
            cropped=False,
            involved_roots=frozenset(),
            readable_roots=frozenset(),
            denied_roots=frozenset(),
            has_unregistered_only=False,
        )
        return dict.fromkeys(requested, full_allow)
    resolved_role = _resolve_role(session, account_id, role)
    if resolved_role is None:
        full_deny = DatasetAccessScope(
            visible=False,
            cropped=False,
            involved_roots=frozenset(),
            readable_roots=frozenset(),
            denied_roots=frozenset(),
            has_unregistered_only=False,
        )
        return dict.fromkeys(requested, full_deny)
    if resolved_role == "administrator":
        full_allow = DatasetAccessScope(
            visible=True,
            cropped=False,
            involved_roots=frozenset(),
            readable_roots=frozenset(),
            denied_roots=frozenset(),
            has_unregistered_only=False,
        )
        return dict.fromkeys(requested, full_allow)

    readable = readable_root_names(session, account_id=account_id, role=resolved_role)
    registered_names = frozenset(root.name for root in roots)
    root_paths = _sorted_root_paths(roots)
    details = _collect_dataset_root_details(session, requested, registered_names, root_paths)

    result: dict[str, DatasetAccessScope] = {}
    for ds_id in requested:
        involved, has_any_ref, has_unregistered_ref = details.get(
            ds_id, (frozenset(), False, False)
        )
        if not involved:
            if has_any_ref:
                result[ds_id] = DatasetAccessScope(
                    visible=False,
                    cropped=False,
                    involved_roots=frozenset(),
                    readable_roots=frozenset(),
                    denied_roots=frozenset(),
                    has_unregistered_only=True,
                )
            else:
                result[ds_id] = DatasetAccessScope(
                    visible=True,
                    cropped=False,
                    involved_roots=frozenset(),
                    readable_roots=frozenset(),
                    denied_roots=frozenset(),
                    has_unregistered_only=False,
                )
            continue
        readable_set = involved & readable
        denied_set = involved - readable
        if not readable_set:
            result[ds_id] = DatasetAccessScope(
                visible=False,
                cropped=False,
                involved_roots=involved,
                readable_roots=frozenset(),
                denied_roots=denied_set,
                has_unregistered_only=False,
            )
        else:
            result[ds_id] = DatasetAccessScope(
                visible=True,
                cropped=bool(denied_set or has_unregistered_ref),
                involved_roots=involved,
                readable_roots=readable_set,
                denied_roots=denied_set,
                has_unregistered_only=False,
            )
    return result


def is_entry_visible_for_member(
    session: Session,
    entry_path: str,
    *,
    account_id: int,
    role: str | None = None,
) -> bool:
    """判断单个导航入口在跨根裁剪场景下是否包含可读根内容（仅有禁访数据的目录对成员不可见）。"""
    if not is_acl_enforced_for_member(session, account_id=account_id, role=role):
        return True
    roots = tuple(session.scalars(select(StorageRootRow)))
    if not roots:
        return True
    readable = readable_root_names(session, account_id=account_id, role=role)
    registered_names = frozenset(root.name for root in roots)
    root_paths = _sorted_root_paths(roots)
    involved: set[str] = set()
    has_any_ref = False

    raw_roots = session.execute(
        text("SELECT dataset_roots FROM dataset_entries WHERE path = :path"),
        {"path": entry_path},
    ).scalar_one_or_none()
    if raw_roots is not None:
        parsed: object = json.loads(raw_roots) if isinstance(raw_roots, str) else raw_roots
        if isinstance(parsed, list):
            for item in cast(list[object], parsed):
                if isinstance(item, str) and item.strip():
                    has_any_ref = True
                    matched = _match_root_by_path(item, root_paths)
                    if matched is not None:
                        involved.add(matched)

    for root_name, source_path, observed_target in session.execute(
        text(
            "SELECT storage_root_name, source_path, observed_target "
            "FROM dataset_links WHERE entry_path = :path"
        ),
        {"path": entry_path},
    ).all():
        has_any_ref = True
        if isinstance(root_name, str) and root_name in registered_names:
            involved.add(root_name)
        for candidate in (source_path, observed_target):
            if isinstance(candidate, str) and candidate.strip():
                matched = _match_root_by_path(candidate, root_paths)
                if matched is not None:
                    involved.add(matched)

    for root_name, direct_path in session.execute(
        text("SELECT storage_root_name, direct_path FROM dataset_sources WHERE entry_path = :path"),
        {"path": entry_path},
    ).all():
        has_any_ref = True
        if isinstance(root_name, str) and root_name in registered_names:
            involved.add(root_name)
        if isinstance(direct_path, str) and direct_path.strip():
            matched = _match_root_by_path(direct_path, root_paths)
            if matched is not None:
                involved.add(matched)

    if not has_any_ref:
        return True
    return bool(involved & readable)


def require_dataset_visible(
    session: Session,
    dataset_id: str,
    *,
    account_id: int,
    role: str | None = None,
) -> DatasetAccessScope:
    """校验单个数据集对指定账号可见，不可见时抛出 HTTP 403 AuthorizationError。"""
    scope = resolve_dataset_access(session, (dataset_id,), account_id=account_id, role=role)[
        dataset_id
    ]
    if not scope.visible:
        raise storage_access_denied(
            "当前账号无权访问该数据集",
            objects=(DiagnosticObject(key="dataset_id", value=dataset_id),),
        )
    return scope


def require_root_readable(
    session: Session,
    root_name: str,
    *,
    account_id: int,
    role: str | None = None,
) -> None:
    """校验成员对指定存储根至少具备读权限（空表或管理员放行）。"""
    if is_acl_enforced_for_member(session, account_id=account_id, role=role) and not can_read_root(
        session, account_id=account_id, root_name=root_name, role=role
    ):
        raise storage_access_denied(
            "当前账号无权读取目标存储根",
            objects=(DiagnosticObject(key="storage_root", value=root_name),),
        )


def require_root_writable(
    session: Session,
    root_name: str,
    *,
    account_id: int,
    role: str | None = None,
) -> None:
    """校验成员对指定存储根具备写入权限（writable=True 且 read_write；空表或管理员放行）。"""
    if is_acl_enforced_for_member(session, account_id=account_id, role=role) and not can_write_root(
        session, account_id=account_id, root_name=root_name, role=role
    ):
        raise storage_access_denied(
            "当前账号无权写入目标存储根",
            objects=(DiagnosticObject(key="storage_root", value=root_name),),
        )


def require_path_readable(
    session: Session,
    path: str | Path,
    *,
    account_id: int,
    role: str | None = None,
) -> None:
    """校验成员对路径所属存储根至少具备读权限（空表或管理员放行，不回显禁访路径）。"""
    if is_acl_enforced_for_member(
        session, account_id=account_id, role=role
    ) and not is_path_readable(session, path, account_id=account_id, role=role):
        raise storage_access_denied("当前账号无权访问目标路径所在存储根")


def require_path_writable(
    session: Session,
    path: str | Path,
    *,
    account_id: int,
    role: str | None = None,
) -> None:
    """校验成员对路径所属存储根具备写入权限（空表或管理员放行，不回显禁访路径）。"""
    if is_acl_enforced_for_member(
        session, account_id=account_id, role=role
    ) and not is_path_writable(session, path, account_id=account_id, role=role):
        raise storage_access_denied("当前账号无权写入目标路径所在存储根")


def _collect_entry_roots(
    session: Session,
    chunk: list[str],
    root_paths: tuple[tuple[str, Path], ...],
    involved_map: dict[str, set[str]],
    any_ref_ids: set[str],
    unreg_ref_ids: set[str],
) -> None:
    """收集 dataset_entries.dataset_roots 中的存储根匹配及未登记引用标记。"""
    entries_stmt = text(
        "SELECT dataset_id, dataset_roots FROM dataset_entries WHERE dataset_id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    for ds_id, raw_roots in session.execute(entries_stmt, {"ids": chunk}).all():
        if not isinstance(ds_id, str):
            continue
        parsed: object = json.loads(raw_roots) if isinstance(raw_roots, str) else raw_roots
        if not isinstance(parsed, list):
            continue
        for item in cast(list[object], parsed):
            if not isinstance(item, str) or not item.strip():
                continue
            any_ref_ids.add(ds_id)
            matched = _match_root_by_path(item, root_paths)
            if matched is not None:
                involved_map.setdefault(ds_id, set()).add(matched)
            else:
                unreg_ref_ids.add(ds_id)


def _record_path_candidates(
    ds_id: str,
    root_name: object,
    candidates: tuple[object, ...],
    registered_names: frozenset[str],
    root_paths: tuple[tuple[str, Path], ...],
    involved_map: dict[str, set[str]],
    unreg_ref_ids: set[str],
) -> None:
    """将单条链接或数据块的登记根名与路径候选归属至已登记根或未登记标记。"""
    bucket = involved_map.setdefault(ds_id, set())
    matched_any = False
    if isinstance(root_name, str) and root_name in registered_names:
        bucket.add(root_name)
        matched_any = True
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            matched = _match_root_by_path(candidate, root_paths)
            if matched is not None:
                bucket.add(matched)
                matched_any = True
            else:
                unreg_ref_ids.add(ds_id)
    if not matched_any:
        unreg_ref_ids.add(ds_id)


def _collect_dataset_root_details(
    session: Session,
    dataset_ids: tuple[str, ...],
    registered_names: frozenset[str],
    root_paths: tuple[tuple[str, Path], ...],
) -> dict[str, tuple[frozenset[str], bool, bool]]:
    """分批扫描索引表，返回每个数据集的 (已登记根集合, 是否含任意路径引用, 是否含未登记路径引用)。"""
    involved_map: dict[str, set[str]] = {}
    any_ref_ids: set[str] = set()
    unreg_ref_ids: set[str] = set()

    links_stmt = text(
        "SELECT e.dataset_id, l.storage_root_name, l.source_path, l.observed_target "
        "FROM dataset_links l "
        "JOIN dataset_entries e ON e.path = l.entry_path "
        "WHERE e.dataset_id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    sources_stmt = text(
        "SELECT e.dataset_id, s.storage_root_name, s.direct_path "
        "FROM dataset_sources s "
        "JOIN dataset_entries e ON e.path = s.entry_path "
        "WHERE e.dataset_id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))

    for offset in range(0, len(dataset_ids), _DATASET_QUERY_CHUNK_SIZE):
        chunk = list(dataset_ids[offset : offset + _DATASET_QUERY_CHUNK_SIZE])
        _collect_entry_roots(session, chunk, root_paths, involved_map, any_ref_ids, unreg_ref_ids)
        for ds_id, root_name, source_path, observed_target in session.execute(
            links_stmt, {"ids": chunk}
        ).all():
            if not isinstance(ds_id, str):
                continue
            any_ref_ids.add(ds_id)
            _record_path_candidates(
                ds_id,
                root_name,
                (source_path, observed_target),
                registered_names,
                root_paths,
                involved_map,
                unreg_ref_ids,
            )
        for ds_id, root_name, direct_path in session.execute(sources_stmt, {"ids": chunk}).all():
            if not isinstance(ds_id, str):
                continue
            any_ref_ids.add(ds_id)
            _record_path_candidates(
                ds_id,
                root_name,
                (direct_path,),
                registered_names,
                root_paths,
                involved_map,
                unreg_ref_ids,
            )

    return {
        ds_id: (
            frozenset(involved_map.get(ds_id, ())),
            ds_id in any_ref_ids,
            ds_id in unreg_ref_ids,
        )
        for ds_id in dataset_ids
    }


def can_read_root(
    session: Session,
    *,
    account_id: int,
    root_name: str,
    role: str | None = None,
) -> bool:
    """判断指定账号是否对某存储根具备读权限。"""
    return effective_permission(session, account_id=account_id, root_name=root_name, role=role) in {
        StoragePermission.READ,
        StoragePermission.READ_WRITE,
    }


def can_write_root(
    session: Session,
    *,
    account_id: int,
    root_name: str,
    role: str | None = None,
) -> bool:
    """判断指定账号是否对某存储根具备写权限。"""
    return (
        effective_permission(session, account_id=account_id, root_name=root_name, role=role)
        is StoragePermission.READ_WRITE
    )


def filter_visible_dataset_ids(
    session: Session,
    dataset_ids: Iterable[str],
    *,
    account_id: int,
    role: str | None = None,
) -> frozenset[str]:
    """按存储根 ACL 彻底隔离过滤可见的数据集编号集合。

    规则：
    - administrator 可见全部输入数据集；
    - 不存在的账号返回空集；
    - member 仅可见「其所有关联已登记存储根均位于 readable_root_names 中」的数据集；
      只要任一链接、数据块或 dataset_roots 落在无权限的已登记存储根下，该数据集对成员完全隐藏；
    - 直接通过原生 SQL 读取数据集索引表，避免反向导入 rdp.jobs。
    """
    requested = tuple(dict.fromkeys(dataset_ids))
    if not requested:
        return frozenset()
    resolved_role = _resolve_role(session, account_id, role)
    if resolved_role is None:
        return frozenset()
    if resolved_role == "administrator":
        return frozenset(requested)

    roots = tuple(session.scalars(select(StorageRootRow)))
    if not roots:
        return frozenset(requested)

    readable = readable_root_names(session, account_id=account_id, role=resolved_role)
    registered_names = frozenset(root.name for root in roots)
    # 按路径层级由深到浅匹配，避免未来出现嵌套边界时误归属。
    root_paths = tuple(
        sorted(
            ((root.name, Path(root.path)) for root in roots),
            key=lambda item: len(item[1].parts),
            reverse=True,
        )
    )
    involved_by_dataset = _collect_dataset_roots(session, requested, registered_names, root_paths)
    return frozenset(
        ds_id for ds_id in requested if involved_by_dataset.get(ds_id, frozenset()) <= readable
    )


def _match_root_by_path(raw_path: object, root_paths: tuple[tuple[str, Path], ...]) -> str | None:
    """按词法绝对路径前缀匹配已登记存储根名，不访问文件系统。"""
    if not isinstance(raw_path, str) or not raw_path.startswith("/") or "\x00" in raw_path:
        return None
    target = Path(raw_path)
    for name, root_path in root_paths:
        if target.is_relative_to(root_path):
            return name
    return None


def _collect_dataset_roots(
    session: Session,
    dataset_ids: tuple[str, ...],
    registered_names: frozenset[str],
    root_paths: tuple[tuple[str, Path], ...],
) -> dict[str, frozenset[str]]:
    """分批扫描索引表，收集每个数据集所涉的全部已登记存储根名。"""
    collected: dict[str, set[str]] = {}
    entries_stmt = text(
        "SELECT dataset_id, dataset_roots FROM dataset_entries WHERE dataset_id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    links_stmt = text(
        "SELECT e.dataset_id, l.storage_root_name, l.source_path, l.observed_target "
        "FROM dataset_links l "
        "JOIN dataset_entries e ON e.path = l.entry_path "
        "WHERE e.dataset_id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    sources_stmt = text(
        "SELECT e.dataset_id, s.storage_root_name, s.direct_path "
        "FROM dataset_sources s "
        "JOIN dataset_entries e ON e.path = s.entry_path "
        "WHERE e.dataset_id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))

    for offset in range(0, len(dataset_ids), _DATASET_QUERY_CHUNK_SIZE):
        chunk = list(dataset_ids[offset : offset + _DATASET_QUERY_CHUNK_SIZE])
        for ds_id, raw_roots in session.execute(entries_stmt, {"ids": chunk}).all():
            if not isinstance(ds_id, str):
                continue
            parsed: object = json.loads(raw_roots) if isinstance(raw_roots, str) else raw_roots
            if isinstance(parsed, list):
                for item in cast(list[object], parsed):
                    matched = _match_root_by_path(item, root_paths)
                    if matched is not None:
                        collected.setdefault(ds_id, set()).add(matched)

        for ds_id, root_name, source_path, observed_target in session.execute(
            links_stmt, {"ids": chunk}
        ).all():
            if not isinstance(ds_id, str):
                continue
            bucket = collected.setdefault(ds_id, set())
            if isinstance(root_name, str) and root_name in registered_names:
                bucket.add(root_name)
            for candidate in (source_path, observed_target):
                matched = _match_root_by_path(candidate, root_paths)
                if matched is not None:
                    bucket.add(matched)

        for ds_id, root_name, direct_path in session.execute(sources_stmt, {"ids": chunk}).all():
            if not isinstance(ds_id, str):
                continue
            bucket = collected.setdefault(ds_id, set())
            if isinstance(root_name, str) and root_name in registered_names:
                bucket.add(root_name)
            matched = _match_root_by_path(direct_path, root_paths)
            if matched is not None:
                bucket.add(matched)

    return {ds_id: frozenset(names) for ds_id, names in collected.items()}


def set_root_permissions(
    session: Session,
    *,
    root_name: str,
    permissions: Mapping[int, StoragePermission],
    updated_by_account_id: int | None,
    now: datetime,
) -> int:
    """批量设置单个存储根对多个账号的权限覆盖（共享调用方写事务）。"""
    utc_now = _utc_moment(now)
    root = session.get(StorageRootRow, root_name)
    if root is None:
        raise invalid_field("storage_root_name", "已登记的存储根名称")
    updated = 0
    for account_id, permission in permissions.items():
        if not root.writable and permission is StoragePermission.READ_WRITE:
            raise invalid_field("permission", "只读存储根不允许授予 read_write 权限")
        if session.get(AccountRow, account_id) is None:
            raise invalid_field("account_id", "存在的账号编号")
        _upsert_permission(
            session,
            account_id=account_id,
            root_name=root_name,
            permission=permission,
            updated_at=utc_now,
            updated_by_account_id=updated_by_account_id,
        )
        updated += 1
    session.flush()
    return updated


def set_account_permissions(
    session: Session,
    *,
    account_id: int,
    permissions: Mapping[str, StoragePermission],
    updated_by_account_id: int | None,
    now: datetime,
) -> int:
    """批量设置单个账号对多个存储根的权限覆盖（共享调用方写事务）。"""
    utc_now = _utc_moment(now)
    if session.get(AccountRow, account_id) is None:
        raise invalid_field("account_id", "存在的账号编号")
    updated = 0
    for root_name, permission in permissions.items():
        root = session.get(StorageRootRow, root_name)
        if root is None:
            raise invalid_field("storage_root_name", "已登记的存储根名称")
        if not root.writable and permission is StoragePermission.READ_WRITE:
            raise invalid_field("permission", "只读存储根不允许授予 read_write 权限")
        _upsert_permission(
            session,
            account_id=account_id,
            root_name=root_name,
            permission=permission,
            updated_at=utc_now,
            updated_by_account_id=updated_by_account_id,
        )
        updated += 1
    session.flush()
    return updated


def initialize_permissions_for_new_account(
    session: Session,
    *,
    account_id: int,
    role: str,
    now: datetime,
    updated_by_account_id: int | None = None,
) -> int:
    """为新建的 member 账号按各存储根的 default_member_permission 写入初始权限行。"""
    utc_now = _utc_moment(now)
    if role != "member":
        return 0
    roots = tuple(session.scalars(select(StorageRootRow).order_by(StorageRootRow.name)))
    created = 0
    for root in roots:
        if session.get(StorageRootPermissionRow, (account_id, root.name)) is not None:
            continue
        perm = _clamp_permission(
            StoragePermission(root.default_member_permission), writable=bool(root.writable)
        )
        session.add(
            StorageRootPermissionRow(
                account_id=account_id,
                storage_root_name=root.name,
                permission=perm.value,
                updated_at=utc_now,
                updated_by_account_id=updated_by_account_id,
            )
        )
        created += 1
    session.flush()
    return created


def initialize_permissions_for_new_root(
    session: Session,
    *,
    root_name: str,
    now: datetime,
    updated_by_account_id: int | None = None,
) -> int:
    """为新建存储根按 default_member_permission 给所有既有 member 账号写入初始权限行。"""
    utc_now = _utc_moment(now)
    root = session.get(StorageRootRow, root_name)
    if root is None:
        raise invalid_field("storage_root_name", "已登记的存储根名称")
    perm = _clamp_permission(
        StoragePermission(root.default_member_permission), writable=bool(root.writable)
    )
    member_ids = tuple(
        session.scalars(
            select(AccountRow.account_id)
            .where(AccountRow.role == "member")
            .order_by(AccountRow.account_id)
        )
    )
    created = 0
    for account_id in member_ids:
        if session.get(StorageRootPermissionRow, (account_id, root_name)) is not None:
            continue
        session.add(
            StorageRootPermissionRow(
                account_id=account_id,
                storage_root_name=root_name,
                permission=perm.value,
                updated_at=utc_now,
                updated_by_account_id=updated_by_account_id,
            )
        )
        created += 1
    session.flush()
    return created


def downgrade_write_permissions_on_readonly(
    session: Session,
    *,
    root_name: str,
    now: datetime,
    updated_by_account_id: int | None = None,
) -> int:
    """将存储根由可写切为只读时，把全部 read_write 权限（含默认权限）降级为 read。

    Returns:
        被降级的 storage_root_permissions 成员记录数。
    """
    utc_now = _utc_moment(now)
    root = session.get(StorageRootRow, root_name)
    if root is None:
        raise invalid_field("storage_root_name", "已登记的存储根名称")
    if root.default_member_permission == StoragePermission.READ_WRITE.value:
        root.default_member_permission = StoragePermission.READ.value
        root.updated_at = utc_now
    rows = tuple(
        session.scalars(
            select(StorageRootPermissionRow).where(
                StorageRootPermissionRow.storage_root_name == root_name,
                StorageRootPermissionRow.permission == StoragePermission.READ_WRITE.value,
            )
        )
    )
    for row in rows:
        row.permission = StoragePermission.READ.value
        row.updated_at = utc_now
        row.updated_by_account_id = updated_by_account_id
    session.flush()
    return len(rows)


def _upsert_permission(
    session: Session,
    *,
    account_id: int,
    root_name: str,
    permission: StoragePermission,
    updated_at: datetime,
    updated_by_account_id: int | None,
) -> None:
    """在当前写事务中插入或更新单条权限记录。"""
    existing = session.get(StorageRootPermissionRow, (account_id, root_name))
    if existing is None:
        session.add(
            StorageRootPermissionRow(
                account_id=account_id,
                storage_root_name=root_name,
                permission=permission.value,
                updated_at=updated_at,
                updated_by_account_id=updated_by_account_id,
            )
        )
    else:
        existing.permission = permission.value
        existing.updated_at = updated_at
        existing.updated_by_account_id = updated_by_account_id
