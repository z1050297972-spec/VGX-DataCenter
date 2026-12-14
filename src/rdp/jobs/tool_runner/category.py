"""工具分类持久化、目录移动与 `.venv` 路径同步领域逻辑（领域层，ADR 0013）。

负责管理员修改单个工具分类时的并发加锁、`rdp-tool.toml` 保留格式更新、
`<nav_root>/工具/<新分类>/<工具名>` 目录迁移、空分类父目录自动清理、
`.venv/` 纯文本脚本路径前缀同步，以及目标目录冲突拦截与覆盖回滚。
本模块不触碰 `<nav_root>/数据集/`，不依赖 `navwrite.pipeline`/`atomic`（遵守 import-linter Web/Worker 边界）。
"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
import tomllib
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import uuid4

from pydantic import ValidationError

from rdp.infra.diagnostics import (
    ConflictError,
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
    InputError,
)
from rdp.jobs.errors import JobInputError, JobNotFoundError
from rdp.jobs.tool_runner.manifest import (
    MANIFEST_FILENAME,
    TOOL_ID_PATTERN,
    DiscoveredTool,
    ToolManifest,
    scan_tools,
    tools_library_root,
    validate_tool_category,
)

# 跨进程工具目录改写锁等待上限与轮询间隔（秒）；单次目录迁移仅耗时毫秒级，5 秒足以覆盖并发请求。
TOOLS_LOCK_TIMEOUT_S = 5.0
TOOLS_LOCK_POLL_S = 0.05
# 仅对 `.venv/` 内体积不超过 2 MiB 的纯文本文件做路径前缀替换，防止误读大二进制产物。
_MAX_VENV_TEXT_BYTES = 2 * 1024 * 1024
_READ_TOP_KEYS = frozenset({"schema_version", "id", "name", "version"})
_THREAD_LOCKS_GUARD = Lock()
_THREAD_LOCKS: dict[str, Lock] = {}


@dataclass(frozen=True)
class ToolCategoryUpdateResult:
    """工具分类修改并迁移目录后的领域结果快照。

    Attributes:
        tool: 更新并重新扫描后的 DiscoveredTool。
        old_category: 修改前清单中的分类名；未分类时为 None。
        new_category: 修改后生效的规范单分类名。
        old_relative_path: 修改前工具目录相对 `<nav_root>/工具/` 的路径。
        new_relative_path: 修改后工具目录相对 `<nav_root>/工具/` 的路径。
        moved: 目录是否发生实际路径迁移。
    """

    tool: DiscoveredTool
    old_category: str | None
    new_category: str
    old_relative_path: str
    new_relative_path: str
    moved: bool


def update_tool_category(
    nav_root: Path,
    tool_id: str,
    raw_category: str,
    *,
    overwrite: bool = False,
) -> ToolCategoryUpdateResult:
    """更新指定工具的 `rdp-tool.toml` 分类并将工具目录迁入 `<nav_root>/工具/<新分类>/`。

    Args:
        nav_root: 导航层根目录绝对路径。
        tool_id: 目标工具标识，不支持修改。
        raw_category: 新单分类名称（去首尾空白并按规则校验）。
        overwrite: 目标分类下已存在同名目录时是否覆盖；False 时抛 409 ConflictError。

    Returns:
        ToolCategoryUpdateResult，包含迁移后的工具摘要及前后相对路径。

    Raises:
        JobInputError: tool_id 或 category 格式非法（422）。
        JobNotFoundError: 工具不存在（404）。
        InputError: 工具清单损坏或不是目录内自包含 `tool_dir = "."` 清单（400）。
        ConflictError: 存在重复 tool_id、目标分类路径冲突且未允许覆盖，或并发锁超时（409）。
        ExternalError: 文件系统移动、写入或回滚失败（502）。

    Side Effects:
        修改 `<nav_root>/工具/` 下的工具目录位置、`rdp-tool.toml` 及可选 `.venv/` 文本脚本，
        并自动清理已变空的旧分类目录（绝不删除 `<nav_root>/工具` 根目录或 `实验/`）。

    Time Semantics:
        获取本机进程内锁与跨进程 flock 后原子执行；异常时尽力回滚至迁移前状态。
    """
    if not nav_root.is_absolute():
        raise DefectError()
    if re.fullmatch(TOOL_ID_PATTERN, tool_id) is None:
        raise _category_input_error(
            "TOOL_ID_INVALID",
            f"工具标识 {tool_id!r} 格式不合法",
            expected="使用小写字母、数字、下划线或短横线构成的合法 tool_id",
            tool_id=tool_id,
            status_code=422,
        )
    try:
        new_category = validate_tool_category(raw_category)
    except ValueError as error:
        raise _category_input_error(
            "TOOL_CATEGORY_INVALID",
            str(error),
            expected="提供合法的单分类名称",
            tool_id=tool_id,
            status_code=422,
        ) from error

    with _acquire_tools_lock(nav_root, tool_id=tool_id):
        scan = scan_tools(nav_root)
        conflict = next((item for item in scan.conflicts if item.tool_id == tool_id), None)
        if conflict is not None:
            raise ConflictError(
                (
                    Diagnostic(
                        level=DiagnosticLevel.ERROR,
                        category=DiagnosticCategory.CONFLICT,
                        stage="修改工具分类",
                        source="平台",
                        objects=(DiagnosticObject(key="tool_id", value=tool_id),),
                        rule="TOOL_DUPLICATE_ID",
                        actual=f"发现 {len(conflict.manifest_paths)} 份清单声明了相同的 tool_id {tool_id!r}",
                        expected="每个 tool_id 在工具库中仅存在一份 rdp-tool.toml",
                        consequence="未修改分类或移动目录，避免多份清单状态进一步分叉",
                        next_step="请先删除或修正磁盘上重复的 rdp-tool.toml 后再修改分类",
                    ),
                )
            )

        matched = next((item for item in scan.items if item.tool_id == tool_id), None)
        if matched is None:
            raise _category_input_error(
                "TOOL_NOT_FOUND",
                f"工具库中未找到工具 {tool_id}",
                expected="先确认工具目录及 rdp-tool.toml 存在",
                tool_id=tool_id,
                status_code=404,
            )

        library_root = tools_library_root(nav_root).resolve()
        manifest_path = matched.manifest_path
        old_tool_dir = manifest_path.parent
        _validate_movable_tool_location(library_root, manifest_path, old_tool_dir, matched)

        original_bytes, original_mode, original_toml = _read_manifest_text(manifest_path, tool_id)
        old_category = _extract_old_category(original_toml, matched.manifest)
        updated_toml = set_toml_top_level_category(original_toml, new_category)
        _verify_updated_manifest(
            original_toml, updated_toml, tool_id=tool_id, expected_category=new_category
        )

        target_cat_dir = library_root / new_category
        if os.path.lexists(target_cat_dir) and (
            target_cat_dir.is_symlink() or not target_cat_dir.is_dir()
        ):
            raise ConflictError(
                (
                    Diagnostic(
                        level=DiagnosticLevel.ERROR,
                        category=DiagnosticCategory.CONFLICT,
                        stage="修改工具分类",
                        source="平台",
                        objects=(DiagnosticObject(key="category", value=new_category),),
                        rule="TOOL_CATEGORY_TARGET_CONFLICT",
                        actual=f"目标分类路径 {new_category} 已被非目录或软链接占用",
                        expected="目标分类位置不存在同名文件或软链接",
                        consequence="工具未移动，原清单与目录保持不变",
                        next_step="改用其他分类名称或手动清理占用路径后重试",
                    ),
                )
            )

        new_tool_dir = target_cat_dir / old_tool_dir.name
        old_rel = old_tool_dir.relative_to(library_root).as_posix()
        new_rel = new_tool_dir.relative_to(library_root).as_posix()

        if old_tool_dir.resolve() == new_tool_dir.resolve():
            _atomic_write_bytes(
                manifest_path, updated_toml.encode("utf-8"), mode=original_mode, tool_id=tool_id
            )
            moved = False
        else:
            if os.path.lexists(new_tool_dir) and not overwrite:
                raise ConflictError(
                    (
                        Diagnostic(
                            level=DiagnosticLevel.ERROR,
                            category=DiagnosticCategory.CONFLICT,
                            stage="修改工具分类",
                            source="平台",
                            objects=(
                                DiagnosticObject(key="tool_id", value=tool_id),
                                DiagnosticObject(key="category", value=new_category),
                            ),
                            rule="TOOL_CATEGORY_TARGET_EXISTS",
                            actual=f"目标分类「{new_category}」下已存在同名目录 {old_tool_dir.name}",
                            expected="目标路径不存在同名目录，或管理员确认覆盖",
                            consequence="原工具目录与分类保持不变",
                            next_step="在确认弹窗中选择「覆盖」继续，或选择「不覆盖」改选其他分类",
                        ),
                    )
                )
            _move_tool_with_rollback(
                library_root=library_root,
                old_tool_dir=old_tool_dir,
                target_cat_dir=target_cat_dir,
                new_tool_dir=new_tool_dir,
                updated_toml=updated_toml,
                original_bytes=original_bytes,
                manifest_mode=original_mode,
                tool_id=tool_id,
            )
            _cleanup_empty_parent_dirs(old_tool_dir.parent, library_root=library_root)
            moved = True

        refreshed = scan_tools(nav_root)
        updated_item = next((item for item in refreshed.items if item.tool_id == tool_id), None)
        if updated_item is None:
            raise _category_external_error(
                tool_id, "分类保存后重新扫描未找到工具清单", str(new_tool_dir)
            )
        return ToolCategoryUpdateResult(
            tool=updated_item,
            old_category=old_category,
            new_category=new_category,
            old_relative_path=old_rel,
            new_relative_path=new_rel,
            moved=moved,
        )


def set_toml_top_level_category(text: str, new_category: str) -> str:
    """在保留原有注释、空行与其余配置的前提下，更新或插入顶层 `category` 键。

    仅解析并编辑首个 `[table]`/`[[array_of_tables]]` 之前的顶层区域，
    避免误改 `[[params]]` 或 `[[modes]]` 内部的同名键；不使用第三方 TOML 写库。
    """
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    body = text.removeprefix("\ufeff")
    lines = body.splitlines(keepends=True)
    header_idx = _find_first_table_header_line(lines)
    encoded_value = json.dumps(new_category, ensure_ascii=False)

    assignment = _find_top_level_category_span(lines, header_idx)
    if assignment is not None:
        start_idx, end_idx, indent, comment_suffix, newline = assignment
        replacement = f"{indent}category = {encoded_value}{comment_suffix}{newline}"
        new_lines = [*lines[:start_idx], replacement, *lines[end_idx:]]
        return bom + "".join(new_lines)

    insert_at = header_idx
    for idx in range(header_idx):
        stripped = lines[idx].lstrip()
        if any(re.match(rf"^{re.escape(key)}\s*=", stripped) for key in _READ_TOP_KEYS):
            insert_at = idx + 1
    newline = "\r\n" if lines and lines[min(insert_at, len(lines) - 1)].endswith("\r\n") else "\n"
    if insert_at > 0 and not lines[insert_at - 1].endswith(("\n", "\r")):
        lines[insert_at - 1] = lines[insert_at - 1] + newline
    new_lines = [*lines[:insert_at], f"category = {encoded_value}{newline}", *lines[insert_at:]]
    return bom + "".join(new_lines)


def _find_first_table_header_line(lines: list[str]) -> int:
    """定位顶层配置结束、首个 `[section]` 或 `[[section]]` 出现的行号。"""
    multiline_delim: str | None = None
    bracket_depth = 0
    for idx, line in enumerate(lines):
        if multiline_delim is not None:
            multiline_delim = _advance_multiline_string(line, multiline_delim)
            continue
        stripped = line.lstrip()
        if bracket_depth == 0 and stripped.startswith("["):
            return idx
        multiline_delim, bracket_depth = _scan_top_level_line(line, bracket_depth)
    return len(lines)


def _find_top_level_category_span(
    lines: list[str], header_idx: int
) -> tuple[int, int, str, str, str] | None:
    """查找顶层 `category = ...` 的起止行及格式保留信息；不存在时返回 None。"""
    multiline_delim: str | None = None
    bracket_depth = 0
    for idx in range(header_idx):
        line = lines[idx]
        if multiline_delim is not None:
            multiline_delim = _advance_multiline_string(line, multiline_delim)
            continue
        if bracket_depth == 0:
            match = re.match(r"^(\s*)category\s*=\s*(.*)$", line.rstrip("\r\n"))
            if match is not None:
                indent = match.group(1)
                rhs = match.group(2)
                newline = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
                # 处理少见的多行字符串值，确保整段赋值都能被干净替换。
                value_delim = _starts_multiline_string(rhs)
                if value_delim is not None:
                    end_idx = idx + 1
                    cur_delim: str | None = _advance_multiline_string(
                        rhs[len(value_delim) :], value_delim
                    )
                    while cur_delim is not None and end_idx < header_idx:
                        cur_delim = _advance_multiline_string(lines[end_idx], cur_delim)
                        end_idx += 1
                    return idx, end_idx, indent, "", newline
                comment_suffix = _extract_inline_comment(rhs)
                return idx, idx + 1, indent, comment_suffix, newline
        multiline_delim, bracket_depth = _scan_top_level_line(line, bracket_depth)
    return None


def _starts_multiline_string(rhs: str) -> str | None:
    """判断赋值右侧是否以三引号多行字符串开头。"""
    stripped = rhs.lstrip()
    if stripped.startswith('"""'):
        return '"""'
    if stripped.startswith("'''"):
        return "'''"
    return None


