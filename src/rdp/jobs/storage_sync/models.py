"""存储根一键扫描与动态同步的值对象与作业参数契约（领域层，Platform v2 F1）。

全部模型冻结、拒绝额外字段且不在校验异常中回显原始输入，满足 JobRegistry 登记校验与
OpenAPI 离线导出契约。本模块不访问文件系统、数据库或 Web 框架。
"""

from datetime import datetime
from typing import Final, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from rdp.jobs.navwrite.create_models import validate_data_origin, validate_entry_name
from rdp.jobs.navwrite.policy import DATA_ORIGINS

# 持久化作业类型键与中文显示名（显示名兼作作业日志子目录名，不可含路径分隔符）。
STORAGE_SYNC_SCAN_TYPE: Final = "storage_sync_scan"
STORAGE_SYNC_SCAN_NAME: Final = "扫描存储根同步"
STORAGE_SYNC_APPLY_TYPE: Final = "storage_sync_apply"
STORAGE_SYNC_APPLY_NAME: Final = "应用存储根同步"

# 预览报告文件格式版本与默认保留天数（与 nav-previews 保持一致）。
SYNC_REPORT_FORMAT_VERSION: Final = 1
SYNC_REPORT_RETENTION_DAYS: Final = 7
# 新发现数据集的默认来源，严禁猜测真实采集来源（ADR 0015）。
DEFAULT_NEW_DATA_ORIGIN: Final = "未知"
# 单次同步扫描报告允许携带的条目上界，防止极端目录树撑爆状态目录或响应。
MAX_SYNC_APPLY_ITEMS: Final = 2000

_FROZEN = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

SyncItemKind = Literal[
    "new_dataset",
    "rename_or_replacement",
    "existing_update",
    "suspected_removal",
    "path_migration",
    "unregistered_nav_entry",
]
ContainerMode = Literal["merged", "split"]
RenameMode = Literal["rename", "split_new_and_remove"]
ExistingUpdateKind = Literal["new_subsets", "meta_changed", "partial_missing"]
DiagnosticCategoryKind = Literal[
    "offline_root",
    "skipped_root",
    "in_progress",
    "incomplete",
    "permission_denied",
    "ignored_hit",
    "reserved_dir",
    "weight_dir",
    "unrecognized",
]
ExclusionLayerKind = Literal[
    "system_builtin",
    "root_usage_policy",
    "admin_ignore_rule",
    "storage_probe",
    "format_inspect",
]


class _SyncModel(BaseModel):
    """存储同步领域公共模型基类：不可变、禁止额外键且隐藏错误回显。"""

    model_config = _FROZEN


class StorageSyncScanParams(_SyncModel):
    """发起存储根一键扫描作业的输入参数。

    Attributes:
        root_names: 可选的存储根名称白名单；省略或为 None 时扫描全部活跃的 dataset / mixed 存储根。
    """

    root_names: tuple[str, ...] | None = None

    @field_validator("root_names")
    @classmethod
    def _validate_root_names(cls, values: tuple[str, ...] | None) -> tuple[str, ...] | None:
        """拒绝空数组、空名称与重复名称，避免静默忽略无效范围。"""
        if values is None:
            return None
        if not values:
            raise ValueError("root_names 非空时至少包含一个存储根名称")
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            name = raw.strip()
            if not name or len(name) > 64:
                raise ValueError("存储根名称必须为 1-64 个字符的非空文本")
            if name in seen:
                raise ValueError("root_names 中不允许重复存储根名称")
            seen.add(name)
            cleaned.append(name)
        return tuple(cleaned)


class DetectedFormatInfo(_SyncModel):
    """只读嗅探得到的目录格式与多版本 LeRobot 浅层元信息摘要。"""

    format_kind: str = Field(min_length=1, max_length=64)
    codebase_version: str | None = None
    normalized_version: str | None = None
    robot_type: str | None = None
    fps: float | None = None
    total_episodes: int | None = None
    total_frames: int | None = None
    is_complete: bool = True
    missing_items: tuple[str, ...] = ()
    has_lerobot_06_features: bool = False
    nav_format_key: str | None = None
    nav_format_version: str | None = None


class ContainerSplitOption(_SyncModel):
    """多子集同构容器候选中的单个子数据集条目，用于前端切换整合或拆分。"""

    sub_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=255)
    rel_path: str = Field(min_length=1, max_length=1024)
    abs_path: str = Field(min_length=1, max_length=2048)
    detected_format: DetectedFormatInfo


