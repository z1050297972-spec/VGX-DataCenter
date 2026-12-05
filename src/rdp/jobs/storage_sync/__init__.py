"""存储根一键扫描与两阶段动态同步领域包（Platform v2 M2-A / F1）。

职责边界：
- `models.py`：不可变 Pydantic 模型（扫描/应用参数与 6 组预览报告），纯值对象；
- `store.py`：扫描预览报告在状态目录的原子读写与过期清理（Web 与 Worker 共用）；
- `scanner.py`：纯只读存储根扫描器（经 `rdp.infra.fs_readonly` 与 `inspect_lerobot_shallow`，绝不改盘）；
- `apply.py`：Worker 专属导航写计划构造与锁内增量刷新（import-linter 禁止 `rdp.api`/`rdp.ops` 直接导入）；
- `service.py`：Web 侧只读查询与管理员作业提交服务；
- `jobs.py`：登记 `storage_sync_scan` 与 `storage_sync_apply` 两个管理员作业类型。
"""

from rdp.jobs.storage_sync.models import (
    STORAGE_SYNC_APPLY_NAME,
    STORAGE_SYNC_APPLY_TYPE,
    STORAGE_SYNC_SCAN_NAME,
    STORAGE_SYNC_SCAN_TYPE,
)

__all__ = [
    "STORAGE_SYNC_APPLY_NAME",
    "STORAGE_SYNC_APPLY_TYPE",
    "STORAGE_SYNC_SCAN_NAME",
    "STORAGE_SYNC_SCAN_TYPE",
]