def _extract_inline_comment(rhs: str) -> str:
    """提取单行 TOML 值之后保留的行尾 `# ...` 注释（含前导空格）。"""
    quote: str | None = None
    escaped = False
    for idx, ch in enumerate(rhs):
        if quote == '"':
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                quote = None
        elif quote == "'":
            if ch == "'":
                quote = None
        elif ch in {'"', "'"}:
            quote = ch
        elif ch == "#":
            return "  " + rhs[idx:].rstrip()
    return ""


def _advance_multiline_string(segment: str, delim: str) -> str | None:
    """在多行字符串内推进扫描，遇到未转义闭合三引号时返回 None。"""
    pos = 0
    while pos < len(segment):
        if delim == '"""' and segment[pos] == "\\":
            pos += 2
            continue
        if segment.startswith(delim, pos):
            return None
        pos += 1
    return delim


def _scan_top_level_line(line: str, bracket_depth: int) -> tuple[str | None, int]:
    """扫描单行 TOML 词法状态，识别跨行三引号字符串与括号深度。"""
    pos = 0
    quote: str | None = None
    escaped = False
    while pos < len(line):
        ch = line[pos]
        if quote == '"':
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                quote = None
            pos += 1
            continue
        if quote == "'":
            if ch == "'":
                quote = None
            pos += 1
            continue
        if line.startswith('"""', pos):
            rest = _advance_multiline_string(line[pos + 3 :], '"""')
            return rest, bracket_depth
        if line.startswith("'''", pos):
            rest = _advance_multiline_string(line[pos + 3 :], "'''")
            return rest, bracket_depth
        if ch in {'"', "'"}:
            quote = ch
        elif ch == "#":
            break
        elif ch in {"[", "{"}:
            bracket_depth += 1
        elif ch in {"]", "}"} and bracket_depth > 0:
            bracket_depth -= 1
        pos += 1
    return None, bracket_depth


