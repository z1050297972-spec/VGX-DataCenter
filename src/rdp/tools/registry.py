"""只读工具登记（领域层，M4-01、decisions 1/2），不执行程序或访问数据集。

TOML、SHA-256、lru_cache 和文件访问复用标准库；工具状态和五段诊断是本票业务规则。
源码遍历用 os.scandir/dir_fd；pathlib 递归无法为每个目录打开附加 O_NOATIME 和 O_NOFOLLOW。
README 打开沿用 worker 的 O_NOATIME/EPERM 规则，在此局部实现以避免只读工具领域依赖 worker。
ADR 0006 的 Web 例外及 M4.5-10 仅限登记包、工具程序与 README：禁止读取其他存储根内容。
工具库位于本地系统盘；只接受普通文件，分块读取设总预算，不创建线程或子进程。
"""

import errno
import hashlib
import os
import stat
import time
import tomllib
from collections import OrderedDict
from collections.abc import Generator
from contextlib import closing
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Literal

from pydantic import ValidationError

from rdp.infra.diagnostics import Diagnostic, DiagnosticCategory, DiagnosticLevel, DiagnosticObject
from rdp.tools.manifest import ToolManifest

# 1 MiB 分块限制哈希内存；十秒沿用平台本地只读访问默认预算，使用单调时钟。
_HASH_CHUNK_BYTES = 1024 * 1024
_HASH_TIMEOUT_S = 10.0
# 工具只有几个；保留最近 128 份文件身份，避免重新登记后旧指纹无限积累。
_FINGERPRINT_CACHE_LIMIT = 128
# M4.5-10 将 README 限制为 1 MiB，按原始字节计数，不能按解码后的字符数判断。
_MAX_README_BYTES = 1024 * 1024
# M4.6-01 的源码读取预算：至多 2000 个 Python 文件、合计 64 MiB 原始内容。
_MAX_TREE_FILES = 2000
_MAX_TREE_BYTES = 64 * 1024 * 1024
_TREE_READ_FLAGS = os.O_RDONLY | os.O_NOATIME | os.O_NOFOLLOW | os.O_NONBLOCK
# 源码树摘要短缓存 30 秒，以全部 .py 文件的 (相对路径, dev, ino, size, mtime_ns) 签名立即感知增删改。
_TREE_CACHE_TTL_S = 30.0
_TREE_CACHE_LIMIT = 64
type _TreeEntryStat = tuple[str, int, int, int, int]
type _TreeCacheKey = tuple[str, str, tuple[_TreeEntryStat, ...]]
_TREE_CACHE: OrderedDict[_TreeCacheKey, tuple[float, str]] = OrderedDict()
_TREE_CACHE_LOCK = Lock()


@dataclass(frozen=True)
class _ProgramFile:
    """缓存只比较四项文件身份；路径不影响硬链接之间的缓存复用。

    Attributes:
        identity: st_dev、st_ino、字节大小、纳秒修改时间的四元组，来自本次 stat。
        path: 已核对边界的程序绝对路径，仅缓存未命中时用于打开文件。
    """

    identity: tuple[int, int, int, int]
    path: Path = field(compare=False)


type ToolStatus = Literal["可用", "程序找不到", "指纹不符", "清单无效"]


@dataclass(frozen=True)
class ToolConfiguration:
    """登记包内一份型号配置的读取快照。

    Attributes:
        robot_model: 数据集使用的型号字符串。
        filename: 相对登记包的配置路径。
        content: 完整 UTF-8 配置文本，保留换行。
        sha256: 配置原始字节的完整 SHA-256，64 位小写十六进制。
    """

    robot_model: str
    filename: str
    content: str
    sha256: str


