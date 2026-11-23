"""入库执行的 Pika 回执门禁；绑定数据库摘要与暂存溯源，不重新推断转换结果。"""

import hashlib
import re
from typing import cast

from pydantic import BaseModel, ConfigDict, Field

from rdp.jobs.conversion._check_data import MAX_INFO_BYTES
from rdp.jobs.datasets.types import JsonObject
from rdp.tools.pika_managed._io import read_regular
from rdp.tools.pika_managed._spec import (
    MAX_EPISODE_NUMBER,
    MAX_EPISODES,
    MAX_PROVENANCE_BYTES,
    PROVENANCE,
)

PIKA_CONVERT_TYPE = "convert_pika2lerobot"


class _PikaFields(BaseModel):
    """只接受转换收尾写入的非空、规范手递值。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    preview_job_id: int = Field(gt=0)
    source_episodes: list[int] = Field(min_length=1, max_length=MAX_EPISODES)
    provenance_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def validate_handoff(stage: int, expected: str, job_id: int) -> JsonObject:
    """两个存储读取点共用防替换校验；空摘要不是兼容历史 Pika 作业的路径。"""
    import json

    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("Pika 转换作业未记录有效回执摘要")
    raw = read_regular(stage, "转换回执.json", MAX_INFO_BYTES)
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("Pika 转换回执与作业记录不符")
    receipt = cast(JsonObject, json.loads(raw))
    pika = _PikaFields.model_validate(receipt.get("pika"))
    numbers = pika.source_episodes
    if (
        receipt.get("job_id") != job_id
        or receipt.get("exit_code") != 0
        or numbers != sorted(set(numbers))
        or numbers[0] < 0
        or numbers[-1] > MAX_EPISODE_NUMBER
    ):
        raise ValueError("Pika 回执作业或原生集身份不符")
    product = read_regular(stage, PROVENANCE, MAX_PROVENANCE_BYTES)
    if hashlib.sha256(product).hexdigest() != pika.provenance_sha256:
        raise ValueError("Pika 溯源文件与已验收的保留集不符")
    return receipt