class NewDatasetCandidate(_SyncModel):
    """发现组 1：存储根上新发现的有效数据集（或同构多子集容器）候选。"""

    item_id: str = Field(min_length=1, max_length=128)
    storage_root_name: str = Field(min_length=1, max_length=64)
    storage_root_path: str = Field(min_length=1, max_length=2048)
    rel_path: str = Field(min_length=1, max_length=1024)
    abs_path: str = Field(min_length=1, max_length=2048)
    suggested_name: str = Field(min_length=1, max_length=255)
    default_data_origin: str = DEFAULT_NEW_DATA_ORIGIN
    detected_format: DetectedFormatInfo
    is_container: bool = False
    default_container_mode: ContainerMode = "merged"
    sub_entries: tuple[ContainerSplitOption, ...] = ()
    default_selected: bool = True
    reason: str = ""


class RenameCandidate(_SyncModel):
    """发现组 2：同存储根内既有数据集确认消失且匹配到新目录的改名/替换候选。"""

    item_id: str = Field(min_length=1, max_length=128)
    dataset_id: str = Field(min_length=1, max_length=128)
    existing_dataset_name: str = Field(min_length=1, max_length=255)
    canonical_entry_path: str = Field(min_length=1, max_length=1024)
    storage_root_name: str = Field(min_length=1, max_length=64)
    old_paths: tuple[str, ...] = Field(min_length=1)
    new_rel_path: str = Field(min_length=1, max_length=1024)
    new_abs_path: str = Field(min_length=1, max_length=2048)
    new_dir_name: str = Field(min_length=1, max_length=255)
    detected_format: DetectedFormatInfo
    sub_entries: tuple[ContainerSplitOption, ...] = ()
    similarity_score: float = Field(ge=0.0, le=1.0)
    match_reason: str = ""
    default_rename_mode: RenameMode = "rename"
    default_selected: bool = True
    expected_link_targets: tuple[str, ...] = ()


class ExistingUpdateCandidate(_SyncModel):
    """发现组 3：既有数据集的新增子集、元信息变更或部分链接丢失候选。"""

    item_id: str = Field(min_length=1, max_length=128)
    dataset_id: str = Field(min_length=1, max_length=128)
    dataset_name: str = Field(min_length=1, max_length=255)
    canonical_entry_path: str = Field(min_length=1, max_length=1024)
    storage_root_name: str = Field(min_length=1, max_length=64)
    update_kinds: tuple[ExistingUpdateKind, ...] = Field(min_length=1)
    added_subsets: tuple[ContainerSplitOption, ...] = ()
    missing_links: tuple[str, ...] = ()
    surviving_links: tuple[str, ...] = ()
    missing_sources: tuple[str, ...] | None = None
    dead_subtask_source_ids: tuple[str, ...] | None = None
    source_version_updates: dict[str, str] | None = None
    repointed_prefixes: dict[str, str] | None = None
    meta_changes: tuple[str, ...] = ()
    detected_format: DetectedFormatInfo | None = None
    default_selected: bool = True
    summary: str = ""
    expected_link_targets: tuple[str, ...] = ()


class SuspectedRemovalCandidate(_SyncModel):
    """发现组 4：在线存储根上全部关联数据确认消失的疑似整库移除候选（默认绝不勾选）。"""

    item_id: str = Field(min_length=1, max_length=128)
    dataset_id: str = Field(min_length=1, max_length=128)
    dataset_name: str = Field(min_length=1, max_length=255)
    canonical_entry_path: str = Field(min_length=1, max_length=1024)
    format_entry_paths: tuple[str, ...] = ()
    storage_root_names: tuple[str, ...] = Field(min_length=1)
    missing_paths: tuple[str, ...] = Field(min_length=1)
    removed_target_dir: str = Field(min_length=1, max_length=1024)
    default_selected: bool = False
    reason: str = ""
    expected_link_targets: tuple[str, ...] = ()


class PathMigrationCandidate(_SyncModel):
    """发现组 5：由 F3 待处理路径迁移单折叠生成的批量改指向候选。"""

    item_id: str = Field(min_length=1, max_length=128)
    migration_id: int = Field(strict=True, ge=1)
    dataset_id: str = Field(min_length=1, max_length=128)
    dataset_name: str = Field(min_length=1, max_length=255)
    canonical_entry_path: str = Field(min_length=1, max_length=1024)
    storage_root_name: str = Field(min_length=1, max_length=64)
    old_root_path: str = Field(min_length=1, max_length=2048)
    new_root_path: str = Field(min_length=1, max_length=2048)
    old_paths: tuple[str, ...] = Field(min_length=1)
    new_paths: tuple[str, ...] = Field(min_length=1)
    default_selected: bool = True
    summary: str = ""
    expected_link_targets: tuple[str, ...] = ()