@dataclass(frozen=True)
class RegisteredTool:
    """单个登记包的状态快照，坏清单仍保留目录身份供列表展示。

    Attributes:
        name: 登记包目录名。
        manifest: 已校验清单；清单无效时为 None。
        status: 可用、程序找不到、指纹不符、清单无效之一。
        diagnostics: 按发现顺序的五段诊断元组；可用且源码指纹一致时为空，源码小修漂移时含警告诊断。
        program_path: 工具程序绝对路径；清单无效时为 None。
        configurations: 型号配置快照，按清单顺序；清单无效时为空。
        readme_available: 工具目录内是否存在普通 README 文件；清单无效或路径越界时为 False。
        actual_tree_sha256: 实测 Python 源码目录 SHA-256；未声明源码目录或读取失败时为 None。
    """

    name: str
    manifest: ToolManifest | None
    status: ToolStatus
    diagnostics: tuple[Diagnostic, ...]
    program_path: Path | None
    configurations: tuple[ToolConfiguration, ...]
    readme_available: bool = False
    actual_tree_sha256: str | None = None

    @property
    def fingerprint(self) -> str | None:
        """返回预览及转换回执使用的登记指纹。

        Args:
            无。

        Returns:
            启动器与实测（或登记）源码目录组合、无源码时程序的 64 位小写 SHA-256；清单无效时为 None。

        Raises:
            无。

        Side Effects:
            无；只读取当前清单快照。

        Time Semantics:
            不重新读取文件，不代表调用时重新核对了工具可用性。
        """
        if self.manifest is None:
            return None
        program = self.manifest.program
        tree_digest = self.actual_tree_sha256 or program.tree_sha256
        if tree_digest is None:
            return program.sha256
        # 分隔符及版本前缀固定组合身份，更新并重新登记启动器仍使旧预览失效。
        identity = f"launcher+tree-v1\0{program.path}\0{program.size}\0{program.sha256}\0{program.tree}\0{tree_digest}"
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ToolRegistry:
    """本次读取的工具登记快照，不写数据库索引。

    Attributes:
        items: 按登记包目录名排序的工具元组；目录内没有登记包时为空。
    """

    items: tuple[RegisteredTool, ...]


def load_tool_registry(registry_dir: Path, library_root: Path) -> ToolRegistry:
    """读取登记包与配置，逐个核对工具程序指纹。

    Args:
        registry_dir: 平台登记包根目录，绝对路径；每个直接子目录是一份登记。
        library_root: 本地工具库根目录，绝对路径；只读登记程序并检查 README 是否存在。

    Returns:
        按目录名排序的快照；坏清单仅标记该工具无效，不阻止其他登记。
        程序或源码目录不存在、无法读取或超限为程序找不到，大小或 SHA-256 不匹配为指纹不符。

    Raises:
        OSError: 无法列举登记目录；不把部署读取故障当成空工具库。
        ValueError: 任一根目录不是绝对路径。

    Side Effects:
        无磁盘写入；只读登记包和程序，对 README 只做路径与普通文件检查。
        程序和源码目录以 O_RDONLY | O_NOATIME | O_NOFOLLOW 打开，失败不退回普通读取。
        源码目录只读至多 2000 个 .py、合计 64 MiB，不跟随符号链接，不缓存目录摘要。
        进程内缓存文件身份对应的 SHA-256，最多保留 128 项；不启动线程或子进程。

    Time Semantics:
        每次读取清单和配置；指纹按 (st_dev, st_ino, st_size, st_mtime_ns) 复用。
        本地普通文件同步读取，程序与源码共用十秒单调时间预算，列举及分块间检查，无重试。
    """
    if not registry_dir.is_absolute() or not library_root.is_absolute():
        raise ValueError("登记包与工具库必须使用绝对路径")
    return ToolRegistry(
        tuple(
            _load_tool(package, registry_dir, library_root)
            for package in sorted(registry_dir.iterdir())
            if package.is_dir()
        )
    )


def _contained_path(root: Path, relative: str) -> Path:
    """解析软链接后限制到指定根内，禁止清单路径借软链接读到其他数据。"""
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f"路径越出登记边界：{relative}")
    return path