def _validate_movable_tool_location(
    library_root: Path,
    manifest_path: Path,
    old_tool_dir: Path,
    matched: DiscoveredTool,
) -> None:
    """确认清单是 `<nav_root>/工具/` 下的目录内自包含清单，拒绝越界、软链或外置目录。"""
    if manifest_path.is_symlink() or old_tool_dir.is_symlink():
        raise _category_input_error(
            "TOOL_SYMLINK_UNSUPPORTED",
            "不支持通过网页修改软链接工具目录的分类",
            expected="使用真实工具目录与目录内 rdp-tool.toml",
            tool_id=matched.tool_id,
            status_code=400,
        )
    resolved_dir = old_tool_dir.resolve()
    if resolved_dir == library_root or not resolved_dir.is_relative_to(library_root):
        raise _category_input_error(
            "TOOL_LOCATION_UNSUPPORTED",
            "工具目录必须位于 <导航层>/工具/ 的子目录内",
            expected="将工具放在 <导航层>/工具/<分类>/<工具名>/",
            tool_id=matched.tool_id,
            status_code=400,
        )
    if matched.manifest is not None:
        raw_dir = Path(matched.manifest.tool_dir)
        configured_dir = raw_dir if raw_dir.is_absolute() else (old_tool_dir / raw_dir).resolve()
        if configured_dir != resolved_dir:
            raise _category_input_error(
                "TOOL_EXTERNAL_DIR_UNSUPPORTED",
                "仅支持 tool_dir 指向当前目录的独立工具移动分类",
                expected='在 rdp-tool.toml 中设置 tool_dir = "."',
                tool_id=matched.tool_id,
                status_code=400,
            )


