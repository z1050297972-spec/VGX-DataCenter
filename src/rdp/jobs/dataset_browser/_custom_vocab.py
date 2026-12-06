"""自定义场景与任务推荐词表的状态目录持久化（领域层）。

职责与边界：
- 允许团队在不发版、不绑定具体数据集前预先新增自定义场景或任务标签（编码 + 可选中文显示名），
  也允许直接删除尚未被数据集引用的预建自定义标签；
- 存储于数据库同目录 `classification-vocabulary.json`（内存引擎使用进程内映射），采用临时文件 + os.replace
  原子写入，不改动 SQLite 迁移版本（保持 0023_platform_v2_foundation 冻结契约），绝不触碰导航层或存储根。
"""

import json
import os
import tempfile
import threading
from contextlib import suppress
from pathlib import Path
from typing import Literal, cast
from weakref import WeakKeyDictionary

from sqlalchemy import Engine

from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
)
from rdp.jobs.dataset_browser.errors import DatasetQueryError
from rdp.jobs.datasets import vocabulary

ClassificationKind = Literal["scene", "tasks"]

_LOCK = threading.Lock()
_MEMORY_STORE: WeakKeyDictionary[
    Engine, dict[ClassificationKind, list[vocabulary.VocabularyTerm]]
] = WeakKeyDictionary()
_FILENAME = "classification-vocabulary.json"
_MAX_CUSTOM_TERMS = 500
# 自定义词表状态文件读取上限（4 MiB），防止异常膨胀文件耗尽内存。
_MAX_VOCAB_BYTES = 4 * 1024 * 1024


def _reject_json_constant(token: str) -> object:
    """拒绝词表 JSON 中的 NaN / Infinity 非标浮点常量。"""
    raise ValueError(f"非法 JSON 常量：{token}")


def _vocab_file(engine: Engine) -> Path | None:
    """从受管 SQLite 引擎解析同级词表文件路径；内存库返回 None。"""
    db_path = engine.url.database
    if not db_path or db_path == ":memory:":
        return None
    resolved = Path(db_path)
    if not resolved.is_absolute():
        return None
    return resolved.parent / _FILENAME


def _validate_term_text(raw: str, field_name: str) -> str:
    """去首尾空白并校验长度与控制字符。"""
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 128 or any(ord(ch) < 32 for ch in cleaned):
        raise DatasetQueryError(invalid_field(field_name, "1 至 128 个非控制字符").diagnostics)
    if cleaned == vocabulary.UNLABELED:
        raise DatasetQueryError(
            invalid_field(field_name, "不能使用筛选保留字 unlabeled").diagnostics
        )
    return cleaned


def _builtin_codes(kind: ClassificationKind) -> set[str]:
    terms = vocabulary.SCENES if kind == "scene" else vocabulary.TASKS
    return {term.code for term in terms}


def _read_unlocked(
    engine: Engine,
) -> dict[ClassificationKind, list[vocabulary.VocabularyTerm]]:
    path = _vocab_file(engine)
    if path is None:
        stored = _MEMORY_STORE.get(engine)
        if stored is None:
            return {"scene": [], "tasks": []}
        return {"scene": list(stored["scene"]), "tasks": list(stored["tasks"])}
    if path.is_symlink() or not path.is_file():
        return {"scene": [], "tasks": []}
    try:
        with path.open("rb") as stream:
            raw_bytes = stream.read(_MAX_VOCAB_BYTES + 1)
        if len(raw_bytes) > _MAX_VOCAB_BYTES:
            return {"scene": [], "tasks": []}
        raw = json.loads(raw_bytes.decode("utf-8-sig"), parse_constant=_reject_json_constant)
    except (OSError, UnicodeDecodeError, ValueError):
        return {"scene": [], "tasks": []}
    if not isinstance(raw, dict):
        return {"scene": [], "tasks": []}
    result: dict[ClassificationKind, list[vocabulary.VocabularyTerm]] = {
        "scene": [],
        "tasks": [],
    }
    for kind in ("scene", "tasks"):
        items = cast(dict[str, object], raw).get(kind)
        if not isinstance(items, list):
            continue
        builtin = _builtin_codes(kind)
        seen: set[str] = set()
        for entry in cast(list[object], items):
            if not isinstance(entry, dict):
                continue
            entry_dict = cast(dict[str, object], entry)
            code = entry_dict.get("code")
            name = entry_dict.get("name")
            if (
                isinstance(code, str)
                and isinstance(name, str)
                and code
                and code not in builtin
                and code != vocabulary.UNLABELED
                and code not in seen
            ):
                seen.add(code)
                result[kind].append(vocabulary.VocabularyTerm(code=code, name=name or code))
    return result


