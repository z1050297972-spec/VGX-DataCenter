"""模型架构目录准备、权重一层扫描与数据集多版本 LeRobot 检查作业包（M2-B）。

严格保持分支中性：严禁导入 rdp.jobs.conversion、pillow、mcap 或 lerobot。
"""

from rdp.jobs.model_registry.dataset_validation import (
    DatasetValidationExecutor,
    DatasetValidationParameters,
    build_dataset_validation_definition,
)
from rdp.jobs.model_registry.dependencies import (
    DATASET_VALIDATION_NAME,
    DATASET_VALIDATION_TYPE,
    DEFAULT_TRANSFERRING_GRACE_S,
    MODEL_ARCH_ENSURE_DIR_NAME,
    MODEL_ARCH_ENSURE_DIR_TYPE,
    MODEL_WEIGHTS_SCAN_NAME,
    MODEL_WEIGHTS_SCAN_TYPE,
    ModelRegistryDependencies,
)
from rdp.jobs.model_registry.ensure_dir import (
    EnsureArchDirExecutor,
    EnsureArchDirParameters,
    build_ensure_dir_definition,
)
from rdp.jobs.model_registry.jobs import build_model_registry_definitions
from rdp.jobs.model_registry.weights_scan import (
    ScanModelWeightsExecutor,
    ScanModelWeightsParameters,
    WeightsScanCandidate,
    WeightsScanSnapshot,
    build_weights_scan_definition,
    read_weights_scan_snapshot,
    weights_scan_snapshot_path,
    write_weights_scan_snapshot,
)

__all__ = [
    "DATASET_VALIDATION_NAME",
    "DATASET_VALIDATION_TYPE",
    "DEFAULT_TRANSFERRING_GRACE_S",
    "MODEL_ARCH_ENSURE_DIR_NAME",
    "MODEL_ARCH_ENSURE_DIR_TYPE",
    "MODEL_WEIGHTS_SCAN_NAME",
    "MODEL_WEIGHTS_SCAN_TYPE",
    "DatasetValidationExecutor",
    "DatasetValidationParameters",
    "EnsureArchDirExecutor",
    "EnsureArchDirParameters",
    "ModelRegistryDependencies",
    "ScanModelWeightsExecutor",
    "ScanModelWeightsParameters",
    "WeightsScanCandidate",
    "WeightsScanSnapshot",
    "build_dataset_validation_definition",
    "build_ensure_dir_definition",
    "build_model_registry_definitions",
    "build_weights_scan_definition",
    "read_weights_scan_snapshot",
    "weights_scan_snapshot_path",
    "write_weights_scan_snapshot",
]