def _read_manifest_text(manifest_path: Path, tool_id: str) -> tuple[bytes, int, str]:
    """读取原 `rdp-tool.toml` 字节、权限位及 UTF-8 文本。"""
    try:
        st = manifest_path.lstat()
        raw = manifest_path.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise _category_external_error(
            tool_id, f"读取清单失败：{error}", str(manifest_path)
        ) from error
    return raw, stat.S_IMODE(st.st_mode), text


def _extract_old_category(original_toml: str, manifest: ToolManifest | None) -> str | None:
    """从已解析清单或原始 TOML 提取旧分类名（空串或未填返回 None）。"""
    if manifest is not None:
        return manifest.category
    try:
        parsed = tomllib.loads(original_toml.removeprefix("\ufeff"))
    except tomllib.TOMLDecodeError:
        return None
    raw = parsed.get("category")
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _verify_updated_manifest(
    original_toml: str, updated_toml: str, *, tool_id: str, expected_category: str
) -> None:
    """落盘前验证更新后的 TOML 语法、Schema、其余字段完全未变且 tool_id 未发生变化。"""
    try:
        orig_loaded = dict(tomllib.loads(original_toml.removeprefix("\ufeff")))
        loaded = dict(tomllib.loads(updated_toml.removeprefix("\ufeff")))
        validated = ToolManifest.model_validate(loaded)
    except (tomllib.TOMLDecodeError, ValidationError) as error:
        raise _category_input_error(
            "TOOL_MANIFEST_INVALID",
            f"清单校验失败，无法更新分类：{error}",
            expected="保证 rdp-tool.toml 符合平台清单格式",
            tool_id=tool_id,
            status_code=400,
        ) from error
    orig_loaded.pop("category", None)
    new_loaded = dict(loaded)
    new_loaded.pop("category", None)
    if orig_loaded != new_loaded:
        raise DefectError()
    if validated.id != tool_id or validated.category != expected_category:
        raise DefectError()


