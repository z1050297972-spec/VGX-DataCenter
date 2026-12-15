"""只读存储盘无法保存数据集检查报告时的统一诊断构造（领域层）。

与存储根 ACL 权限不足区分：存储根登记为 writable=False 时，管理员授权也无法写入
report.json，必须明确提示改用终端只读命令 rdp inspect-lerobot 或迁往可写存储盘。
只依赖基础诊断模块和标准库 shlex，避免与执行器或 ACL 形成循环导入。
"""

import shlex
from collections.abc import Sequence
from pathlib import Path

from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
)

# 与 dataset_validation 诊断规则命名保持同一前缀，便于日志与前端聚合识别。
READONLY_ROOT_RULE = "dataset_validation.readonly_root"


def readonly_validation_diagnostic(
    *,
    stage: str,
    root_names: Sequence[str],
    dataset_id: str | None = None,
    link_name: str | None = None,
    directory: Path | None = None,
) -> Diagnostic:
    """构造「存储盘本身只读导致无法写入 report.json」的十字段诊断。"""
    objects: list[DiagnosticObject] = []
    if dataset_id:
        objects.append(DiagnosticObject(key="dataset_id", value=dataset_id))
    if root_names:
        objects.append(DiagnosticObject(key="storage_root", value=",".join(root_names)))
    if link_name:
        objects.append(DiagnosticObject(key="link", value=link_name))
    if directory is not None:
        objects.append(DiagnosticObject(key="directory", value=str(directory)))

    root_desc = "、".join(f"「{name}」" for name in root_names) if root_names else "目标存储盘"
    actual = (
        f"数据链接「{link_name}」所在存储盘{root_desc}在平台中登记为只读（writable=False），无法写入 report.json"
        if link_name
        else f"数据集所在存储盘{root_desc}在平台中登记为只读（writable=False），无法写入 report.json"
    )
    cli_target = shlex.quote(str(directory)) if directory is not None else "<数据集目录>"
    return Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=DiagnosticCategory.INPUT,
        stage=stage,
        source="平台",
        objects=tuple(objects),
        rule=READONLY_ROOT_RULE,
        actual=actual,
        expected="目标数据集位于可写存储盘（writable=True，如 nas_platform），且当前账号具备读写权限",
        consequence="网页检查未执行，未在磁盘写入或修改任何 report.json",
        next_step=(
            f"该存储盘在平台中登记为只读，管理员授权也无法从网页写入 report.json。"
            f"请改用终端只读命令检查：rdp inspect-lerobot --deep {cli_target} --rate-tol 0.001"
            "（多子集请指向具体子集目录，--rate-tol 必填、示例 0.001 表示 0.1% 偏差，多实例配置可加 RDP_CONFIG）；"
            "或将数据迁移/转换到可写存储盘（如 nas_platform）后再从网页检查"
        ),
    )
