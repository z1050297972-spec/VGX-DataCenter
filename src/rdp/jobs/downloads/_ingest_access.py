"""兼容重导出：暂存入库存储访问与提交判定已提炼至 rdp.jobs._staged_ingest。"""

from rdp.jobs._staged_ingest import check_root, committed, staging_access

__all__ = ["access", "check_root", "committed"]

access = staging_access
