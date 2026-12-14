"""模型架构与权重仓库的领域模型（领域层，Platform v2 M2-B）。

严格遵守 import-linter 分层边界：不依赖 rdp.jobs、rdp.infra.storage 或 Web 框架。
CheckSpec 保留历史配置与人工清单，自动校验由独立工具统一执行。
"""

from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

# 架构目录状态、架构生命周期、权重分类、磁盘状态、权重状态与 LeRobot 版本枚举。
ArchDirStatus = Literal["pending_create", "ready", "missing", "offline"]
ArchStatus = Literal["active", "retired"]
WeightKind = Literal["base", "pretrain", "posttrain", "teacher", "other"]
WeightDiskStatus = Literal["unchecked", "present", "missing", "offline", "transferring"]
WeightStatus = Literal["active", "archived", "retired"]
LeRobotProfile = Literal[
    "lerobot_0_3",
    "lerobot_0_4",
    "lerobot_0_5",
    "lerobot_0_6_plus",
    "custom",
]

_FROZEN_MODEL = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
_VIEW_MODEL = ConfigDict(frozen=True, extra="forbid")

# 架构 slug 与人工核对项 key 均采用小写稳定标识，禁止特殊字符与空白。
ARCH_SLUG_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
CHECKLIST_KEY_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"


class ManualChecklistItemDef(BaseModel):
    """架构模板定义的一条 L3 人工复核清单条目。"""

    model_config = _FROZEN_MODEL

    key: str = Field(min_length=1, max_length=64, pattern=CHECKLIST_KEY_PATTERN)
    title: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=512)
    required: bool = True


class CheckSpec(BaseModel):
    """模型架构的人工复核清单及历史兼容字段。旧版阈值不参与自动校验。"""

    model_config = _FROZEN_MODEL

    lerobot_profile: LeRobotProfile = "lerobot_0_4"
    allowed_versions: tuple[str, ...] = ("2.1", "3.0")
    forbid_path_whitespace: bool = True
    min_fps: float = Field(default=1.0, gt=0)
    max_fps_warn: float | None = Field(default=60.0, gt=0)
    max_state_dim_warn: int | None = Field(default=32, ge=1)
    require_zero_b_frames: bool = True
    require_scalar_columns_unwrapped: bool = False
    require_v3_tasks_string_index: bool = False
    sample_episodes: int = Field(default=3, ge=1, le=500)
    min_episode_frames_warn: int = Field(default=50, ge=1)
    min_cameras_warn: int = Field(default=3, ge=0)
    wide_aspect_ratio_warn: float = Field(default=2.4, gt=0)
    same_frame_overall_threshold: float = Field(default=0.95, ge=0.0, le=1.0)
    same_frame_dim_threshold: float = Field(default=0.70, ge=0.0, le=1.0)
    range_jump_ratio_warn: float = Field(default=10.0, gt=1.0)
    outlier_abs_warn: float = Field(default=1e4, gt=0)
    max_meta_bytes: int = Field(default=4 * 1024 * 1024, ge=1024, le=64 * 1024 * 1024)
    ffprobe_timeout_s: float = Field(default=15.0, gt=0, le=300.0)
    manual_checklist: tuple[ManualChecklistItemDef, ...] = ()

    @model_validator(mode="after")
    def _validate_checklist_keys(self) -> Self:
        """人工核对答案按 key 保存，同一架构内必须唯一。"""
        seen_keys: set[str] = set()
        for checklist_item in self.manual_checklist:
            if checklist_item.key in seen_keys:
                raise ValueError(f"manual_checklist 中存在重复 key：{checklist_item.key}")
            seen_keys.add(checklist_item.key)
        return self

    def to_storage_dict(self) -> dict[str, object]:
        """导出用于持久化进 check_spec_json 的确定性 JSON 字典。"""
        return self.model_dump(mode="json")


class ModelTemplate(BaseModel):
    """内置预置模型架构模板（供新建架构时一键带入）。"""

    model_config = _VIEW_MODEL

    template_id: str
    slug: str
    name: str
    summary: str
    description: str
    lerobot_profile: LeRobotProfile
    check_spec: CheckSpec


class ModelSettingsView(BaseModel):
    """全局默认模型权重存储配置视图。"""

    model_config = _VIEW_MODEL

    default_storage_root_name: str | None = None
    default_base_rel_dir: str | None = None
    updated_at: AwareDatetime | None = None
    updated_by_account_id: int | None = None


class ModelArchitectureView(BaseModel):
    """模型架构详情视图（包含目录解析路径与可见权重汇总统计）。"""

    model_config = _VIEW_MODEL

    arch_id: int
    slug: str
    name: str
    description: str | None
    storage_root_name: str | None
    base_rel_dir: str | None
    weights_rel_dir: str | None
    effective_weights_rel_dir: str | None
    full_base_path: str | None
    full_weights_path: str | None
    dir_status: ArchDirStatus
    dir_checked_at: AwareDatetime | None
    check_spec: CheckSpec
    spec_version: int
    status: ArchStatus
    weight_count: int = 0
    total_weight_size_bytes: int = 0
    created_by_id: int | None
    created_by_name: str
    created_at: AwareDatetime
    updated_by_id: int | None
    updated_by_name: str
    updated_at: AwareDatetime


class DeleteModelArchitectureResult(BaseModel):
    """删除无关联权重的模型架构后的返回摘要（仅删除平台记录，绝不删除磁盘目录与文件）。"""

    model_config = _VIEW_MODEL

    arch_id: int
    slug: str
    name: str
    deleted_check_count: int = 0


class ModelWeightView(BaseModel):
    """精简模型权重资产视图（支持绑定准入架构或 arch_id=None 的独立通用模型）。"""

    model_config = _VIEW_MODEL

    weight_id: int
    arch_id: int | None = None
    arch_slug: str | None = None
    arch_name: str | None = None
    name: str
    storage_root_name: str
    base_rel_dir: str
    storage_rel_path: str
    full_disk_path: str | None
    size_bytes: int | None
    file_count: int | None
    size_checked_at: AwareDatetime | None
    description: str | None
    weight_kind: WeightKind
    dataset_ids: tuple[str, ...]
    dataset_names: dict[str, str] = Field(default_factory=dict)
    disk_status: WeightDiskStatus
    status: WeightStatus
    created_by_id: int | None
    created_by_name: str
    created_at: AwareDatetime
    updated_by_id: int | None
    updated_by_name: str
    updated_at: AwareDatetime


class ModelWeightListResult(BaseModel):
    """ACL 过滤后的权重台账列表与汇总指标。"""

    model_config = _VIEW_MODEL

    items: tuple[ModelWeightView, ...]
    total_count: int
    total_size_bytes: int


class DatasetModelSummary(BaseModel):
    """供数据集详情页（/datasets/$id）嵌入卡片消费的关联权重摘要。"""

    model_config = _VIEW_MODEL

    dataset_id: str
    weights: tuple[ModelWeightView, ...]
