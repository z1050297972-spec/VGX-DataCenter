"""模型架构与权重仓库 HTTP 请求与响应 Schema（入口层，M2-B）。

复用领域层 rdp.models.schemas 的只读视图模型与作业层 WeightsScanSnapshot，
统一启用 frozen + extra=forbid，请求模型启用 hide_input_in_errors=True。
"""

from pydantic import BaseModel, ConfigDict, Field

from rdp.api.job_schemas import JobResponse
from rdp.jobs.model_registry.weights_scan import WeightsScanSnapshot
from rdp.models.schemas import (
    ARCH_SLUG_PATTERN,
    CheckSpec,
    ModelArchitectureView,
    ModelTemplate,
    WeightDiskStatus,
    WeightKind,
    WeightStatus,
)

_REQUEST_CONFIG = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
_RESPONSE_CONFIG = ConfigDict(frozen=True, extra="forbid")


class ModelTemplatesResponse(BaseModel):
    """内置模型架构预设模板列表响应。"""

    model_config = _RESPONSE_CONFIG

    items: tuple[ModelTemplate, ...]


class UpdateModelSettingsRequest(BaseModel):
    """管理员更新全局默认模型权重存储配置请求体。"""

    model_config = _REQUEST_CONFIG

    default_storage_root_name: str | None = Field(default=None, max_length=64)
    default_base_rel_dir: str | None = Field(default=None, max_length=512)


class ModelArchitecturesResponse(BaseModel):
    """模型架构列表响应。"""

    model_config = _RESPONSE_CONFIG

    items: tuple[ModelArchitectureView, ...]


class CreateArchitectureRequest(BaseModel):
    """管理员创建模型架构请求体（支持空白、从预置模板或克隆已有架构）。"""

    model_config = _REQUEST_CONFIG

    slug: str = Field(min_length=1, max_length=64, pattern=ARCH_SLUG_PATTERN)
    name: str = Field(min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=2000)
    storage_root_name: str | None = Field(default=None, max_length=64)
    base_rel_dir: str | None = Field(default=None, max_length=512)
    weights_rel_dir: str | None = Field(default=None, max_length=512)
    inherit_default_storage: bool = True
    template_id: str | None = Field(default=None, max_length=64)
    clone_from_arch_id: int | None = Field(default=None, strict=True, ge=1)
    check_spec: CheckSpec | None = None


class UpdateArchitectureRequest(BaseModel):
    """管理员更新模型架构请求体；未传字段保持原值。"""

    model_config = _REQUEST_CONFIG

    name: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=2000)
    storage_root_name: str | None = Field(default=None, max_length=64)
    base_rel_dir: str | None = Field(default=None, max_length=512)
    weights_rel_dir: str | None = Field(default=None, max_length=512)
    check_spec: CheckSpec | None = None


class ListWeightsQuery(BaseModel):
    """权重台账列表 GET 查询参数模型。"""

    model_config = _REQUEST_CONFIG

    arch_id: int | None = Field(default=None, ge=1)
    standalone_only: bool = False
    weight_kind: WeightKind | None = None
    disk_status: WeightDiskStatus | None = None
    status: WeightStatus | None = None
    storage_root_name: str | None = Field(default=None, max_length=64)
    search: str | None = Field(default=None, max_length=128)


class CreateWeightRequest(BaseModel):
    """手动登记或占位模型权重请求体（支持绑定准入架构或 arch_id=None 的独立通用模型）。"""

    model_config = _REQUEST_CONFIG

    arch_id: int | None = Field(default=None, strict=True, ge=1)
    storage_root_name: str | None = Field(default=None, max_length=64)
    base_rel_dir: str | None = Field(default=None, max_length=512)
    name: str = Field(min_length=1, max_length=64)
    storage_rel_path: str = Field(min_length=1, max_length=240)
    description: str | None = Field(default=None, max_length=2000)
    weight_kind: WeightKind = "other"
    dataset_ids: tuple[str, ...] = ()


class UpdateWeightRequest(BaseModel):
    """编辑模型权重元数据请求体；未传字段保持原值，显式传 arch_id=null 可解绑为独立模型。"""

    model_config = _REQUEST_CONFIG

    arch_id: int | None = Field(default=None, strict=True, ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=2000)
    weight_kind: WeightKind | None = None
    dataset_ids: tuple[str, ...] | None = None
    status: WeightStatus | None = None


class SetWeightStatusRequest(BaseModel):
    """切换权重归档/停用/恢复状态请求体（不删除磁盘文件）。"""

    model_config = _REQUEST_CONFIG

    status: WeightStatus


class ScanModelWeightsRequest(BaseModel):
    """发起模型架构权重一级目录扫描作业请求体。"""

    model_config = _REQUEST_CONFIG

    auto_register: bool = False
    default_weight_kind: WeightKind = "other"


class ScanStandaloneWeightsRequest(BaseModel):
    """发起独立通用模型（不绑定准入架构）一级权重目录扫描作业请求体。"""

    model_config = _REQUEST_CONFIG

    storage_root_name: str | None = Field(default=None, max_length=64)
    base_rel_dir: str | None = Field(default=None, max_length=512)
    auto_register: bool = False
    default_weight_kind: WeightKind = "other"


class LatestWeightsScanResponse(BaseModel):
    """最近一次架构或独立模型目录权重扫描作业与未登记一级候选目录快照响应。"""

    model_config = _RESPONSE_CONFIG

    arch_id: int | None = None
    storage_root_name: str | None = None
    base_rel_dir: str | None = None
    job: JobResponse | None = None
    snapshot: WeightsScanSnapshot | None = None