class UnregisteredNavCandidate(_SyncModel):
    """导航层顶层未登记目录或文件（TOP_LEVEL_UNREGISTERED），手动勾选后安全移入 已移除/。"""

    item_id: str = Field(min_length=1, max_length=128)
    entry_name: str = Field(min_length=1, max_length=255)
    entry_kind: Literal["directory", "symlink", "file"]
    removed_target_path: str = Field(min_length=1, max_length=1024)
    default_selected: bool = False


class ScanDiagnosticItem(_SyncModel):
    """发现组 6：离线根、在途目录、不完整目录、权限受限与命中忽略/权重/保留规则的诊断项。"""

    category: DiagnosticCategoryKind
    storage_root_name: str = Field(min_length=1, max_length=64)
    rel_path: str | None = None
    abs_path: str | None = None
    layer: ExclusionLayerKind | None = None
    reason: str = Field(min_length=1, max_length=512)
    detail: str | None = None
    missing_items: tuple[str, ...] = ()


class ScannedRootSummary(_SyncModel):
    """单个存储根在本次扫描中的在线状态与跳过说明。"""

    name: str = Field(min_length=1, max_length=64)
    path: str = Field(min_length=1, max_length=2048)
    usage_kind: str = Field(min_length=1, max_length=32)
    online: bool
    skipped: bool = False
    skip_reason: str | None = None
    offline_reason: str | None = None


class StorageSyncReportSummary(_SyncModel):
    """扫描预览报告各分组数量汇总，便于前端角标与顶部概览直接展示。"""

    scanned_root_count: int = Field(default=0, ge=0)
    online_root_count: int = Field(default=0, ge=0)
    offline_root_count: int = Field(default=0, ge=0)
    skipped_root_count: int = Field(default=0, ge=0)
    new_dataset_count: int = Field(default=0, ge=0)
    rename_count: int = Field(default=0, ge=0)
    existing_update_count: int = Field(default=0, ge=0)
    suspected_removal_count: int = Field(default=0, ge=0)
    path_migration_count: int = Field(default=0, ge=0)
    diagnostic_count: int = Field(default=0, ge=0)
    in_progress_count: int = Field(default=0, ge=0)
    incomplete_count: int = Field(default=0, ge=0)
    permission_denied_count: int = Field(default=0, ge=0)
    ignored_hit_count: int = Field(default=0, ge=0)


class StorageSyncPreviewReport(_SyncModel):
    """阶段一只读扫描生成的完整冻结预览报告（6 组发现项 + 存储根状态 + 汇总统计）。"""

    format_version: Literal[1] = SYNC_REPORT_FORMAT_VERSION
    scan_job_id: int = Field(strict=True, ge=1)
    nav_root: str = Field(min_length=1, max_length=2048)
    created_at: AwareDatetime
    scanned_roots: tuple[ScannedRootSummary, ...] = ()
    offline_roots: tuple[str, ...] = ()
    new_datasets: tuple[NewDatasetCandidate, ...] = ()
    renames_or_replacements: tuple[RenameCandidate, ...] = ()
    existing_updates: tuple[ExistingUpdateCandidate, ...] = ()
    suspected_removals: tuple[SuspectedRemovalCandidate, ...] = ()
    path_migrations: tuple[PathMigrationCandidate, ...] = ()
    unregistered_nav_entries: tuple[UnregisteredNavCandidate, ...] | None = None
    diagnostics: tuple[ScanDiagnosticItem, ...] = ()
    summary: StorageSyncReportSummary


