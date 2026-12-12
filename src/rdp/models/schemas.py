"""模型架构、权重仓库、准入矩阵与清单导出的领域模型（领域层，Platform v2 M2-B）。

严格遵守 import-linter 分层边界：不依赖 rdp.jobs、rdp.infra.storage 或 Web 框架。
CheckSpec 中的全部 L1/L2 阈值参数与 rdp.jobs._lerobot_inspect.SubsetInspectSpec 字段一一对应，
保证配置校验在领域层即可闭环，Worker 执行时无损映射。
"""

import hashlib
import json
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, model_validator

# 架构目录状态、架构生命周期、权重分类、磁盘状态、权重状态、自动结论、人工决策与新鲜度枚举。
ArchDirStatus = Literal["pending_create", "ready", "missing", "offline"]
ArchStatus = Literal["active", "retired"]
WeightKind = Literal["base", "pretrain", "posttrain", "teacher", "other"]
WeightDiskStatus = Literal["unchecked", "present", "missing", "offline", "transferring"]
WeightStatus = Literal["active", "archived", "retired"]
AutoVerdict = Literal["unchecked", "pass", "partial_pass", "warning", "fail", "error"]
PipelineDecision = Literal["pending_review", "ready", "needs_adaptation", "rejected"]
FreshnessStatus = Literal[
    "unchecked",
    "fresh",
    "stale_data",
    "stale_spec",
    "stale_both",
    "dataset_removed",
]
LeRobotProfile = Literal[
    "lerobot_0_3",
    "lerobot_0_4",
    "lerobot_0_5",
    "lerobot_0_6_plus",
    "custom",
]
ManualCheckStatus = Literal["pending", "pass", "warn", "fail", "na"]

_FROZEN_MODEL = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
_VIEW_MODEL = ConfigDict(frozen=True, extra="forbid")

# 架构 slug 与人工核对项 key 均采用小写稳定标识，禁止特殊字符与空白。
ARCH_SLUG_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
CHECKLIST_KEY_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"


def normalize_lerobot_version(raw: str) -> str:
    """规范化版本号文本（去首尾空白与可选前导 v/V），例如 'v2.1' -> '2.1'。"""
    cleaned = raw.strip()
    if len(cleaned) > 1 and cleaned[0] in ("v", "V"):
        return cleaned[1:]
    return cleaned


class ManualChecklistItemDef(BaseModel):
    """架构模板定义的一条 L3 人工复核清单条目。"""

    model_config = _FROZEN_MODEL

    key: str = Field(min_length=1, max_length=64, pattern=CHECKLIST_KEY_PATTERN)
    title: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=512)
    required: bool = True


