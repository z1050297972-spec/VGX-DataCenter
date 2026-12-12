"""详情只读导航适配：只读所选入口和规范信息，不扫描其他入口或重新核验文件。"""

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Literal, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticObject,
    ExternalError,
    InputError,
)
from rdp.jobs.dataset_browser import _index, _listing
from rdp.jobs.dataset_browser.errors import DatasetNotFoundError
from rdp.jobs.dataset_browser.schemas import (
    DatasetLink,
    DatasetProvenance,
    DatasetSource,
    NavigationDocument,
)
from rdp.jobs.datasets import _io, reading
from rdp.jobs.datasets._issues import finding as navigation_finding
from rdp.jobs.datasets._issues import input_error as navigation_input_error
from rdp.jobs.datasets.catalog import DATASET_DIRNAME
from rdp.jobs.datasets.models import EntryRow, LinkRow
from rdp.jobs.datasets.types import EntryLocation, JsonDocument, ProvenanceState, View
from rdp.jobs.navwrite.provenance import read_provenance
from rdp.storage_access.acl import (
    redact_denied_json_value,
    redact_denied_path,
    redact_denied_text,
)

# 手册第5节的历史标签，不能被本次路径检查改写。
VALIDATION_STATUS_LABELS = {
    "path_exists_only": "只核对了路径存在",
    "archive_not_opened": "归档没有打开核对",
    "metadata_and_references_pass": "元数据和引用都核对通过",
    "attention_required": "需要关注",
    "download_state_only": "只有下载控制文件",
}


def provenance(root: Path, row: EntryRow | None) -> DatasetProvenance | None:
    """只读取已索引的唯一规范入口来源，坏文件或身份不符不伪装成未标注。"""
    if row is None:
        return None
    try:
        read = read_provenance(root / row.path)
    except ExternalError:
        return DatasetProvenance(state=ProvenanceState.INVALID)
    document = read.document
    if read.state is ProvenanceState.ABSENT:
        return DatasetProvenance(state=ProvenanceState.ABSENT)
    if document is None or (document.dataset_id, document.dataset_name) != (
        row.dataset_id,
        row.name,
    ):
        return DatasetProvenance(state=ProvenanceState.INVALID)
    return DatasetProvenance(state=ProvenanceState.VALID)


def checkpoint() -> None:
    """HTTP读取没有worker取消信号，字节/条目预算仍由第01张读取器执行。"""


def location(row: EntryRow) -> EntryLocation:
    """索引位置不经过resolve，随后由O_NOFOLLOW逐分量打开。"""
    return EntryLocation(PurePosixPath(row.path), View(row.view), row.format, row.version, row.name)


def resolve_entry(path: str) -> str:
    """校验原始路径后才提取旧书签中的目录名，实际读取仍只使用索引返回的单目录路径。"""
    _listing.validate(_listing.DatasetFilters(entry_path=path))
    parts = path.split("/")
    if (
        len(parts) == 1
        or (len(parts) == 2 and parts[0] in {DATASET_DIRNAME, "按任务"})
        or (len(parts) in {3, 4} and parts[0] == "按格式")
    ):
        return f"{DATASET_DIRNAME}/{parts[-1]}"
    raise DatasetNotFoundError(invalid_field("entry_path", "有效的数据集目录").diagnostics)


def selected(index: _index.Index, path: str) -> EntryRow:
    """只接受已入索引的入口，不将请求路径直接拼成可读文件名。"""
    _listing.validate(_listing.DatasetFilters(entry_path=path))
    row = next((entry for entry in index.entries if entry.path == path), None)
    if row is None:
        raise DatasetNotFoundError(invalid_field("entry_path", "已入索引的入口").diagnostics)
    return row


def links(session: Session, path: str) -> tuple[DatasetLink, ...]:
    """链接状态是索引观察，保留原检查时间和未检查状态。"""
    rows = session.scalars(
        select(LinkRow).where(LinkRow.entry_path == path).order_by(LinkRow.ordinal)
    )
    return tuple(
        DatasetLink.model_validate(
            {
                column.name: getattr(row, column.name)
                for column in LinkRow.__table__.columns
                if column.name != "entry_path"
            }
        )
        for row in rows
    )


