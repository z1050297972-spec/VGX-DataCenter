"""存储根查询、管理、5 项路径探针与权限配置 HTTP 声明（入口层）。

只读列表接口保留全部原有字段与必填契约，绝不暴露原始 uuid/nfs_export 或挂载表原文；
管理员专属的宿主机挂载列举、5 项路径探针与影响评估端点再返回挂载指纹用于管理决策。
"""

from datetime import timedelta
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from rdp.infra.ids import JOB_TYPE_KEY_PATTERN
from rdp.infra.storage import OFFLINE_REASON_LABELS, OfflineReason, ProbeItemStatus
from rdp.storage_access.models import PathMigrationStatus, StoragePermission, StorageUsageKind


class StorageRootResponse(BaseModel):
    """页面上的单根状态与管理摘要，时间由服务器提供。

    Attributes:
        name: 配置里的稳定名字。
        path: 登记绝对路径的文本，不表示 Web 已访问目录。
        writable: 平台许可，True 显示可写，False 显示只读。
        online: 此次挂载身份核对是否通过。
        reason: 在线为 None，离线为三种 OfflineReason 之一；本 GET 不产生 timeout。
        checked_at: aware UTC 检查结束时刻，浏览器仅在展示时转本地时间。
        usage_kind: 存储根用途（dataset / model_weights / mixed）。
        mount_point: 绑定的独立或祖先挂载点路径；本地系统盘目录为 None。
        default_member_permission: 该根针对新建普通成员的默认权限。
        effective_permission: 当前登录账号对该根的最终生效权限。
        mount_kind: 挂载识别类型摘要（ext4 / nfs / local），不泄露原始 UUID 或 NFS 来源。
        has_pending_path_migration: 是否存在待处理的路径迁移提醒。
        pending_migration_old_path: 待处理路径迁移的原始路径。
        pending_migration_new_path: 待处理路径迁移的新路径。
        scan_ignore_count: 该存储根下当前登记的动态扫描忽略项数量。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str
    path: str
    writable: bool
    online: bool
    reason: OfflineReason | None = Field(
        json_schema_extra={
            "x-display-labels": {
                reason.value: label for reason, label in OFFLINE_REASON_LABELS.items()
            }
        }
    )
    checked_at: AwareDatetime
    usage_kind: StorageUsageKind = StorageUsageKind.DATASET
    mount_point: str | None = None
    default_member_permission: StoragePermission = StoragePermission.READ
    effective_permission: StoragePermission = StoragePermission.READ
    mount_kind: Literal["ext4", "nfs", "local"] = "local"
    has_pending_path_migration: bool = False
    pending_migration_old_path: str | None = None
    pending_migration_new_path: str | None = None
    scan_ignore_count: int = 0

    @model_validator(mode="after")
    def validate_status(self) -> Self:
        """拒绝在线标志与离线原因自相矛盾的服务端响应。"""
        if self.online != (self.reason is None):
            raise ValueError("在线标志与离线原因不一致")
        if self.checked_at.utcoffset() != timedelta(0):
            raise ValueError("检查时刻须为UTC")
        return self


class StorageRootsResponse(BaseModel):
    """按配置顺序返回存储根列表，不分页、不缓存。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    items: tuple[StorageRootResponse, ...]


class HostMountResponse(BaseModel):
    """管理员视角下的单个宿主机外部挂载点摘要。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    mount_point: str
    filesystem: str
    source: str
    mount_kind: Literal["ext4", "nfs"]
    uuid: str | None
    nfs_export: str | None
    read_only: bool
    is_autofs_stacked: bool
    registered_roots: tuple[str, ...] = ()


class HostMountsResponse(BaseModel):
    """宿主机全部外部 ext4/nfs/nfs4 挂载点列表。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    items: tuple[HostMountResponse, ...]


class StorageProbeRequest(BaseModel):
    """管理员发起 5 项只读挂载路径检测的请求体。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    path: str = Field(min_length=1, max_length=1024)
    writable: bool = False
    exclude_root_name: str | None = Field(default=None, min_length=1, max_length=64)


class ProbeCheckItemResponse(BaseModel):
    """5 项挂载路径探针的单条红/黄/绿/跳过检查结果。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    key: Literal["exists", "mount_identity", "mount_health", "writable", "path_conflict"]
    label: str
    status: ProbeItemStatus
    message: str
    hint: str | None = None


class StorageProbeResponse(BaseModel):
    """5 项只读挂载路径检测响应，支持一键带入添加/编辑表单。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    path: str
    normalized_path: str
    checks: tuple[ProbeCheckItemResponse, ...]
    overall_status: Literal["pass", "warn", "fail"]
    mount_kind: Literal["ext4", "nfs", "local"]
    mount_point: str | None
    uuid: str | None
    nfs_export: str | None
    is_subdirectory: bool
    is_autofs_stacked: bool
    is_read_only_mount: bool
    requires_local_dir_ack: bool
    can_submit: bool


class ActiveRootJobResponse(BaseModel):
    """占用存储根的活跃作业条目。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    job_id: str
    job_type: str
    status: str


class ModelArchitectureRefResponse(BaseModel):
    """引用存储根的模型架构摘要。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    arch_id: int
    slug: str
    name: str
    status: str


class ModelWeightRefResponse(BaseModel):
    """引用存储根的模型权重摘要（独立模型 arch_id 为 None）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    weight_id: int
    arch_id: int | None = None
    name: str
    status: str