class CheckSpec(BaseModel):
    """模型架构三层准入检测规范（持久化于 model_architectures.check_spec_json）。

    L1/L2 阈值字段与 rdp.jobs._lerobot_inspect.SubsetInspectSpec 保持严格一一对应。
    """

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
    def _validate_consistency(self) -> Self:
        """规范化允许版本列表并校验人工核对项 key 唯一性及帧率上下限。"""
        if not self.allowed_versions:
            raise ValueError("allowed_versions 至少需要指定一个允许的 LeRobot 版本")
        normalized: list[str] = []
        seen_versions: set[str] = set()
        for item in self.allowed_versions:
            ver = normalize_lerobot_version(item)
            if not ver or len(ver) > 32 or any(ch.isspace() for ch in ver):
                raise ValueError(f"非法版本声明：{item!r}")
            if ver not in seen_versions:
                seen_versions.add(ver)
                normalized.append(ver)
        object.__setattr__(self, "allowed_versions", tuple(normalized))

        if self.max_fps_warn is not None and self.max_fps_warn < self.min_fps:
            raise ValueError("max_fps_warn 不得小于 min_fps")

        seen_keys: set[str] = set()
        for checklist_item in self.manual_checklist:
            if checklist_item.key in seen_keys:
                raise ValueError(f"manual_checklist 中存在重复 key：{checklist_item.key}")
            seen_keys.add(checklist_item.key)
        return self

    def to_storage_dict(self) -> dict[str, object]:
        """导出用于持久化进 check_spec_json 的确定性 JSON 字典。"""
        return self.model_dump(mode="json")

    def canonical_sha256(self) -> str:
        """计算规范化 JSON 摘要，用于判断编辑架构时检测规则是否真正变化。"""
        encoded = json.dumps(
            self.to_storage_dict(), ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class ManualChecklistAnswer(BaseModel):
    """人工核验某条 L3 清单的复核结论与备注。"""

    model_config = _FROZEN_MODEL

    key: str = Field(min_length=1, max_length=64, pattern=CHECKLIST_KEY_PATTERN)
    status: ManualCheckStatus = "pending"
    note: str = Field(default="", max_length=1000)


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


class DatasetArchLinkView(BaseModel):
    """数据集规范数据集目录下的单条可见导航链接（供审核抽屉区分直连子集与容器内部子路径）。"""

    model_config = _VIEW_MODEL

    name: str
    source_path: str


class DatasetArchCheckView(BaseModel):
    """单个数据集与单个模型架构的完整核验、证据包与人工复核视图。"""

    model_config = _VIEW_MODEL

    check_id: int | None
    dataset_id: str
    dataset_name: str | None
    arch_id: int
    arch_slug: str
    arch_name: str
    current_spec_version: int
    current_data_signature: str | None
    last_job_id: int | None
    checked_data_signature: str | None
    checked_spec_version: int | None
    auto_verdict: AutoVerdict
    subset_total: int
    subset_passed: int
    subset_warned: int
    subset_failed: int
    subset_skipped_offline: int
    auto_report: dict[str, JsonValue] | None
    manual_checklist: dict[str, JsonValue] | None
    pipeline_decision: PipelineDecision
    decision_note: str | None
    freshness: FreshnessStatus
    checked_at: AwareDatetime | None
    reviewed_by_id: int | None
    reviewed_by_name: str | None
    reviewed_at: AwareDatetime | None
    dataset_links: tuple[DatasetArchLinkView, ...] = ()


class AdmissionMatrixItem(BaseModel):
    """准入矩阵单行摘要（不含大体积逐子集明细 JSON，保障大库列表轻快）。"""

    model_config = _VIEW_MODEL

    dataset_id: str
    dataset_name: str
    data_origin: str | None
    robot_model: str | None
    fps: int | None
    current_data_signature: str | None
    check_id: int | None
    last_job_id: int | None
    checked_data_signature: str | None
    checked_spec_version: int | None
    auto_verdict: AutoVerdict
    subset_total: int
    subset_passed: int
    subset_warned: int
    subset_failed: int
    subset_skipped_offline: int
    pipeline_decision: PipelineDecision
    decision_note: str | None
    freshness: FreshnessStatus
    checked_at: AwareDatetime | None
    reviewed_by_name: str | None
    reviewed_at: AwareDatetime | None
    dataset_removed: bool = False


class AdmissionMatrixResult(BaseModel):
    """某模型架构下全部可见数据集的准入矩阵与聚合计数。"""

    model_config = _VIEW_MODEL

    arch_id: int
    arch_slug: str
    arch_name: str
    spec_version: int
    total_count: int
    verdict_counts: dict[str, int]
    freshness_counts: dict[str, int]
    decision_counts: dict[str, int]
    items: tuple[AdmissionMatrixItem, ...]


class ManifestExportFilters(BaseModel):
    """通过子集清单导出时实际生效的筛选条件回显。"""

    model_config = _VIEW_MODEL

    include_warn: bool = True
    only_ready: bool = False
    exclude_stale: bool = False
    dataset_ids: tuple[str, ...] = ()
    subset_paths: tuple[str, ...] = ()


class PassedSubsetManifestEntry(BaseModel):
    """清单导出中的单个通过子集条目（已按 ACL 裁剪）。"""

    model_config = _VIEW_MODEL

    subset_path: str
    subset_rel_path: str | None = None
    storage_root_name: str | None = None
    verdict: Literal["pass", "warn"]
    codebase_version: str | None = None
    normalized_version: str | None = None
    robot_type: str | None = None
    fps: float | None = None
    total_episodes: int | None = None
    total_frames: int | None = None
    state_dim: int | None = None
    action_dim: int | None = None
    camera_keys: tuple[str, ...] = ()


class PassedDatasetManifestEntry(BaseModel):
    """清单导出中的单个可见数据集及其通过子集列表。"""

    model_config = _VIEW_MODEL

    dataset_id: str
    dataset_name: str | None
    robot_model: str | None = None
    data_signature: str | None
    freshness: FreshnessStatus
    auto_verdict: AutoVerdict
    pipeline_decision: PipelineDecision
    passed_subsets: tuple[PassedSubsetManifestEntry, ...]


class PassedManifestExport(BaseModel):
    """面向训练脚本直接消费的 ACL 过滤通过子集清单 JSON。"""

    model_config = _VIEW_MODEL

    schema_version: str = "1.0"
    export_filters: ManifestExportFilters = Field(default_factory=ManifestExportFilters)
    arch_id: int
    arch_slug: str
    arch_name: str
    spec_version: int
    exported_at: AwareDatetime
    dataset_count: int
    subset_count: int
    datasets: tuple[PassedDatasetManifestEntry, ...]


class DatasetModelSummary(BaseModel):
    """供数据集详情页（/datasets/$id）嵌入卡片消费的跨架构准入与关联权重摘要。"""

    model_config = _VIEW_MODEL

    dataset_id: str
    checks: tuple[DatasetArchCheckView, ...]
    weights: tuple[ModelWeightView, ...]


class AutoReviewResult(BaseModel):
    """对已完成自动检测的「待人工审核」数据集批量执行智能初审后的汇总响应。"""

    model_config = _VIEW_MODEL

    arch_id: int
    reviewed_count: int
    ready_count: int
    needs_adaptation_count: int
    skipped_count: int
    sampled_subset_dataset_ids: tuple[str, ...] = ()
