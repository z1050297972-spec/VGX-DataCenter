"""模型架构目录准备、权重扫描与数据集准入检测作业的公共依赖与路径保护（领域层，M2-B）。

严禁导入 rdp.jobs.conversion、pillow、mcap、lerobot 或 Web 框架。
"""

import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from rdp.infra.actors import SYSTEM_ACTOR, ActorRef
from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
    InputError,
)
from rdp.infra.state import StatePaths
from rdp.infra.storage import StorageAccessChecker
from rdp.jobs.models import JobRow

# 3 个模型相关作业的稳定持久化类型键与中文显示名（显示名兼作业日志目录名）。
MODEL_ARCH_ENSURE_DIR_TYPE = "model_arch_ensure_dir"
MODEL_ARCH_ENSURE_DIR_NAME = "创建模型架构目录"
MODEL_WEIGHTS_SCAN_TYPE = "model_weights_scan"
MODEL_WEIGHTS_SCAN_NAME = "扫描模型权重目录"
DATASET_ARCH_CHECK_TYPE = "dataset_arch_check"
DATASET_ARCH_CHECK_NAME = "检测数据集模型架构准入"

# 默认权重传输中防呆静默窗口：目录内最近 60 秒有文件写入时标记为 transferring。
DEFAULT_TRANSFERRING_GRACE_S = 60.0


@dataclass(frozen=True)
class ModelRegistryDependencies:
    """仅 Worker 持有的模型目录、权重扫描与准入检查依赖；Web 登记时传 None。"""

    engine: Engine
    storage: StorageAccessChecker
    paths: StatePaths
    transferring_grace_s: float = DEFAULT_TRANSFERRING_GRACE_S
    ffprobe_bin: str = "ffprobe"


def resolve_job_actor(session: Session, job_id: int) -> ActorRef:
    """从当前作业记录提取提交人身份用于操作审计；系统作业回退为 SYSTEM_ACTOR。"""
    row = session.get(JobRow, job_id)
    if row is not None and row.submitter_id is not None:
        return ActorRef(row.submitter_id, row.submitter_name)
    return SYSTEM_ACTOR


def safe_resolve_subdir(
    root: Path,
    rel_dir: str,
    *,
    create_missing: bool,
    stage: str,
) -> Path:
    """在已确认在线的存储根内逐分量核对（并按需创建）相对子目录，严禁跟随软链接逃逸。"""
    pure = PurePosixPath(rel_dir)
    if (
        not rel_dir
        or pure.is_absolute()
        or "\\" in rel_dir
        or "\x00" in rel_dir
        or any(part in {"", ".", ".."} for part in pure.parts)
    ):
        raise job_input_error(
            stage=stage,
            field="base_rel_dir",
            actual=f"相对目录路径不合法：{rel_dir}",
            expected="不含前导 /、.. 或控制字符的规范相对路径",
        )

    current = root
    for part in pure.parts:
        current = current / part
        try:
            st = current.lstat()
        except FileNotFoundError:
            if not create_missing:
                return root / pure
            try:
                current.mkdir(mode=0o755)
            except FileExistsError:
                # 并发创建后重检 lstat，防止被替换为软链接或普通文件。
                st = current.lstat()
            except OSError as error:
                raise job_external_error(
                    stage=stage,
                    key="path",
                    value=str(current),
                    rule="model_registry.mkdir_failed",
                    actual=f"创建目录失败：{type(error).__name__} errno={error.errno}",
                    expected="存储根可写且父目录权限允许新建子目录",
                ) from error
            else:
                st = current.lstat()
        except OSError as error:
            raise job_external_error(
                stage=stage,
                key="path",
                value=str(current),
                rule="model_registry.stat_failed",
                actual=f"检查目录状态失败：{type(error).__name__} errno={error.errno}",
                expected="目标路径可正常访问",
            ) from error

        if stat.S_ISLNK(st.st_mode):
            raise job_external_error(
                stage=stage,
                key="path",
                value=str(current),
                rule="model_registry.symlink_forbidden",
                actual="目标路径包含软链接，拒绝跟随以防止越出存储根",
                expected="存储根内的真实普通目录",
            )
        if not stat.S_ISDIR(st.st_mode):
            raise job_external_error(
                stage=stage,
                key="path",
                value=str(current),
                rule="model_registry.not_a_directory",
                actual="目标路径被非目录文件占用",
                expected="普通目录",
            )

    if not current.is_relative_to(root):
        raise job_external_error(
            stage=stage,
            key="path",
            value=str(current),
            rule="model_registry.path_escape",
            actual="目标目录越出存储根边界",
            expected="严格落在已登记存储根内部",
        )
    return current


def job_input_error(
    *,
    stage: str,
    field: str,
    actual: str,
    expected: str,
    rule: str = "model_registry.job_input",
) -> InputError:
    """构造作业执行期的统一输入错误诊断。"""
    return InputError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.INPUT,
                stage=stage,
                source="平台",
                objects=(DiagnosticObject(key="field", value=field),),
                rule=rule,
                actual=actual,
                expected=expected,
                consequence="作业未执行，未修改磁盘或数据库状态",
                next_step="修正模型架构或参数配置后重新提交作业",
            ),
        )
    )


def job_external_error(
    *,
    stage: str,
    key: str,
    value: str,
    rule: str,
    actual: str,
    expected: str,
    next_step: str = "排查存储挂载与磁盘权限后重新提交作业",
) -> ExternalError:
    """构造作业执行期的统一外部 I/O 失败诊断。"""
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage=stage,
                source="平台",
                objects=(DiagnosticObject(key=key, value=value),),
                rule=rule,
                actual=actual,
                expected=expected,
                consequence="本次作业已中止",
                next_step=next_step,
            ),
        )
    )