class PendingPathMigrationResponse(BaseModel):
    """存储根待处理或已解决的路径迁移单响应。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    migration_id: int
    storage_root_name: str
    old_path: str
    new_path: str
    status: PathMigrationStatus
    created_at: AwareDatetime
    resolved_at: AwareDatetime | None


class StorageRootImpactResponse(BaseModel):
    """编辑或解绑存储根前的管理员专属实时影响评估。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    root_name: str
    path: str
    mount_point: str | None
    mount_kind: Literal["ext4", "nfs", "local"]
    uuid: str | None
    nfs_export: str | None
    writable: bool
    usage_kind: StorageUsageKind
    default_member_permission: StoragePermission
    active_jobs: tuple[ActiveRootJobResponse, ...]
    affected_dataset_ids: tuple[str, ...]
    affected_dataset_count: int
    model_architectures: tuple[ModelArchitectureRefResponse, ...]
    model_weights: tuple[ModelWeightRefResponse, ...]
    write_member_count: int
    scan_ignore_count: int
    pending_migration: PendingPathMigrationResponse | None
    can_delete: bool
    delete_block_reasons: tuple[str, ...]


class CreateStorageRootRequest(BaseModel):
    """管理员新增存储根请求体。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    name: str = Field(min_length=1, max_length=64, pattern=f"^{JOB_TYPE_KEY_PATTERN}$")
    path: str = Field(min_length=1, max_length=1024)
    mount_point: str | None = Field(default=None, max_length=1024)
    uuid: str | None = Field(default=None, max_length=64)
    nfs_export: str | None = Field(default=None, max_length=512)
    writable: bool = False
    usage_kind: StorageUsageKind = StorageUsageKind.DATASET
    default_member_permission: StoragePermission = StoragePermission.READ
    member_permissions: dict[str, StoragePermission] | None = None
    acknowledge_local_dir: bool | None = None


class UpdateStorageRootRequest(BaseModel):
    """管理员编辑存储根请求体；未传字段保持原值，显式传 null 可清空对应挂载身份。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    path: str | None = Field(default=None, min_length=1, max_length=1024)
    mount_point: str | None = Field(default=None, max_length=1024)
    uuid: str | None = Field(default=None, max_length=64)
    nfs_export: str | None = Field(default=None, max_length=512)
    writable: bool | None = None
    usage_kind: StorageUsageKind | None = None
    default_member_permission: StoragePermission | None = None
    confirm_root_name: str | None = Field(default=None, max_length=64)
    acknowledge_local_dir: bool | None = None


class StorageRootMutationResponse(BaseModel):
    """新增或编辑存储根的提交结果，附带自动触发的 dataset_rescan 作业编号与联动摘要。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    root: StorageRootResponse
    rescan_job_id: str | None = None
    downgraded_member_count: int = 0
    pending_migration: PendingPathMigrationResponse | None = None


class DeleteStorageRootResponse(BaseModel):
    """解绑存储根的响应结果（仅解绑平台登记，不删除磁盘文件）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    deleted_name: str
    affected_dataset_count: int
    rescan_job_id: str | None = None


class RootPermissionEntryResponse(BaseModel):
    """按存储根视角展示的单账号权限条目。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    account_id: str
    login_name: str
    display_name: str
    role: str
    status: str
    permission: StoragePermission
    explicit_permission: StoragePermission | None
    updated_at: AwareDatetime | None
    updated_by_account_id: str | None


class RootPermissionsResponse(BaseModel):
    """按存储根视角的全量账号权限配置。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    storage_root_name: str
    writable: bool
    default_member_permission: StoragePermission
    items: tuple[RootPermissionEntryResponse, ...]


class UpdateRootPermissionsRequest(BaseModel):
    """按存储根批量更新成员权限请求体（键为账号编号十进制文本）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    permissions: dict[str, StoragePermission]


class AccountStoragePermissionEntryResponse(BaseModel):
    """按账号视角展示的单存储根权限条目。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    storage_root_name: str
    path: str
    writable: bool
    usage_kind: StorageUsageKind
    default_member_permission: StoragePermission
    permission: StoragePermission
    explicit_permission: StoragePermission | None
    updated_at: AwareDatetime | None
    updated_by_account_id: str | None


class AccountStoragePermissionsResponse(BaseModel):
    """按账号视角的全量存储根权限配置。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    account_id: str
    login_name: str
    display_name: str
    role: str
    items: tuple[AccountStoragePermissionEntryResponse, ...]


class UpdateAccountStoragePermissionsRequest(BaseModel):
    """按账号批量更新各存储根权限请求体（键为存储根稳定名称）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    permissions: dict[str, StoragePermission]


class ScanIgnoreEntryResponse(BaseModel):
    """单条动态扫描忽略相对路径响应。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    ignore_id: int
    storage_root_name: str
    rel_path: str
    created_at: AwareDatetime
    created_by_account_id: str | None


class ScanIgnoresResponse(BaseModel):
    """某存储根下全部动态扫描忽略项列表。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    storage_root_name: str
    items: tuple[ScanIgnoreEntryResponse, ...]


class CreateScanIgnoreRequest(BaseModel):
    """新增一条动态扫描忽略相对路径请求体。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    rel_path: str = Field(min_length=1, max_length=1024)