def _move_tool_with_rollback(
    *,
    library_root: Path,
    old_tool_dir: Path,
    target_cat_dir: Path,
    new_tool_dir: Path,
    updated_toml: str,
    original_bytes: bytes,
    manifest_mode: int,
    tool_id: str,
) -> None:
    """迁移工具目录、更新清单并同步 `.venv` 纯文本路径；任一步出错尽力回滚。"""
    created_cat_dir = not os.path.lexists(target_cat_dir)
    backup_dir: Path | None = None
    staging_old_dir: Path | None = None
    moved_to_target = False
    manifest_written = False
    venv_backups: list[tuple[Path, bytes, int]] = []
    target_manifest = new_tool_dir / MANIFEST_FILENAME

    try:
        # 若新目标路径位于旧目录内部（例如工具目录与目标分类同名），先移至顶层隐藏临时目录。
        if new_tool_dir.resolve().is_relative_to(old_tool_dir.resolve()):
            staging_old_dir = library_root / f".rdp-move-{old_tool_dir.name}-{uuid4().hex[:8]}"
            shutil.move(str(old_tool_dir), str(staging_old_dir))
            move_source = staging_old_dir
        else:
            move_source = old_tool_dir

        if created_cat_dir:
            target_cat_dir.mkdir(parents=False, exist_ok=True)

        if os.path.lexists(new_tool_dir):
            backup_dir = target_cat_dir / f".rdp-overwrite-{old_tool_dir.name}-{uuid4().hex[:8]}"
            shutil.move(str(new_tool_dir), str(backup_dir))

        shutil.move(str(move_source), str(new_tool_dir))
        moved_to_target = True

        _atomic_write_bytes(
            target_manifest, updated_toml.encode("utf-8"), mode=manifest_mode, tool_id=tool_id
        )
        manifest_written = True

        venv_dir = new_tool_dir / ".venv"
        if not venv_dir.is_symlink() and venv_dir.is_dir():
            venv_backups = _rewrite_venv_paths(
                venv_dir,
                old_dir=old_tool_dir,
                new_dir=new_tool_dir,
                tool_id=tool_id,
            )

        if backup_dir is not None and os.path.lexists(backup_dir):
            _remove_tree_no_follow(backup_dir)
    except Exception as error:
        for path, prev_bytes, mode in reversed(venv_backups):
            with suppress(OSError, ExternalError):
                _atomic_write_bytes(path, prev_bytes, mode=mode, tool_id=tool_id)
        if manifest_written and target_manifest.is_file():
            with suppress(OSError, ExternalError):
                _atomic_write_bytes(
                    target_manifest, original_bytes, mode=manifest_mode, tool_id=tool_id
                )
        if moved_to_target and os.path.lexists(new_tool_dir):
            with suppress(OSError):
                shutil.move(str(new_tool_dir), str(old_tool_dir))
        elif staging_old_dir is not None and os.path.lexists(staging_old_dir):
            with suppress(OSError):
                shutil.move(str(staging_old_dir), str(old_tool_dir))
        if backup_dir is not None and os.path.lexists(backup_dir):
            with suppress(OSError):
                shutil.move(str(backup_dir), str(new_tool_dir))
        if created_cat_dir and target_cat_dir.is_dir():
            with suppress(OSError):
                if not any(target_cat_dir.iterdir()):
                    target_cat_dir.rmdir()
        if isinstance(error, (InputError, ConflictError, ExternalError, DefectError)):
            raise
        raise _category_external_error(
            tool_id, f"移动工具目录失败：{error}", str(new_tool_dir)
        ) from error