def document(
    root: Path, row: EntryRow, name: Literal["原始路径.json", "数据集信息.json"]
) -> tuple[NavigationDocument, JsonDocument | None]:
    """读取一次原文，并将同一次解析结果交给数据块投影。

    Args:
        root: 导航层绝对根路径，不访问链接指向的存储目录。
        row: 已入索引的入口位置。
        name: 仅支持原始路径.json和数据集信息.json。

    Returns:
        展示文档及本次解析结果；文件不可读时后者为None。响应摘要只描述本次原文，
        不与索引对比，也不作为后续操作的核验门槛。

    Raises:
        无；文件I/O、非法UTF-8和输入读取错误转换为文档诊断。

    Side Effects:
        只打开指定入口的一份普通文件，不枚举导航层，不重复读取文件用于投影。

    Time Semantics:
        每次请求独立读取，无重试；返回原文和解析结果来自相同字节。
    """
    try:
        with _io.directory(root / row.path) as descriptor:
            content = _io.read_file(descriptor, name, checkpoint)
        parsed = reading.parse_document(location(row), name, content)
        text = content.decode("utf-8")
        return (
            NavigationDocument(
                name=name,
                entry_path=row.path,
                content=text,
                # 兼容现有响应字段；此摘要不参与索引、入库或编辑的核验。
                sha256=hashlib.sha256(content).hexdigest(),
                usable=parsed.payload is not None,
                diagnostics=tuple(finding.diagnostic for finding in parsed.findings),
            ),
            parsed,
        )
    except (OSError, InputError, UnicodeError) as error:
        diagnostic = (
            navigation_finding(
                row.path,
                "JSON_UNREADABLE",
                f"{name}：无法读取普通UTF-8文件（{type(error).__name__}）",
            ).diagnostic,
        )
        return (
            NavigationDocument(
                name=name,
                entry_path=row.path,
                content=None,
                sha256=None,
                usable=False,
                diagnostics=diagnostic,
            ),
            None,
        )


