"""独立下载工具 `rdp-dl` 落盘的 `.download_receipt.json` 只读解析与血缘构造（领域层）。

供 `tool_runner` 同根入库与 `storage_sync` 一键扫描同步共用：终端或平台下载完成后，
目录内若存在规范回执，自动识别数据来源为 `开源下载` 并写入完整下载血缘与 14 项元信息。
"""

import errno
import io
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from rdp.jobs.datasets._readonly import refresh_directory_cache
from rdp.jobs.datasets.types import JsonObject
from rdp.jobs.navwrite.provenance import ActorStamp, LineageRecord

# rdp-dl 完成后原子写入目标目录的规范回执文件名。
DOWNLOAD_RECEIPT_FILENAME = ".download_receipt.json"
# 完整回执回退读取上限 2 MiB；超过 64 KiB 的大回执优先流式截取顶层 "files" 前的元信息头部。
MAX_RECEIPT_BYTES = 2 * 1024 * 1024
_HEADER_READ_BYTES = 64 * 1024
_TAIL_CHECK_BYTES = 256
_HF_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:huggingface\.co|hf-mirror\.com)/([^?#]+)(?:[?#].*)?$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DownloadReceipt:
    """解析后的 `.download_receipt.json` 轻量溯源快照。

    Attributes:
        tool: 下载工具标识（如 `rdp-dl`）。
        tool_version: 工具版本号。
        repo_type: 仓库类型（`dataset` 或 `model`）。
        repo_id: 仓库 `org/repo` 标识。
        revision: 用户请求的分支、标签或 commit。
        commit: 实际解析到的固定 commit SHA。
        endpoint: 使用的镜像或官方站地址。
        source_url: 可核验的仓库树链接。
        subdirs: 筛选的子目录列表。
        strip_subdir: 是否剥离了单子目录前缀。
        file_count: 校验通过的文件数。
        total_bytes: 校验通过的总字节数。
        started_at: UTC ISO 开始时刻（可选）。
        finished_at: UTC ISO 完成时刻（可选）。
        lerobot_version: 若回执检测到 LeRobot 元信息则为 codebase_version，否则 None。
    """

    tool: str
    tool_version: str
    repo_type: str
    repo_id: str
    revision: str
    commit: str
    endpoint: str
    source_url: str
    subdirs: tuple[str, ...]
    strip_subdir: bool
    file_count: int
    total_bytes: int
    started_at: str | None
    finished_at: str | None
    lerobot_version: str | None


def read_download_receipt(directory: Path) -> DownloadReceipt | None:
    """只读解析目录内的 `.download_receipt.json`；缺失或格式不符返回 None，绝不阻断流程。

    Args:
        directory: 已落盘的数据集或暂存输出目录绝对路径。

    Returns:
        合法的 DownloadReceipt；文件不存在、超限或损坏时返回 None。

    Raises:
        无。

    Side Effects:
        直接只读打开单个小 JSON 文件；不存在时立即返回 None（仅单次 LOOKUP，不枚举大目录），
        仅遇陈旧句柄（ESTALE）时做一次有界目录缓存刷新后重试。

    Time Semantics:
        同步本地/NFS 只读读取。
    """
    receipt_path = directory / DOWNLOAD_RECEIPT_FILENAME
    loaded = _load_receipt_header_json(receipt_path, directory)
    if not isinstance(loaded, dict):
        return None
    data = cast(JsonObject, loaded)
    if data.get("schema_version") != 1:
        return None
    repo_id = _str_field(data, "repo_id")
    commit = _str_field(data, "commit")
    if not repo_id or not commit:
        return None
    raw_filters = data.get("filters")
    filters = cast(JsonObject, raw_filters) if isinstance(raw_filters, dict) else {}
    raw_subdirs = filters.get("subdirs")
    subdirs = (
        tuple(
            _sanitize_utf8(item)
            for item in cast(list[object], raw_subdirs)
            if isinstance(item, str) and item
        )
        if isinstance(raw_subdirs, list)
        else ()
    )
    # 兼容 rdp-dl 实际落盘的 dataset_meta 键与早期契约中的 lerobot 键。
    raw_meta = data.get("dataset_meta")
    if not isinstance(raw_meta, dict):
        raw_meta = data.get("lerobot")
    meta = cast(JsonObject, raw_meta) if isinstance(raw_meta, dict) else {}
    return DownloadReceipt(
        tool=_str_field(data, "tool") or "rdp-dl",
        tool_version=_str_field(data, "tool_version") or "unknown",
        repo_type=_str_field(data, "repo_type") or "dataset",
        repo_id=repo_id,
        revision=_str_field(data, "revision") or "main",
        commit=commit,
        endpoint=_str_field(data, "endpoint") or "https://hf-mirror.com",
        source_url=_str_field(data, "source_url") or "",
        subdirs=subdirs,
        strip_subdir=filters.get("strip_subdir") is True,
        file_count=_int_field(data, "file_count"),
        total_bytes=_int_field(data, "total_bytes"),
        started_at=_optional_iso(data.get("started_at")),
        finished_at=_optional_iso(data.get("finished_at")),
        lerobot_version=_str_field(meta, "codebase_version") or None,
    )


def _load_receipt_header_json(receipt_path: Path, directory: Path) -> object | None:
    """有界读取并解析回执顶层元信息；对含数万至数十万条 files 清单的 >2 MiB 大回执流式截取头部。"""
    for attempt in range(2):
        try:
            with receipt_path.open("rb") as stream:
                return _read_and_parse_stream(stream)
        except FileNotFoundError:
            return None
        except OSError as error:
            if attempt == 0 and error.errno == errno.ESTALE:
                refresh_directory_cache(directory)
                continue
            return None
    return None


def _read_and_parse_stream(stream: io.BufferedReader) -> object | None:
    """先读前 64 KiB：若完整容纳则直接解析，否则核验文件尾闭合大括号后截取顶层 files 之前的头部。"""
    head = stream.read(_HEADER_READ_BYTES)
    if not head:
        return None
    if len(head) < _HEADER_READ_BYTES:
        try:
            return cast(
                object,
                json.loads(head.decode("utf-8-sig"), parse_constant=_reject_json_constant),
            )
        except (UnicodeDecodeError, ValueError):
            return None

    if not _stream_ends_with_closing_brace(stream):
        return None

    head_text = head.decode("utf-8-sig", errors="ignore")
    truncated = _extract_header_before_files_key(head_text)
    if truncated is not None:
        try:
            return cast(object, json.loads(truncated, parse_constant=_reject_json_constant))
        except ValueError:
            pass

    # 若前 64 KiB 尚未出现顶层 files 键，仅在总大小不超过 2 MiB 时回退完整读取。
    stream.seek(len(head))
    rest = stream.read(MAX_RECEIPT_BYTES - len(head) + 1)
    if len(head) + len(rest) > MAX_RECEIPT_BYTES:
        return None
    try:
        return cast(
            object,
            json.loads((head + rest).decode("utf-8-sig"), parse_constant=_reject_json_constant),
        )
    except (UnicodeDecodeError, ValueError):
        return None


def _stream_ends_with_closing_brace(stream: io.BufferedReader) -> bool:
    """只读文件末尾至多 256 字节确认 JSON 顶层对象已完整闭合，拒绝半截损坏文件。"""
    end_pos = stream.seek(0, os.SEEK_END)
    if end_pos <= 0:
        return False
    stream.seek(max(0, end_pos - _TAIL_CHECK_BYTES))
    tail = stream.read(_TAIL_CHECK_BYTES).rstrip()
    return tail.endswith(b"}")


def _extract_header_before_files_key(text: str) -> str | None:
    """在字符串感知的顶层（depth == 1）扫描 `"files":` 键，截取其前序逗号并补齐 `}` 闭合。"""
    length = len(text)
    idx = 0
    while idx < length and text[idx].isspace():
        idx += 1
    if idx >= length or text[idx] != "{":
        return None

    depth = 0
    last_top_comma = -1
    while idx < length:
        ch = text[idx]
        if ch == '"':
            end_quote = _scan_json_string_end(text, idx + 1)
            if end_quote < 0:
                return None
            if depth == 1:
                after = end_quote + 1
                while after < length and text[after].isspace():
                    after += 1
                if after < length and text[after] == ":":
                    try:
                        key_name = json.loads(text[idx : end_quote + 1])
                    except ValueError:
                        return None
                    if key_name == "files" and last_top_comma > 0:
                        return text[:last_top_comma] + "\n}"
            idx = end_quote + 1
            continue
        if ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth <= 0:
                return None
        elif ch == "," and depth == 1:
            last_top_comma = idx
        idx += 1
    return None


def _scan_json_string_end(text: str, start_after_quote: int) -> int:
    """返回 JSON 字符串闭合双引号下标；遇到转义符跳过下一字符，未闭合返回 -1。"""
    idx = start_after_quote
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch == "\\":
            idx += 2
            continue
        if ch == '"':
            return idx
        idx += 1
    return -1


# 数据集内部标准结构子目录集合：当用户仅拉取单结构目录（如 /tree/main/meta）时，
# 目录末段是结构名而非子数据集名，必须回退使用仓库名，避免多个仓库都入库成名为 meta 的数据集。
_STRUCTURAL_SUBDIR_NAMES = frozenset(
    {"meta", "data", "videos", "video", "images", "episodes", "annotations", "lerobot"}
)


def _extract_repo_leaf(repo_input: str) -> str:
    """从 org/repo 或 Hugging Face URL 提取仓库名末段（不含 tree/<rev>/<subdir>）。"""
    trimmed = repo_input.strip()
    matched = _HF_URL_RE.match(trimmed)
    if matched:
        parts = [seg for seg in matched.group(1).split("/") if seg]
        if parts and parts[0] in {"datasets", "models", "spaces"}:
            parts = parts[1:]
        if len(parts) >= 2:
            return parts[1]
    cleaned = urlsplit(trimmed).path.strip("/")
    segments = [seg for seg in cleaned.split("/") if seg]
    if segments and segments[0] in {"datasets", "models", "spaces"}:
        segments = segments[1:]
    if len(segments) >= 2 and (len(segments) < 3 or segments[2] in {"tree", "blob"}):
        return segments[1]
    return segments[-1] if segments else "downloaded_dataset"


def derive_repo_dataset_name(
    repo_input: str,
    subdir_param: str | None = None,
    *,
    strip_subdir: bool | None = None,
) -> str:
    """从仓库标识、完整 HF 链接及可选子目录派生可读的默认数据集目录名。

    Args:
        repo_input: `org/repo` 或 `https://huggingface.co/datasets/.../tree/<rev>/<subdir>`。
        subdir_param: 可选用户填写的 `--subdir` 参数文本。
        strip_subdir: 是否剥离单子目录顶层前缀；显式为 False 时保留仓库顶层命名。

    Returns:
        非空单层名称文本（调用方仍会经 `_safe_name` 清洗）。
    """
    repo_leaf = _extract_repo_leaf(repo_input)
    if strip_subdir is False:
        return repo_leaf
    if subdir_param:
        tokens = [tok.strip("/") for tok in subdir_param.strip().split() if tok.strip("/")]
        if len(tokens) == 1:
            sub_leaf = tokens[0].split("/")[-1]
            if sub_leaf and sub_leaf.lower() not in _STRUCTURAL_SUBDIR_NAMES:
                return sub_leaf
        elif len(tokens) > 1:
            return repo_leaf
    trimmed = repo_input.strip()
    matched = _HF_URL_RE.match(trimmed)
    if matched:
        parts = [seg for seg in matched.group(1).split("/") if seg]
        if parts and parts[0] in {"datasets", "models", "spaces"}:
            parts = parts[1:]
        # URL 含 /tree/<rev>/<subdir...> 且末段并非 meta/data/videos 等结构目录时，取子目录末段。
        if len(parts) >= 5 and parts[2] == "tree":
            url_leaf = parts[-1]
            if url_leaf.lower() not in _STRUCTURAL_SUBDIR_NAMES:
                return url_leaf
    return repo_leaf


def build_download_lineage(
    receipt: DownloadReceipt,
    *,
    codebase_version: str,
    now_iso: str,
    job_id: int | None,
    command_line: str | None = None,
    tool_trace: Mapping[str, str | None] | None = None,
) -> LineageRecord:
    """根据 `.download_receipt.json` 构造标准 `来源.json` 下载血缘记录。

    Args:
        receipt: 已解析的下载回执快照。
        codebase_version: 数据集格式版本（未知时传 `"unknown"`）。
        now_iso: 当前 UTC ISO 秒级时刻文本。
        job_id: 平台运行作业编号；终端独立下载经扫描同步入库时传 None。
        command_line: 可选平台执行命令快照。
        tool_trace: 可选工具溯源字典；缺省时回退回执记录的 tool/tool_version。

    Returns:
        `kind="下载"` 的不可变 LineageRecord。

    Raises:
        无。

    Side Effects:
        无。

    Time Semantics:
        同步纯函数。
    """
    params: dict[str, str | int | float | bool | None] = {
        "repo_type": receipt.repo_type,
        "repo_id": receipt.repo_id,
        "revision": receipt.revision,
        "commit": receipt.commit,
        "endpoint": receipt.endpoint,
        "file_count": receipt.file_count,
        "total_bytes": receipt.total_bytes,
    }
    if receipt.source_url:
        params["source_url"] = receipt.source_url
    if receipt.subdirs:
        params["subdirs"] = ",".join(receipt.subdirs)
        params["strip_subdir"] = receipt.strip_subdir
    if command_line:
        params["command"] = command_line
    tool_info: dict[str, str | None] = (
        dict(tool_trace)
        if tool_trace is not None
        else {"name": receipt.tool, "version": receipt.tool_version, "commit": None}
    )
    return LineageRecord(
        record_id=1,
        kind="下载",
        status="完整",
        note=(
            f"由 {receipt.tool} ({receipt.tool_version}) 从 {receipt.repo_id}@{receipt.commit[:12]} "
            f"下载并逐文件校验落盘（{receipt.file_count} 文件）"
        ),
        inputs=(),
        outputs=({"codebase_version": codebase_version},),
        tool=tool_info,
        config=None,
        robot_profile=None,
        parameters=params,
        job_id=job_id,
        started_at=receipt.started_at or now_iso,
        finished_at=receipt.finished_at or now_iso,
        ingest_check={
            "checked_at": now_iso,
            "result": f"已读取 .download_receipt.json 回执（{receipt.file_count} 文件校验通过）",
        },
        recorded_by=ActorStamp(kind="worker", account_id=None, account_name=None, at=now_iso),
    )


def format_receipt_source_note(receipt: DownloadReceipt, *, now_iso: str) -> str:
    """生成写入 14 项 `信息来源与核验日期` 的精简中文下载来源说明。"""
    subdir_suffix = f"/{receipt.subdirs[0]}" if len(receipt.subdirs) == 1 else ""
    return (
        f"开源下载：{receipt.repo_id}{subdir_suffix}@{receipt.commit[:8]}"
        f"（{receipt.tool} {receipt.tool_version}，{now_iso[:10]}）"
    )


def _reject_json_constant(token: str) -> object:
    """拒绝回执 JSON 中的 NaN / Infinity 非标浮点常量。"""
    raise ValueError(f"非法 JSON 常量：{token}")


def _sanitize_utf8(value: str) -> str:
    """转义任何孤立代理码点，防止脏 JSON 字符串污染报告或来源序列化。"""
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8", "backslashreplace").decode("utf-8")


def _str_field(data: JsonObject, key: str) -> str:
    value = data.get(key)
    return _sanitize_utf8(value.strip()) if isinstance(value, str) else ""


def _int_field(data: JsonObject, key: str) -> int:
    value = data.get(key)
    return value if type(value) is int and value >= 0 else 0


def _optional_iso(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        return value
    return None