def _write_unlocked(
    engine: Engine, data: dict[ClassificationKind, list[vocabulary.VocabularyTerm]]
) -> None:
    path = _vocab_file(engine)
    if path is None:
        _MEMORY_STORE[engine] = {
            "scene": list(data["scene"]),
            "tasks": list(data["tasks"]),
        }
        return
    payload = {
        "scene": [{"code": t.code, "name": t.name} for t in data["scene"]],
        "tasks": [{"code": t.code, "name": t.name} for t in data["tasks"]],
    }
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.tmp-",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(payload, ensure_ascii=False, indent=2))
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    except OSError as error:
        raise ExternalError(
            (
                Diagnostic(
                    level=DiagnosticLevel.ERROR,
                    category=DiagnosticCategory.EXTERNAL,
                    stage="自定义分类词表",
                    source="平台",
                    objects=(DiagnosticObject(key="path", value=str(path)),),
                    rule="CUSTOM_VOCAB_IO",
                    actual="写入自定义分类词表状态文件失败",
                    expected="状态目录具备写权限且有足够磁盘空间",
                    consequence="本次词表变更未保存",
                    next_step="检查平台状态目录权限与剩余磁盘空间后重试",
                ),
            )
        ) from error
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def load_custom_terms(
    engine: Engine,
) -> tuple[tuple[vocabulary.VocabularyTerm, ...], tuple[vocabulary.VocabularyTerm, ...]]:
    """读取当前已登记的自定义（场景词表, 任务词表）。"""
    with _LOCK:
        data = _read_unlocked(engine)
    return tuple(data["scene"]), tuple(data["tasks"])


def upsert_custom_term(
    engine: Engine,
    *,
    kind: ClassificationKind,
    code: str,
    name: str | None = None,
) -> None:
    """新增或更新一条自定义场景/任务推荐词表项。"""
    clean_code = _validate_term_text(code, "code")
    if clean_code in _builtin_codes(kind):
        raise DatasetQueryError(
            invalid_field("code", "编码与内置推荐词表冲突，请使用新编码").diagnostics
        )
    clean_name = _validate_term_text(name, "name") if name and name.strip() else clean_code
    with _LOCK:
        data = _read_unlocked(engine)
        existing = [item for item in data[kind] if item.code != clean_code]
        if len(existing) >= _MAX_CUSTOM_TERMS:
            raise DatasetQueryError(
                invalid_field("code", f"自定义词表数量已达上限 {_MAX_CUSTOM_TERMS}").diagnostics
            )
        existing.append(vocabulary.VocabularyTerm(code=clean_code, name=clean_name))
        existing.sort(key=lambda item: item.code)
        data[kind] = existing
        _write_unlocked(engine, data)


def remove_custom_term(
    engine: Engine,
    *,
    kind: ClassificationKind,
    code: str,
) -> None:
    """从预建自定义词表中移除指定编码（若不存在则幂等忽略）。"""
    clean_code = _validate_term_text(code, "code")
    with _LOCK:
        data = _read_unlocked(engine)
        data[kind] = [item for item in data[kind] if item.code != clean_code]
        _write_unlocked(engine, data)
