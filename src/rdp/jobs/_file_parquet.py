"""查看器的parquet适配器（M1.5-04）；只消费安全描述符，不接受或自行打开路径。

标准库不解析parquet，使用已批准的pyarrow；分页用其iter_batches，避免整表加载。
pyarrow没有随包提供类型声明，局部Protocol只描述本适配器实际使用的只读接口。
"""

import json
import os
from collections.abc import Callable, Iterable, Iterator
from importlib import import_module
from typing import BinaryIO, Protocol, cast

from pydantic import BaseModel

# 工单M1.5-04：2GiB以上仅看结构；单页200行，单元格最多1024字符。
PARQUET_MAX_BYTES = 2 * 1024**3
PARQUET_PAGE_LIMIT = 200
PARQUET_CELL_CHARS = 1024


class ParquetColumn(BaseModel):
    """按文件声明顺序返回的列名与Arrow类型。"""

    name: str
    type: str


class ParquetCell(BaseModel):
    """有界显示文本；truncated明确表示原值尚有未展示内容。"""

    text: str
    truncated: bool = False


class ParquetPage(BaseModel):
    """parquet结构、精确计数与分页；行内单元格顺序与columns相同。"""

    columns: list[ParquetColumn]
    total_rows: int
    row_groups: int
    offset: int
    limit: int
    rows: list[list[ParquetCell]]
    has_more: bool
    schema_only: bool


class _Field(Protocol):
    name: str
    type: object


class _RowGroup(Protocol):
    num_rows: int


class _Metadata(Protocol):
    num_rows: int
    num_row_groups: int

    def row_group(self, index: int) -> _RowGroup:
        """取得第index个行组的计数。"""
        ...


class _Batch(Protocol):
    num_rows: int

    def to_pylist(self) -> list[dict[str, object]]:
        """把有界批次转换成显示值。"""
        ...

    def slice(self, offset: int, length: int) -> "_Batch":
        """截取批次中需要的行。"""
        ...


class _ParquetFile(Protocol):
    metadata: _Metadata
    schema_arrow: Iterable[_Field]

    def iter_batches(self, *, batch_size: int, row_groups: list[int]) -> Iterator[_Batch]:
        """只解码选定行组，每批有固定行数上界。"""
        ...


class _ParquetModule(Protocol):
    def ParquetFile(self, source: BinaryIO) -> _ParquetFile:  # noqa: N802 # 理由：匹配pyarrow公开接口。
        """用调用方提供的只读文件对象解析结构。"""
        ...


def _binary_summary(item: object) -> str | None:
    """若是原始字节缓冲则返回长度摘要文本，否则返回 None。"""
    if isinstance(item, (bytes, bytearray)):
        return f"<binary: {len(item)} bytes>"
    if isinstance(item, memoryview):
        return f"<binary: {item.nbytes} bytes>"
    return None


def _json_default(item: object) -> str:
    """嵌套容器内的二进制同样只展示长度摘要，避免整帧图像展开成巨型 repr 文本。"""
    summary = _binary_summary(item)
    return summary if summary is not None else str(item)


def _normalize_nested(item: object) -> object:
    """兜底清洗含非字符串键的嵌套字典或列表，同时摘要化二进制。"""
    summary = _binary_summary(item)
    if summary is not None:
        return summary
    if isinstance(item, dict):
        raw_dict = cast(dict[object, object], item)
        return {
            (_json_default(k) if not isinstance(k, str) else k): _normalize_nested(v)
            for k, v in raw_dict.items()
        }
    if isinstance(item, (list, tuple)):
        return [_normalize_nested(v) for v in cast(Iterable[object], item)]
    return item


_CELL_ENCODER = json.JSONEncoder(ensure_ascii=False, default=_json_default)


def _cell(value: object) -> ParquetCell:
    """用有界文本显示标量和嵌套对象；二进制只显示长度，避免放大响应。"""
    binary = _binary_summary(value)
    if binary is not None:
        return ParquetCell(text=binary)
    if isinstance(value, str):
        return ParquetCell(
            text=value[:PARQUET_CELL_CHARS], truncated=len(value) > PARQUET_CELL_CHARS
        )
    parts: list[str] = []
    length = 0
    try:
        chunks = _CELL_ENCODER.iterencode(value)
        for chunk in chunks:
            needed = PARQUET_CELL_CHARS + 1 - length
            piece = chunk[:needed]
            parts.append(piece)
            length += len(piece)
            if length > PARQUET_CELL_CHARS:
                break
    except TypeError:
        parts.clear()
        length = 0
        for chunk in _CELL_ENCODER.iterencode(_normalize_nested(value)):
            needed = PARQUET_CELL_CHARS + 1 - length
            piece = chunk[:needed]
            parts.append(piece)
            length += len(piece)
            if length > PARQUET_CELL_CHARS:
                break
    text = "".join(parts)
    return ParquetCell(text=text[:PARQUET_CELL_CHARS], truncated=len(text) > PARQUET_CELL_CHARS)


def read_page(
    descriptor: int, offset: int, limit: int, checkpoint: Callable[[], None]
) -> ParquetPage:
    """接管描述符，在同一存储访问预算内读取结构和需要的行组。"""
    with os.fdopen(descriptor, "rb") as stream:
        module = cast(_ParquetModule, cast(object, import_module("pyarrow.parquet")))
        file = module.ParquetFile(stream)
        checkpoint()
        metadata = file.metadata
        columns = [
            ParquetColumn(name=field.name, type=str(field.type)) for field in file.schema_arrow
        ]
        # 已按 row_groups 局部流式读取，不再因文件超过 2 GiB 而拒绝返回数据行。
        rows = _rows(file, columns, offset, limit, checkpoint)
        return ParquetPage(
            columns=columns,
            total_rows=metadata.num_rows,
            row_groups=metadata.num_row_groups,
            offset=offset,
            limit=limit,
            rows=rows,
            has_more=offset + len(rows) < metadata.num_rows,
            schema_only=False,
        )


def _rows(
    file: _ParquetFile,
    columns: list[ParquetColumn],
    offset: int,
    limit: int,
    checkpoint: Callable[[], None],
) -> list[list[ParquetCell]]:
    """跳过无交集行组；每批最多200行，不为翻页物化整个行组。"""
    rows: list[list[ParquetCell]] = []
    skipped = 0
    for index in range(file.metadata.num_row_groups):
        checkpoint()
        count = file.metadata.row_group(index).num_rows
        if skipped + count <= offset:
            skipped += count
            continue
        for batch in file.iter_batches(batch_size=PARQUET_PAGE_LIMIT, row_groups=[index]):
            checkpoint()
            start = max(0, offset - skipped)
            if start < batch.num_rows:
                page = batch.slice(start, min(limit - len(rows), batch.num_rows - start))
                rows.extend(
                    [_cell(row[column.name]) for column in columns] for row in page.to_pylist()
                )
            skipped += batch.num_rows
            if len(rows) == limit:
                return rows
    return rows