def _rewrite_venv_paths(
    venv_dir: Path, *, old_dir: Path, new_dir: Path, tool_id: str
) -> list[tuple[Path, bytes, int]]:
    """替换 `.venv` 内纯文本脚本的旧路径前缀，跳过软链接与二进制文件，保持原权限。"""
    replacements: list[tuple[str, str]] = [(str(old_dir), str(new_dir))]
    old_res = str(old_dir.resolve())
    new_res = str(new_dir.resolve())
    if old_res != str(old_dir) or new_res != str(new_dir):
        replacements.append((old_res, new_res))
    # 长前缀优先，避免短前缀局部命中导致二次替换错位。
    replacements.sort(key=lambda pair: len(pair[0]), reverse=True)

    candidates: list[Path] = []
    cfg = venv_dir / "pyvenv.cfg"
    candidates.append(cfg)
    for sub in ("bin", "sbin"):
        subdir = venv_dir / sub
        if not subdir.is_symlink() and subdir.is_dir():
            candidates.extend(sorted(subdir.iterdir(), key=lambda p: p.name))
    lib_dir = venv_dir / "lib"
    if not lib_dir.is_symlink() and lib_dir.is_dir():
        for py_dir in sorted(lib_dir.iterdir(), key=lambda p: p.name):
            if py_dir.is_symlink() or not py_dir.is_dir():
                continue
            site_dir = py_dir / "site-packages"
            if not site_dir.is_symlink() and site_dir.is_dir():
                for entry in sorted(site_dir.iterdir(), key=lambda p: p.name):
                    if entry.suffix in {".pth", ".egg-link"}:
                        candidates.append(entry)

    backups: list[tuple[Path, bytes, int]] = []
    for candidate in candidates:
        if not os.path.lexists(candidate) or candidate.is_symlink() or not candidate.is_file():
            continue
        st = candidate.lstat()
        if st.st_size > _MAX_VENV_TEXT_BYTES:
            continue
        raw = candidate.read_bytes()
        if b"\x00" in raw:
            continue
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        updated = content
        for src_prefix, dst_prefix in replacements:
            if src_prefix in updated:
                updated = updated.replace(src_prefix, dst_prefix)
        if updated != content:
            mode = stat.S_IMODE(st.st_mode)
            backups.append((candidate, raw, mode))
            _atomic_write_bytes(candidate, updated.encode("utf-8"), mode=mode, tool_id=tool_id)
    return backups