def subtasks_bytes(root: Path, row: EntryRow) -> bytes:
    """复用受限读取器，先拒绝非普通项，将读期间变化与依赖I/O故障分开。"""
    import errno
    import os
    import stat

    from rdp.infra.diagnostics import ConflictError

    try:
        with _io.directory(root / row.path) as descriptor:
            info = os.stat("子任务.json", dir_fd=descriptor, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise navigation_input_error(row.path, "子任务.json必须是导航层普通文件")
            content = _io.read_file(descriptor, "子任务.json", checkpoint)
        content.decode("utf-8")
        return content
    except (FileNotFoundError, UnicodeError) as error:
        raise navigation_input_error(row.path, "子任务.json必须存在且为UTF-8文件") from error
    except OSError as error:
        diagnostics = navigation_input_error(row.path, "子任务.json无法稳定读取").diagnostics
        if error.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise InputError(diagnostics) from error
        if error.errno is None:
            # 第01张对普通文件读取期间的元信息变化抛无errno的OSError；此时尚未发出响应。
            raise ConflictError(
                tuple(
                    item.model_copy(update={"category": DiagnosticCategory.CONFLICT})
                    for item in diagnostics
                )
            ) from error
        raise ExternalError(
            tuple(
                item.model_copy(update={"category": DiagnosticCategory.EXTERNAL})
                for item in diagnostics
            )
        ) from error


def project(row: EntryRow, manifest: JsonDocument | None) -> tuple[DatasetSource, ...]:
    """从本次已读原始路径文档投影数据块，避免重新读取入口。

    Args:
        row: 已入索引的入口位置，用于推导导航内相对路径。
        manifest: 同次请求已解析的原始路径文档；None或payload不可用时返回空元组。

    Returns:
        保留来源顺序的数据块和历史核验标签；坏文档的诊断由原文响应提供。

    Raises:
        InputError: 已解析文档的位置或数据块路径违反读取契约。

    Side Effects:
        无；只复用内存解析结果，不打开文件，不读取子任务或其他入口。

    Time Semantics:
        投影与返回原文对应同一次读取，不重新核对索引或文件摘要。
    """
    if manifest is None or manifest.payload is None:
        return ()
    return tuple(
        DatasetSource(
            ordinal=ordinal,
            source_id=source.source_id,
            original_path=source.original_path,
            direct_path=source.direct_path,
            derived_entry_path=source.entry_path,
            format=source.format,
            version=source.version,
            validation_status=source.validation_status,
            validation_status_label=VALIDATION_STATUS_LABELS.get(
                source.validation_status or "",
                "未知" if source.validation_status is None else "未识别",
            ),
        )
        for ordinal, source in enumerate(reading.project_sources(location(row), manifest.payload))
    )


def _path_in_roots(raw_path: str | None, roots: Sequence[Path]) -> bool:
    """按词法前缀判断绝对路径是否落在指定存储根路径集合内。"""
    if not raw_path or not raw_path.startswith("/") or "\x00" in raw_path:
        return False
    target = Path(raw_path)
    return any(target.is_relative_to(root_path) for root_path in roots)


def crop_links(
    items: tuple[DatasetLink, ...],
    *,
    readable_names: frozenset[str],
    readable_paths: tuple[Path, ...],
    denied_paths: tuple[Path, ...],
) -> tuple[DatasetLink, ...]:
    """历史跨根数据集局部裁剪：仅保留归属当前成员可读存储根的链接，剔除禁访侧与未登记侧链接。"""
    kept: list[DatasetLink] = []
    for item in items:
        if _path_in_roots(item.source_path, denied_paths) or _path_in_roots(
            item.observed_target, denied_paths
        ):
            continue
        if item.storage_root_name is not None:
            if item.storage_root_name not in readable_names:
                continue
        elif not _path_in_roots(item.source_path, readable_paths):
            continue
        kept.append(item)
    return tuple(kept)


def crop_sources(
    items: tuple[DatasetSource, ...],
    *,
    readable_paths: tuple[Path, ...],
    denied_paths: tuple[Path, ...],
) -> tuple[DatasetSource, ...]:
    """历史跨根数据集局部裁剪：仅保留当前位置在可读根内的数据块，并对历史禁访路径做脱敏。"""
    kept: list[DatasetSource] = []
    for item in items:
        if _path_in_roots(item.direct_path, denied_paths) or not _path_in_roots(
            item.direct_path, readable_paths
        ):
            continue
        redacted_orig = redact_denied_path(item.original_path, denied_paths)
        if redacted_orig != item.original_path:
            item = item.model_copy(update={"original_path": redacted_orig})
        kept.append(item)
    return tuple(kept)


def _redact_doc_diagnostics(
    diagnostics: tuple[Diagnostic, ...], denied_paths: tuple[Path, ...]
) -> tuple[Diagnostic, ...]:
    """脱敏导航文档解析诊断中可能带出的禁访存储根路径。"""
    if not denied_paths or not diagnostics:
        return diagnostics
    result: list[Diagnostic] = []
    for item in diagnostics:
        objects = tuple(
            DiagnosticObject(key=obj.key, value=redact_denied_text(obj.value, denied_paths))
            for obj in item.objects
        )
        result.append(
            item.model_copy(
                update={
                    "objects": objects,
                    "actual": redact_denied_text(item.actual, denied_paths),
                    "expected": None
                    if item.expected is None
                    else redact_denied_text(item.expected, denied_paths),
                }
            )
        )
    return tuple(result)


def crop_original_document(
    doc: NavigationDocument,
    *,
    readable_paths: tuple[Path, ...],
    denied_paths: tuple[Path, ...],
) -> NavigationDocument:
    """裁剪并脱敏跨根数据集的原始路径.json：隐藏禁访侧 dataset_roots/links/sources 并脱敏残余路径。"""
    diagnostics = _redact_doc_diagnostics(doc.diagnostics, denied_paths)
    if doc.content is None:
        return doc.model_copy(update={"diagnostics": diagnostics})
    try:
        parsed: object = json.loads(doc.content)
    except ValueError:
        redacted = redact_denied_text(doc.content, denied_paths)
        return doc.model_copy(
            update={
                "content": redacted,
                "sha256": hashlib.sha256(redacted.encode("utf-8")).hexdigest(),
                "diagnostics": diagnostics,
            }
        )
    if not isinstance(parsed, dict):
        redacted = redact_denied_text(doc.content, denied_paths)
        return doc.model_copy(
            update={
                "content": redacted,
                "sha256": hashlib.sha256(redacted.encode("utf-8")).hexdigest(),
                "diagnostics": diagnostics,
            }
        )
    payload = dict(cast(dict[str, object], parsed))
    raw_roots = payload.get("dataset_roots")
    if isinstance(raw_roots, list):
        payload["dataset_roots"] = [
            item
            for item in cast(list[object], raw_roots)
            if isinstance(item, str)
            and _path_in_roots(item, readable_paths)
            and not _path_in_roots(item, denied_paths)
        ]
    raw_links = payload.get("links")
    if isinstance(raw_links, list):
        kept_links: list[object] = []
        for entry in cast(list[object], raw_links):
            if not isinstance(entry, dict):
                continue
            entry_dict = cast(dict[str, object], entry)
            src = entry_dict.get("source_path")
            if (
                isinstance(src, str)
                and _path_in_roots(src, readable_paths)
                and not _path_in_roots(src, denied_paths)
            ):
                kept_links.append(entry_dict)
        payload["links"] = kept_links
    raw_sources = payload.get("sources")
    if isinstance(raw_sources, list):
        kept_sources: list[object] = []
        for entry in cast(list[object], raw_sources):
            if not isinstance(entry, dict):
                continue
            entry_dict = cast(dict[str, object], entry)
            direct = entry_dict.get("direct_path")
            if (
                isinstance(direct, str)
                and _path_in_roots(direct, readable_paths)
                and not _path_in_roots(direct, denied_paths)
            ):
                kept_sources.append(entry_dict)
        payload["sources"] = kept_sources
    sanitized = redact_denied_json_value(payload, denied_paths)
    rendered = json.dumps(sanitized, ensure_ascii=False, indent=2)
    return doc.model_copy(
        update={
            "content": rendered,
            "sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
            "diagnostics": diagnostics,
        }
    )


def redact_document(
    doc: NavigationDocument, *, denied_paths: tuple[Path, ...]
) -> NavigationDocument:
    """脱敏跨根数据集信息文档正文与诊断中的禁访根路径。"""
    diagnostics = _redact_doc_diagnostics(doc.diagnostics, denied_paths)
    if doc.content is None or not denied_paths:
        return doc.model_copy(update={"diagnostics": diagnostics})
    try:
        parsed: object = json.loads(doc.content)
        sanitized = redact_denied_json_value(parsed, denied_paths)
        redacted = json.dumps(sanitized, ensure_ascii=False, indent=2)
    except ValueError:
        redacted = redact_denied_text(doc.content, denied_paths)
    return doc.model_copy(
        update={
            "content": redacted,
            "sha256": hashlib.sha256(redacted.encode("utf-8")).hexdigest(),
            "diagnostics": diagnostics,
        }
    )
