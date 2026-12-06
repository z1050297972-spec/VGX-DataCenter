"""查看器的parquet适配器（M1.5-04）；只消费安全描述符，不接受或自行打开路径。

标准库不解析parquet，使用已批准的pyarrow；分页用其iter_batches，避免整表加载。
pyarrow没有随包提供类型声明，局部Protocol只描述本适配器实际使用的只读接口。
"""

import json
import os
from collections.abc import Callable, Iterable, Iterator
from importlib import import_module
from typing import Any, BinaryIO, Protocol, cast

from pydantic import BaseModel

# 工单M1.5-04：2GiB以上仅看结构；单页200行，单元格最多1024字符。
PARQUET_MAX_BYTES = 2 * 1024**3
PARQUET_PAGE_LIMIT = 200
PARQUET_CELL_CHARS = 1024
# 单行组内二进制图像载荷超过 8 MiB 时，预览列投影跳过其原始字节块，防止数百 MB RGB 帧拉爆 NFS 与内存。
_HEAVY_BINARY_ROW_GROUP_BYTES = 8 * 1024 * 1024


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


def _is_top_level_binary_type(pa: Any, arrow_type: Any) -> bool:
    """判断 Arrow 列顶层是否为纯二进制类型（不含 UTF-8 字符串）。"""
    is_view = getattr(pa.types, "is_binary_view", None)
    return bool(
        pa.types.is_binary(arrow_type)
        or pa.types.is_large_binary(arrow_type)
        or pa.types.is_fixed_size_binary(arrow_type)
        or (callable(is_view) and is_view(arrow_type))
    )


def _contains_binary_type(pa: Any, arrow_type: Any) -> bool:
    """递归判断顶层或 struct/list 嵌套字段内是否包含原始二进制列（如内嵌图像 struct<bytes: binary>）。"""
    if _is_top_level_binary_type(pa, arrow_type):
        return True
    if pa.types.is_struct(arrow_type):
        return any(
            _contains_binary_type(pa, arrow_type[idx].type) for idx in range(arrow_type.num_fields)
        )
    if (
        pa.types.is_list(arrow_type)
        or pa.types.is_large_list(arrow_type)
        or pa.types.is_fixed_size_list(arrow_type)
    ):
        return _contains_binary_type(pa, arrow_type.value_type)
    return False


def _detect_heavy_binary_columns(
    row_group: Any,
    binary_containing_cols: set[str],
) -> dict[str, int]:
    """从 Parquet 行组元数据识别总未压缩字节 >= 8 MiB 的重型二进制顶层列，估算每行平均字节数。"""
    if not binary_containing_cols or not hasattr(row_group, "num_columns"):
        return {}
    col_totals: dict[str, int] = {}
    num_cols = int(row_group.num_columns)
    for col_idx in range(num_cols):
        col_meta = row_group.column(col_idx)
        path_in_schema = str(getattr(col_meta, "path_in_schema", ""))
        top_name = path_in_schema.split(".", 1)[0]
        if top_name not in binary_containing_cols:
            continue
        uncompressed = int(getattr(col_meta, "total_uncompressed_size", 0))
        col_totals[top_name] = col_totals.get(top_name, 0) + max(0, uncompressed)
    num_rows = max(1, int(row_group.num_rows))
    return {
        name: total // num_rows
        for name, total in col_totals.items()
        if total >= _HEAVY_BINARY_ROW_GROUP_BYTES
    }