def _cleanup_empty_parent_dirs(start_dir: Path, *, library_root: Path) -> None:
    """自底向上清理已变空的旧分类父目录，绝不删除 `<nav_root>/工具` 根目录或 `实验/`。"""
    current = start_dir
    while True:
        resolved = current.resolve()
        if resolved == library_root or not resolved.is_relative_to(library_root):
            break
        if current.name == "实验" or current.is_symlink() or not current.is_dir():
            break
        try:
            if any(current.iterdir()):
                break
            current.rmdir()
        except OSError:
            break
        current = current.parent


def _remove_tree_no_follow(target: Path) -> None:
    """不跟随软链接安全删除覆盖备份目录。"""
    if not os.path.lexists(target):
        return
    if target.is_symlink() or target.is_file():
        target.unlink(missing_ok=True)
        return
    for root_str, dirnames, filenames in os.walk(target, topdown=False, followlinks=False):
        current = Path(root_str)
        for name in filenames:
            (current / name).unlink(missing_ok=True)
        for name in dirnames:
            sub = current / name
            if sub.is_symlink():
                sub.unlink(missing_ok=True)
            else:
                with suppress(FileNotFoundError):
                    sub.rmdir()
    with suppress(FileNotFoundError):
        target.rmdir()


def _atomic_write_bytes(path: Path, payload: bytes, *, mode: int, tool_id: str) -> None:
    """同目录临时文件 + fchmod + fsync + os.replace 原子写入，保留原文件权限。"""
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.rdp-tmp-",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), mode)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    except OSError as error:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
        raise _category_external_error(tool_id, f"原子写入文件失败：{error}", str(path)) from error


