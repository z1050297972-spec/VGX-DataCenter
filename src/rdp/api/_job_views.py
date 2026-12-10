"""HTTP作业记录映射的唯一实现，保持M0编号文本、历史操作者及字段筛选契约。"""

from dataclasses import asdict

from rdp.accounts.types import Role
from rdp.api.job_schemas import JobResponse
from rdp.jobs.types import JobRecord


def response(record: JobRecord, *, role: Role = Role.ADMINISTRATOR) -> JobResponse:
    """在 HTTP 边界转换 64 位编号；系统账号编号保持 None，不对成员脱敏诊断。"""
    del role
    data = asdict(record)
    data["job_id"] = str(record.job_id)
    data["gpu_indices"] = (
        record.gpu_indices
        if record.gpu_indices
        else (() if record.gpu_index is None else (record.gpu_index,))
    )
    data["resubmitted_from"] = (
        None if record.resubmitted_from is None else str(record.resubmitted_from)
    )
    data["submitted_by"] = {
        "account_id": None
        if record.submitted_by.account_id is None
        else str(record.submitted_by.account_id),
        "name": record.submitted_by.name,
        "deleted": record.submitter_deleted,
    }
    for field in ("submitter_deleted", "tool_exit_code"):
        data.pop(field)
    return JobResponse.model_validate(data)
