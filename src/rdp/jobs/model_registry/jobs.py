"""模型架构目录准备、权重扫描与数据集检查作业统一装配（领域层，M2-B）。"""

from rdp.jobs.model_registry.dataset_validation import build_dataset_validation_definition
from rdp.jobs.model_registry.dependencies import ModelRegistryDependencies
from rdp.jobs.model_registry.ensure_dir import build_ensure_dir_definition
from rdp.jobs.model_registry.weights_scan import build_weights_scan_definition
from rdp.jobs.registry import JobDefinition


def build_model_registry_definitions(
    dependencies: ModelRegistryDependencies | None,
) -> tuple[JobDefinition, ...]:
    """返回全部 3 个模型仓库与检查作业定义（Web 侧传 None，Worker 侧传完整依赖）。"""
    return (
        build_ensure_dir_definition(dependencies),
        build_weights_scan_definition(dependencies),
        build_dataset_validation_definition(dependencies),
    )
