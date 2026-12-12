"""分类值删除的参数边界（领域层，M1.5-16）；复用 Pydantic，不接收路径或写入计划。"""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from rdp.jobs.datasets.vocabulary import UNLABELED

CLASSIFICATION_REMOVE_PREVIEW_TYPE = "nav_classification_remove_preview"
CLASSIFICATION_RENAME_PREVIEW_TYPE = "nav_classification_rename_preview"


class ClassificationRemoveParameters(BaseModel):
    """删除所有数据集记录中指定的一个分类值。

    Attributes:
        model_config: 冻结且拒绝额外字段，错误不回显原输入。
        kind: scene 或 tasks，只允许这两个顶层字段。
        value: 非空分类文本；使用现有候选原值，不接受未标注占位符。
        auto_apply: 预览无冲突时是否自动提交写入并生效，默认 False。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    kind: Literal["scene", "tasks"]
    value: str = Field(strict=True, min_length=1)
    auto_apply: bool | None = None

    @field_validator("value")
    @classmethod
    def _deletable_value(cls, value: str) -> str:
        """未标注是筛选占位符，不能成为删除目标；候选原值不做隐式修剪。"""
        if not value.strip() or value.strip() == UNLABELED:
            raise ValueError("不能删除未标注或空白值")
        return value


class ClassificationRenameParameters(BaseModel):
    """全局重命名或合并指定场景/任务值（目标值已存在时自动去重合并）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    kind: Literal["scene", "tasks"]
    value: str = Field(strict=True, min_length=1, max_length=128)
    target_value: str = Field(strict=True, min_length=1, max_length=128)
    auto_apply: bool | None = None

    @field_validator("value")
    @classmethod
    def _check_source(cls, value: str) -> str:
        if not value.strip() or value.strip() == UNLABELED:
            raise ValueError("原分类值无效")
        return value

    @field_validator("target_value")
    @classmethod
    def _check_target(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed or trimmed == UNLABELED or any(ord(ch) < 32 for ch in trimmed):
            raise ValueError("新分类值不能为空、未标注或包含控制字符")
        return trimmed

    @model_validator(mode="after")
    def _check_distinct(self) -> Self:
        if self.target_value == self.value:
            raise ValueError("新分类值不能与原值相同")
        return self