class ApplyItemSelection(_SyncModel):
    """管理员在阶段二提交的单条勾选与覆盖配置。"""

    item_id: str = Field(strict=True, min_length=1, max_length=128)
    kind: SyncItemKind
    dataset_name: str | None = Field(default=None, strict=True, min_length=1, max_length=255)
    data_origin: str | None = Field(default=None, strict=True, min_length=1, max_length=32)
    container_mode: ContainerMode | None = None
    rename_mode: RenameMode | None = None
    tasks: tuple[str, ...] | None = None
    robot_model: str | None = Field(default=None, strict=True, max_length=128)
    scene: tuple[str, ...] | None = None
    link_name: str | None = Field(default=None, strict=True, min_length=1, max_length=255)

    @field_validator("dataset_name", "link_name")
    @classmethod
    def _validate_single_component_name(cls, value: str | None) -> str | None:
        """覆盖数据集名或链接名必须满足导航层单层安全目录分量规则。"""
        if value is None:
            return None
        return validate_entry_name(value)

    @field_validator("data_origin")
    @classmethod
    def _validate_origin(cls, value: str | None) -> str | None:
        """数据来源覆盖值必须落在平台登记的中文来源枚举内。"""
        if value is None:
            return None
        return validate_data_origin(value)

    @field_validator("tasks", "scene")
    @classmethod
    def _validate_tag_tuple(cls, values: tuple[str, ...] | None) -> tuple[str, ...] | None:
        """去首尾空白、去重保序并拒绝空项，避免无效标签写入数据集信息。"""
        if values is None:
            return None
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            item = raw.strip()
            if not item or "\x00" in item:
                raise ValueError("标签不得为空或包含 NUL 字符")
            if item not in seen:
                seen.add(item)
                cleaned.append(item)
        return tuple(cleaned)


class StorageSyncApplyParams(_SyncModel):
    """阶段二提交存储同步应用作业的参数契约。

    Attributes:
        scan_job_id: 产生预览报告的成功扫描作业正编号。
        items: 管理员最终勾选并确认应用的条目清单（至少 1 项且 item_id 不可重复）。
        batch_data_origin: 可选顶部“批量设置数据来源”覆盖值，作用于未单独指定 data_origin 的新增项。
    """

    scan_job_id: int = Field(strict=True, ge=1)
    items: tuple[ApplyItemSelection, ...] = Field(min_length=1, max_length=MAX_SYNC_APPLY_ITEMS)
    batch_data_origin: str | None = Field(default=None, strict=True, min_length=1, max_length=32)

    @field_validator("batch_data_origin")
    @classmethod
    def _validate_batch_origin(cls, value: str | None) -> str | None:
        """批量来源覆盖值必须属于 DATA_ORIGINS。"""
        if value is None:
            return None
        if value not in DATA_ORIGINS:
            raise ValueError("批量数据来源未登记")
        return value

    @field_validator("items")
    @classmethod
    def _validate_unique_items(
        cls, values: tuple[ApplyItemSelection, ...]
    ) -> tuple[ApplyItemSelection, ...]:
        """同一扫描条目在单次应用请求中只能勾选一次。"""
        seen: set[str] = set()
        for item in values:
            if item.item_id in seen:
                raise ValueError("勾选项中存在重复的 item_id")
            seen.add(item.item_id)
        return values


def build_report_summary(
    *,
    scanned_roots: tuple[ScannedRootSummary, ...],
    new_datasets: tuple[NewDatasetCandidate, ...],
    renames_or_replacements: tuple[RenameCandidate, ...],
    existing_updates: tuple[ExistingUpdateCandidate, ...],
    suspected_removals: tuple[SuspectedRemovalCandidate, ...],
    path_migrations: tuple[PathMigrationCandidate, ...],
    diagnostics: tuple[ScanDiagnosticItem, ...],
) -> StorageSyncReportSummary:
    """从各分组元组确定性投影统计计数，保证摘要与明细永不漂移。"""
    return StorageSyncReportSummary(
        scanned_root_count=len(scanned_roots),
        online_root_count=sum(1 for root in scanned_roots if root.online and not root.skipped),
        offline_root_count=sum(1 for root in scanned_roots if not root.online and not root.skipped),
        skipped_root_count=sum(1 for root in scanned_roots if root.skipped),
        new_dataset_count=len(new_datasets),
        rename_count=len(renames_or_replacements),
        existing_update_count=len(existing_updates),
        suspected_removal_count=len(suspected_removals),
        path_migration_count=len(path_migrations),
        diagnostic_count=len(diagnostics),
        in_progress_count=sum(1 for item in diagnostics if item.category == "in_progress"),
        incomplete_count=sum(1 for item in diagnostics if item.category == "incomplete"),
        permission_denied_count=sum(
            1 for item in diagnostics if item.category == "permission_denied"
        ),
        ignored_hit_count=sum(1 for item in diagnostics if item.category == "ignored_hit"),
    )


def report_is_expired(created_at: datetime, now: datetime) -> bool:
    """判断扫描报告是否超过保留期；时钟回拨按零经过时长容忍。"""
    elapsed_s = max(0.0, (now - created_at).total_seconds())
    return elapsed_s > SYNC_REPORT_RETENTION_DAYS * 86400