def read_tool_readme(tool: RegisteredTool, library_root: Path) -> str:
    """读取已登记工具本体目录内的 UTF-8 README。

    Args:
        tool: 本次登记快照中的工具；必须含已校验的清单。
        library_root: 本地工具库根目录，必须为绝对路径，不接受客户端路径。

    Returns:
        不超过 1 MiB 原始字节的 UTF-8 文本，保留换行；允许空文件。

    Raises:
        FileNotFoundError: 工具目录或 README.md 不存在。
        ValueError: 清单无效、根路径非绝对、路径越界、非普通文件、超过 1 MiB 或编码非 UTF-8。
        OSError: 文件无法打开或读取，包括路径在打开前变成软链接。

    Side Effects:
        只读 README；优先 O_NOATIME，仅 EPERM 时退回普通只读，此时文件系统可能更新访问时间。
        不修改文件内容、不执行工具、不缓存说明文本。

    Time Semantics:
        同步读取本地普通文件，单次最多读取 1 MiB 加一个判界字节；每次调用重新读取，无重试。
    """
    if not library_root.is_absolute():
        raise ValueError("工具库必须使用绝对路径")
    if tool.manifest is None:
        raise ValueError("工具清单无效，无法定位 README.md")
    directory = _contained_path(library_root, tool.manifest.tool.directory)
    readme = _contained_path(directory, "README.md")
    # NONBLOCK 防止误配 FIFO 卡住线程；NOFOLLOW 防止已解析的末级路径被换成链接。
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW
    try:
        descriptor = os.open(readme, flags | os.O_NOATIME)
    except OSError as error:
        if error.errno != errno.EPERM:
            raise
        descriptor = os.open(readme, flags)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("README.md 必须是普通文件")
        if metadata.st_size > _MAX_README_BYTES:
            raise ValueError("README.md 超过 1 MiB 上限")
        # 文件可能在 stat 后增长，因此实际读取仍须有界，不能只相信先前的大小。
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            content = stream.read(_MAX_README_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(content) > _MAX_README_BYTES:
        raise ValueError("README.md 超过 1 MiB 上限")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("README.md 必须使用 UTF-8 编码") from error


def _readme_available(directory: Path) -> bool:
    """摘要只探测普通文件存在性，不读正文；README 故障不改变工具的运行状态。"""
    try:
        return _contained_path(directory, "README.md").is_file()
    except (OSError, ValueError):
        return False


def _load_tool(package: Path, registry_dir: Path, library_root: Path) -> RegisteredTool:
    """隔离单份登记包的输入和文件读取错误，不吞掉程序缺陷。"""
    try:
        return _load_valid_tool(package, registry_dir, library_root)
    except (OSError, ValueError) as error:
        actual = (
            "；".join(
                f"{'.'.join(map(str, detail['loc'])) or 'tool.toml'}：{detail['msg']}"
                for detail in error.errors(include_input=False, include_url=False)
            )
            if isinstance(error, ValidationError)
            else str(error)
        )
        diagnostic = Diagnostic(
            level=DiagnosticLevel.ERROR,
            category=DiagnosticCategory.INPUT,
            stage="工具登记",
            source="平台",
            objects=(
                DiagnosticObject(key="tool", value=package.name),
                DiagnosticObject(key="manifest", value=str(package / "tool.toml")),
            ),
            rule="tools.manifest",
            actual=actual,
            expected="符合 schema_version=1 且配置文件位于登记包内的清单",
            consequence="不能用于转换",
            next_step="请执行线修正登记包并重新检查",
        )
        return RegisteredTool(package.name, None, "清单无效", (diagnostic,), None, ())


def _load_valid_tool(package: Path, registry_dir: Path, library_root: Path) -> RegisteredTool:
    """读取一份完整有效的登记及配置，再核对程序，保持两类故障的状态区别。"""
    safe_package = _contained_path(registry_dir, package.name)
    manifest_file = _contained_path(safe_package, "tool.toml")
    manifest = ToolManifest.model_validate(
        tomllib.loads(manifest_file.read_text(encoding="utf-8")),
        context={"package_dir": package},
    )
    configurations = tuple(
        _read_configuration(safe_package, model, filename)
        for model, filename in manifest.models.items()
    )
    directory = _contained_path(library_root, manifest.tool.directory)
    program = _contained_path(directory, manifest.program.path)
    deadline = time.monotonic() + _HASH_TIMEOUT_S
    status, diagnostics = _program_status(manifest, program)
    # 启动器先通过再读源码，避免给损坏程序继续做无意义的目录遍历。
    tree, tree_sha256 = manifest.program.tree, manifest.program.tree_sha256
    actual_tree_sha256: str | None = None
    if status == "可用" and tree is not None and tree_sha256 is not None:
        status, diagnostics, actual_tree_sha256 = _tree_status(
            manifest.tool.name, directory, tree, tree_sha256, deadline
        )
    return RegisteredTool(
        package.name,
        manifest,
        status,
        diagnostics,
        program,
        configurations,
        readme_available=_readme_available(directory),
        actual_tree_sha256=actual_tree_sha256,
    )


def _read_configuration(package: Path, model: str, filename: str) -> ToolConfiguration:
    """从同一份原始字节生成配置全文和哈希，避免两次读到不同版本。"""
    data = _contained_path(package, filename).read_bytes()
    return ToolConfiguration(
        model, filename, data.decode("utf-8"), hashlib.sha256(data).hexdigest()
    )


def _program_status(
    manifest: ToolManifest, program: Path
) -> tuple[ToolStatus, tuple[Diagnostic, ...]]:
    """大小不同立即拒绝，否则读取或复用指纹；文件读取错误归入不可用状态。"""
    expected = f"sha256 {manifest.program.sha256[:12]}，{manifest.program.size} 字节"
    try:
        metadata = program.stat()
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError("工具程序不是普通文件")
        if metadata.st_size != manifest.program.size:
            actual = f"sha256 未计算（大小不同），{metadata.st_size} 字节"
        else:
            digest = _fingerprint(_ProgramFile(_file_identity(metadata), program))
            if digest == manifest.program.sha256:
                return "可用", ()
            actual = f"sha256 {digest[:12]}，{metadata.st_size} 字节"
    except OSError as error:
        return "程序找不到", (
            _diagnostic(
                manifest.tool.name,
                program,
                actual=f"程序不存在或无法读取（{type(error).__name__}）",
                expected=expected,
                status="程序找不到",
            ),
        )
    return "指纹不符", (
        _diagnostic(
            manifest.tool.name, program, actual=actual, expected=expected, status="指纹不符"
        ),
    )


@lru_cache(maxsize=_FINGERPRINT_CACHE_LIMIT)
def _fingerprint(program: _ProgramFile) -> str:
    """仅缓存完整且读取期间未变化的普通文件，以文件身份复用而不是以路径复用。"""
    deadline = time.monotonic() + _HASH_TIMEOUT_S
    # 非阻塞打开避免意外的 FIFO 等待；NOFOLLOW 防止解析后末级路径被换成链接。
    descriptor = os.open(program.path, os.O_RDONLY | os.O_NOATIME | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        if _file_identity(os.fstat(stream.fileno())) != program.identity:
            raise OSError("程序在读取前变化")
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(_HASH_CHUNK_BYTES), b""):
            if time.monotonic() >= deadline:
                raise TimeoutError("程序指纹读取超时")
            digest.update(chunk)
        if _file_identity(os.fstat(stream.fileno())) != program.identity:
            raise OSError("程序在读取期间变化")
    return digest.hexdigest()


def _file_identity(metadata: os.stat_result) -> tuple[int, int, int, int]:
    """集中指纹缓存的文件身份，修改时间使用文件系统的纳秒整数而非浮点秒。"""
    return metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns


def _tree_status(
    name: str, directory: Path, tree: str, expected_digest: str, deadline: float
) -> tuple[ToolStatus, tuple[Diagnostic, ...], str | None]:
    """源码缺失仍阻断；源码小修漂移时保留可用状态并记警告，由血缘忠实记录实测指纹。"""
    expected = f"源码目录 sha256 {expected_digest[:12]}"
    try:
        digest = _tree_fingerprint(directory, tree, deadline, use_cache=True)
    except OSError as error:
        return (
            "程序找不到",
            (
                _diagnostic(
                    name,
                    directory / tree,
                    actual=f"源码目录不存在或无法读取（{error}）",
                    expected=expected,
                    status="程序找不到",
                ),
            ),
            None,
        )
    if digest == expected_digest:
        return "可用", (), digest
    return (
        "可用",
        (
            Diagnostic(
                level=DiagnosticLevel.WARNING,
                category=DiagnosticCategory.INPUT,
                stage="工具登记",
                source="平台",
                objects=(
                    DiagnosticObject(key="tool", value=name),
                    DiagnosticObject(key="program", value=str(directory / tree)),
                ),
                rule="tools.fingerprint",
                actual=f"源码目录 sha256 {digest[:12]}",
                expected=expected,
                consequence="工具仍可运行，血缘按实际源码指纹记录",
                next_step="如为正式发版改动，可择机同步更新 tool.toml 中的 tree_sha256",
            ),
        ),
        digest,
    )


def _tree_stat_signature(
    descriptor: int, prefix: str, deadline: float
) -> list[_TreeEntryStat] | None:
    """用 scandir 元数据收集全部 .py 文件签名；若含非普通文件或超预算则返回 None 退回逐文件核验。"""
    _check_tree_deadline(deadline)
    collected: list[_TreeEntryStat] = []
    with os.scandir(descriptor) as entries:
        for entry in entries:
            _check_tree_deadline(deadline)
            if entry.name == "__pycache__":
                continue
            relative = prefix + entry.name
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(entry.name, _TREE_READ_FLAGS | os.O_DIRECTORY, dir_fd=descriptor)
                try:
                    nested = _tree_stat_signature(child, relative + "/", deadline)
                finally:
                    os.close(child)
                if nested is None:
                    return None
                collected.extend(nested)
            elif entry.name.endswith(".py"):
                if not stat.S_ISREG(info.st_mode):
                    return None
                collected.append(
                    (relative, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                )
            if len(collected) > _MAX_TREE_FILES:
                return None
    return collected


def _tree_fingerprint(
    directory: Path, tree: str, deadline: float, *, use_cache: bool = False
) -> str:
    """以目录描述符逐层打开，防止源码路径中间分量的软链接跳出工具目录。"""
    descriptor = os.open(directory, _TREE_READ_FLAGS | os.O_DIRECTORY)
    try:
        for part in Path(tree).parts:
            child = os.open(part, _TREE_READ_FLAGS | os.O_DIRECTORY, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        cache_key: _TreeCacheKey | None = None
        if use_cache:
            signature = _tree_stat_signature(descriptor, "", deadline)
            if signature is not None and sum(item[3] for item in signature) <= _MAX_TREE_BYTES:
                cache_key = (str(directory), tree, tuple(sorted(signature)))
                now_mono = time.monotonic()
                with _TREE_CACHE_LOCK:
                    cached = _TREE_CACHE.get(cache_key)
                    if cached is not None and now_mono < cached[0]:
                        _TREE_CACHE.move_to_end(cache_key)
                        return cached[1]
        records: list[tuple[str, str]] = []
        total_bytes = 0
        # 中途超限也要显式关闭生成器，立即释放尚在遍历的所有子目录描述符。
        with closing(_source_files(descriptor, "", deadline)) as sources:
            for relative, parent, name in sources:
                if len(records) >= _MAX_TREE_FILES:
                    raise OSError("源码目录超过 2000 个 Python 文件")
                digest, size = _source_digest(parent, name, _MAX_TREE_BYTES - total_bytes, deadline)
                total_bytes += size
                records.append((relative, digest))
        _check_tree_deadline(deadline)
        result = hashlib.sha256()
        for relative, digest in sorted(records):
            result.update(relative.encode("utf-8") + b"\0" + digest.encode("ascii") + b"\n")
        final_digest = result.hexdigest()
        if cache_key is not None:
            with _TREE_CACHE_LOCK:
                _TREE_CACHE[cache_key] = (time.monotonic() + _TREE_CACHE_TTL_S, final_digest)
                _TREE_CACHE.move_to_end(cache_key)
                while len(_TREE_CACHE) > _TREE_CACHE_LIMIT:
                    _TREE_CACHE.popitem(last=False)
        return final_digest
    finally:
        os.close(descriptor)


def _source_files(descriptor: int, prefix: str, deadline: float) -> Generator[tuple[str, int, str]]:
    """流式遍历已用 NOATIME 打开的目录；不跟随目录链接，Python 文件链接交打开时拒绝。"""
    _check_tree_deadline(deadline)
    with os.scandir(descriptor) as entries:
        for entry in entries:
            _check_tree_deadline(deadline)
            if entry.name == "__pycache__":
                continue
            relative = prefix + entry.name
            if entry.is_dir(follow_symlinks=False):
                child = os.open(entry.name, _TREE_READ_FLAGS | os.O_DIRECTORY, dir_fd=descriptor)
                try:
                    yield from _source_files(child, relative + "/", deadline)
                finally:
                    os.close(child)
            elif entry.name.endswith(".py"):
                yield relative, descriptor, entry.name


def _source_digest(
    parent: int, name: str, remaining_bytes: int, deadline: float
) -> tuple[str, int]:
    """按实际读取量限制剩余预算，拒绝链接、特殊文件及读取期间变化的源码。"""
    _check_tree_deadline(deadline)
    descriptor = os.open(name, _TREE_READ_FLAGS, dir_fd=parent)
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError("源码必须是普通文件")
        if metadata.st_size > remaining_bytes:
            raise OSError("源码目录超过 64 MiB")
        digest = hashlib.sha256()
        size = 0
        # 多读一个判界字节，文件在 stat 后增长也不能突破总读取预算。
        while chunk := stream.read(min(_HASH_CHUNK_BYTES, remaining_bytes - size + 1)):
            _check_tree_deadline(deadline)
            size += len(chunk)
            if size > remaining_bytes:
                raise OSError("源码目录超过 64 MiB")
            digest.update(chunk)
        if _file_identity(metadata) != _file_identity(os.fstat(descriptor)):
            raise OSError("源码在读取期间变化")
    return digest.hexdigest(), size


def _check_tree_deadline(deadline: float) -> None:
    """整个目录共享单调时钟预算，不能为每个文件重新获得十秒。"""
    if time.monotonic() >= deadline:
        raise TimeoutError("源码目录指纹读取超时")


def _diagnostic(
    name: str, program: Path, *, actual: str, expected: str, status: ToolStatus
) -> Diagnostic:
    """给不可用工具保留程序身份和修复指引，沿用平台的五段诊断。"""
    return Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=DiagnosticCategory.INPUT,
        stage="工具登记",
        source="平台",
        objects=(
            DiagnosticObject(key="tool", value=name),
            DiagnosticObject(key="program", value=str(program)),
        ),
        rule="tools.fingerprint" if status == "指纹不符" else "tools.program_missing",
        actual=actual,
        expected=expected,
        consequence="不能用于转换",
        next_step="工具程序已变化，需要执行线重新登记"
        if status == "指纹不符"
        else "请执行线检查工具程序路径与读取权限",
    )


def source_tree_sha256(directory: Path, tree: str) -> str:
    """按工具登记协议重新散列指定的 Python 源码树。

    Args:
        directory: 已登记工具本体的绝对目录，不允许软链接别名。
        tree: 本体内的非空相对子目录名，不接受上级路径。

    Returns:
        按相对源文件名及文件摘要计算的 64 位十六进制 SHA-256。

    Raises:
        ValueError: 本体路径或相对目录不满足登记边界。
        OSError: 读取失败、源码变化、规模或读取时间超限。

    Side Effects:
        无（以 NOATIME 只读打开源码，不缓存文件内容或结果）。

    Time Semantics:
        每次重新读取，使用与登记检查相同的十秒单调时钟预算。
    """
    if (
        directory.resolve() != directory
        or not tree
        or Path(tree).is_absolute()
        or ".." in Path(tree).parts
    ):
        raise ValueError("源码路径超出工具本体")
    return _tree_fingerprint(directory, tree, time.monotonic() + _HASH_TIMEOUT_S)