def _format_batch_slice(
    page: _Batch,
    columns: list[ParquetColumn],
    pure_binary_cols: set[str],
    heavy_placeholders: dict[str, ParquetCell],
    checkpoint: Callable[[], None],
) -> list[list[ParquetCell]]:
    """按列提取显示文本：重型二进制用行组元数据摘要，普通二进制直接读 Arrow 缓冲长度，避免整页复制字节。"""
    row_count = page.num_rows
    if row_count <= 0:
        return []
    col_cells: dict[str, list[ParquetCell]] = {}
    has_arrow_column = hasattr(page, "column") and hasattr(page, "schema")
    present_names: set[str] = (
        set(cast(Any, page).schema.names) if has_arrow_column else {col.name for col in columns}
    )

    if has_arrow_column:
        raw_batch = cast(Any, page)
        for col in columns:
            if col.name in heavy_placeholders or col.name not in present_names:
                continue
            arr = raw_batch.column(col.name)
            if col.name in pure_binary_cols:
                cells: list[ParquetCell] = []
                for idx in range(row_count):
                    scalar = arr[idx]
                    if not scalar.is_valid:
                        cells.append(_cell(None))
                    else:
                        buf = scalar.as_buffer()
                        size = 0 if buf is None else int(buf.size)
                        cells.append(ParquetCell(text=f"<binary: {size} bytes>"))
                col_cells[col.name] = cells
            else:
                values = cast(list[object], arr.to_pylist())
                cells = []
                for idx, val in enumerate(values):
                    if idx % 64 == 0:
                        checkpoint()
                    cells.append(_cell(val))
                col_cells[col.name] = cells
    else:
        py_rows = page.to_pylist()
        for col in columns:
            if col.name in heavy_placeholders:
                continue
            col_cells[col.name] = [_cell(row.get(col.name)) for row in py_rows]

    formatted: list[list[ParquetCell]] = []
    for row_idx in range(row_count):
        if row_idx % 64 == 0:
            checkpoint()
        formatted.append(
            [
                heavy_placeholders[col.name]
                if col.name in heavy_placeholders
                else col_cells[col.name][row_idx]
                for col in columns
            ]
        )
    return formatted


def _rows(
    file: _ParquetFile,
    columns: list[ParquetColumn],
    offset: int,
    limit: int,
    checkpoint: Callable[[], None],
) -> list[list[ParquetCell]]:
    """跳过无交集行组并投影排除巨型内嵌图像二进制列；每批最多200行并持续刷新检查点。"""
    pa = import_module("pyarrow")
    pure_binary_cols: set[str] = set()
    binary_containing_cols: set[str] = set()
    for field in file.schema_arrow:
        if _is_top_level_binary_type(pa, field.type):
            pure_binary_cols.add(field.name)
            binary_containing_cols.add(field.name)
        elif _contains_binary_type(pa, field.type):
            binary_containing_cols.add(field.name)

    rows: list[list[ParquetCell]] = []
    skipped = 0
    for index in range(file.metadata.num_row_groups):
        checkpoint()
        rg = file.metadata.row_group(index)
        count = rg.num_rows
        if skipped + count <= offset:
            skipped += count
            continue
        heavy_cols = _detect_heavy_binary_columns(rg, binary_containing_cols)
        heavy_placeholders = {
            name: ParquetCell(text=f"<binary: ~{avg_bytes} bytes>")
            for name, avg_bytes in heavy_cols.items()
        }
        if heavy_cols and len(heavy_cols) == len(columns):
            start = max(0, offset - skipped)
            take = min(limit - len(rows), max(0, count - start))
            for _ in range(take):
                rows.append([heavy_placeholders[col.name] for col in columns])
            skipped += count
            if len(rows) == limit:
                return rows
            continue

        batch_iter: Iterator[_Batch]
        if heavy_cols:
            light_columns = [col.name for col in columns if col.name not in heavy_cols]
            try:
                batch_iter = cast(Any, file).iter_batches(
                    batch_size=PARQUET_PAGE_LIMIT,
                    row_groups=[index],
                    columns=light_columns,
                )
            except TypeError:
                heavy_placeholders = {}
                batch_iter = file.iter_batches(batch_size=PARQUET_PAGE_LIMIT, row_groups=[index])
        else:
            batch_iter = file.iter_batches(batch_size=PARQUET_PAGE_LIMIT, row_groups=[index])

        for batch in batch_iter:
            checkpoint()
            start = max(0, offset - skipped)
            if start < batch.num_rows:
                page = batch.slice(start, min(limit - len(rows), batch.num_rows - start))
                rows.extend(
                    _format_batch_slice(
                        page, columns, pure_binary_cols, heavy_placeholders, checkpoint
                    )
                )
            skipped += batch.num_rows
            if len(rows) == limit:
                return rows
    return rows