def _tools_lock_path(nav_root: Path) -> Path:
    """按 nav_root 真实路径 SHA-256 前 16 位派生跨进程锁文件路径，绝不写入导航层目录。"""
    canonical = os.path.realpath(nav_root)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    filename = f"rdp-tools-{digest}.lock"
    run_user = Path(f"/run/user/{os.getuid()}")
    if run_user.is_dir() and os.access(run_user, os.W_OK | os.X_OK):
        return run_user / filename
    return Path(tempfile.gettempdir()) / filename


def _thread_lock_for(key: str) -> Lock:
    """为同一工具库路径提供稳定的进程内互斥锁，隔离不同测试临时目录。"""
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def _acquire_tools_lock(nav_root: Path, *, tool_id: str) -> Generator[None]:
    """同时获取进程内线程锁与跨进程 flock，串行化对 `<nav_root>/工具/` 的结构写入。"""
    lock_path = _tools_lock_path(nav_root)
    thread_lock = _thread_lock_for(str(lock_path))
    deadline = time.monotonic() + TOOLS_LOCK_TIMEOUT_S
    acquired_thread = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _lock_timeout_error(tool_id, lock_path)
        if thread_lock.acquire(timeout=min(TOOLS_LOCK_POLL_S, remaining)):
            acquired_thread = True
            break
    fd: int | None = None
    try:
        try:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        except OSError as error:
            raise _category_external_error(
                tool_id, f"打开工具目录写锁失败：{error}", str(lock_path)
            ) from error
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _lock_timeout_error(tool_id, lock_path) from None
                time.sleep(min(TOOLS_LOCK_POLL_S, remaining))
            except OSError as error:
                raise _category_external_error(
                    tool_id, f"获取工具目录写锁失败：{error}", str(lock_path)
                ) from error
        yield
    finally:
        if fd is not None:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with suppress(OSError):
                os.close(fd)
        if acquired_thread:
            thread_lock.release()


def _lock_timeout_error(tool_id: str, lock_path: Path) -> ConflictError:
    """构造工具目录写锁等待超时的 409 冲突诊断。"""
    return ConflictError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.CONFLICT,
                stage="修改工具分类",
                source="平台",
                objects=(
                    DiagnosticObject(key="tool_id", value=tool_id),
                    DiagnosticObject(key="lock_file", value=str(lock_path)),
                ),
                rule="TOOL_CATEGORY_LOCK_TIMEOUT",
                actual=f"等待工具目录写锁超过 {TOOLS_LOCK_TIMEOUT_S:g} 秒",
                expected="同时只有一次工具分类调整操作执行",
                consequence="本次分类修改未执行",
                next_step="稍后刷新工具清单重试",
            ),
        )
    )


def _category_input_error(
    rule: str,
    actual: str,
    *,
    expected: str,
    tool_id: str,
    status_code: int,
) -> InputError:
    """构造分类更新输入校验错误诊断。"""
    diagnostics = (
        Diagnostic(
            level=DiagnosticLevel.ERROR,
            category=DiagnosticCategory.INPUT,
            stage="修改工具分类",
            source="平台",
            objects=(DiagnosticObject(key="tool_id", value=tool_id),),
            rule=rule,
            actual=actual,
            expected=expected,
            consequence="工具分类与目录位置未改变",
            next_step="检查工具标识与分类名称后重试",
        ),
    )
    if status_code == 404:
        return JobNotFoundError(diagnostics)
    if status_code == 422:
        return JobInputError(diagnostics)
    return InputError(diagnostics)


def _category_external_error(tool_id: str, actual: str, target: str) -> ExternalError:
    """构造文件系统移动或写入失败诊断。"""
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage="修改工具分类",
                source="平台",
                objects=(
                    DiagnosticObject(key="tool_id", value=tool_id),
                    DiagnosticObject(key="path", value=target),
                ),
                rule="TOOL_CATEGORY_IO",
                actual=actual,
                expected="工具目录及清单文件可正常读写与改名",
                consequence="本次工具分类修改未生效（已尝试恢复原状态）",
                next_step="检查目录权限与磁盘状态后重试",
            ),
        )
    )
