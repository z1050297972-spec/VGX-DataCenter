"""存储根一键扫描与动态同步的 HTTP 请求与响应模型（入口层，Platform v2 F1）。

全部模型冻结并拒绝多余字段；作业编号遵循平台统一 AccountId 十进制文本协议，
避免浏览器丢失 64 位整数精度。不直接导入任何导航层写入执行模块。
"""

from pydantic import BaseModel, ConfigDict, Field, field_validator

from rdp.api.account_schemas import AccountId
from rdp.api.job_schemas import JobResponse
from rdp.jobs.navwrite.policy import DATA_ORIGINS
from rdp.jobs.storage_sync.models import (
    MAX_SYNC_APPLY_ITEMS,
    ApplyItemSelection,
    StorageSyncPreviewReport,
)


class _StorageSyncPayload(BaseModel):
    """存储同步 HTTP 载荷基类：不可变、拒绝未知键且不在校验报错中回显输入。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class StorageSyncScanRequest(_StorageSyncPayload):
    """POST /api/storage-sync/scan 请求体。

    Attributes:
        root_names: 可选存储根名称列表；省略或为 null 时扫描全部活跃的 dataset / mixed 存储根。
    """

    root_names: tuple[str, ...] | None = None

    @field_validator("root_names")
    @classmethod
    def _validate_root_names(cls, values: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if values is None:
            return None
        if not values:
            raise ValueError("root_names 非空时至少指定一个存储根")
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            name = raw.strip()
            if not name or len(name) > 64:
                raise ValueError("存储根名称必须为 1-64 字符非空文本")
            if name in seen:
                raise ValueError("root_names 中不允许重复名称")
            seen.add(name)
            cleaned.append(name)
        return tuple(cleaned)


class StorageSyncScanResultResponse(_StorageSyncPayload):
    """GET /api/storage-sync/scans/latest 与 /{job_id} 响应体。"""

    job: JobResponse | None = None
    report: StorageSyncPreviewReport | None = None
    report_available: bool = False
    report_error: str | None = None


class StorageSyncApplyRequest(_StorageSyncPayload):
    """POST /api/storage-sync/apply 请求体。"""

    scan_job_id: AccountId
    items: tuple[ApplyItemSelection, ...] = Field(min_length=1, max_length=MAX_SYNC_APPLY_ITEMS)
    batch_data_origin: str | None = Field(default=None, strict=True, min_length=1, max_length=32)

    @field_validator("batch_data_origin")
    @classmethod
    def _validate_batch_origin(cls, value: str | None) -> str | None:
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
        seen: set[str] = set()
        for item in values:
            if item.item_id in seen:
                raise ValueError("勾选项中存在重复的 item_id")
            seen.add(item.item_id)
        return values
