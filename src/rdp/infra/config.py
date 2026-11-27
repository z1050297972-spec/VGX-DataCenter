"""基础层的平台配置契约，只读 TOML，不创建状态目录、不配置日志。

依据 M0 工单 03 的 C1-C3、spec S1/S3；不依赖 state、logging 或入口层。
解析用标准库 tomllib，字段校验用已批准的 pydantic；只补配置来源和路径展开规则。
四类异常及诊断对象属于第 04 张，本票暂用内建 ValueError/OSError，不建平行异常体系。
"""

import logging
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from typing import Annotated, Literal, Self, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from rdp.infra.ids import JOB_TYPE_KEY_PATTERN
from rdp.infra.version import deployment_layout

logger = logging.getLogger(__name__)

# 09 号决策票限定四级；配置、运行日志设置共用此类型，避免两份枚举漂移。
type LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
# 工单 03 已批准：保留期上限为 3650 天，防止误填大数导致无限制保留。
MAX_RETENTION_DAYS = 3650
# M0 spec S1：平台状态目录的缺省位置，相对于显式注入的用户 home。
_DEFAULT_STATE_DIR_RELATIVE = Path(".local/share/rdp")
# 工单 03「范围」：未指定 RDP_CONFIG 时，只读取 home 下的这一份配置。
_DEFAULT_CONFIG_FILE_RELATIVE = Path(".config/rdp/config.toml")
# Python 3.12 的 tomllib 只在异常文本尾部给出位置；限定匹配范围以避免回显文档内容。
_TOML_ERROR_POSITION = re.compile(r"\(at (line [0-9]+, column [0-9]+|end of document)\)$")

# 第 10 张规定的唯一内置导航层位置；存储根没有机器相关默认值，必须由运维登记。
DEFAULT_NAV_ROOT = Path("/mnt/datasets")
# L2 默认十秒；0.1 秒允许本地快速失败，60 秒上限避免误配造成作业长期等待。
DEFAULT_STORAGE_ACCESS_TIMEOUT_S = 10.0
MIN_STORAGE_ACCESS_TIMEOUT_S = 0.1
MAX_STORAGE_ACCESS_TIMEOUT_S = 60.0
# 登记来源必须能无歧义分出主机与绝对导出；IPv6 的冒号只能位于方括号内。
_NFS_EXPORT_PATTERN = re.compile(r"(?:\[[^\[\]\s/\x00]+\]|[^:\[\]\s/\x00]+):/[^\s\x00]*")


class StorageRootConfig(BaseModel):
    """不可变存储根登记（10、ADR 0006），校验配置形状，不探测设备或数据目录。

    Attributes:
        name: 复用 JOB_TYPE_KEY_PATTERN，1-64 个 ASCII 小写字母、数字或下划线，首字符为字母。
        path: 绝对 Path，不含 NUL、..，不展开 home、不解析软链接、不要求存在。
        uuid: ext4 的小写标准连字符 UUID 文本；与 nfs_export 恰好填一项。
        nfs_export: NFS 来源，服务器:绝对导出路径，服务器非空，IPv6 用方括号；
            不含空白/NUL、不做 DNS、别名或末尾斜杠归一化，与挂载表逐字比较。
        writable: 严格 bool，默认 False；表示平台写入许可，不等于内核挂载选项。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, hide_input_in_errors=True)
    # Pydantic 的 pattern 是搜索语义，必须加锚点才能沿用类型键的整串匹配契约。
    name: str = Field(pattern=f"^{JOB_TYPE_KEY_PATTERN}$")
    path: Path
    uuid: str | None = None
    nfs_export: str | None = None
    writable: bool = False

    @model_validator(mode="after")
    def validate_registration(self) -> Self:
        """校验单个登记的路径与互斥挂载来源。

        Args:
            无。

        Returns:
            当前不可变登记；UUID 形状由标准库 uuid.UUID 核验，不尝试找设备。

        Raises:
            ValueError: 路径不是绝对路径或含 NUL/..，两种来源同填或都不填，
                UUID 不是小写标准连字符形式，或 NFS 来源形状不合法；模型包装为 ValidationError。

        Side Effects:
            无；不 stat 路径，也不读取挂载表。

        Time Semantics:
            仅配置解析期校验，无等待或重试。
        """
        PlatformConfig.validate_state_dir(self.path)
        if self.uuid is not None and self.nfs_export is not None:
            raise ValueError("uuid 与 nfs_export 不能同时填写")
        if self.uuid is not None and str(UUID(self.uuid)) != self.uuid:
            raise ValueError("UUID 须为小写标准连字符形式")
        if self.nfs_export is not None and _NFS_EXPORT_PATTERN.fullmatch(self.nfs_export) is None:
            raise ValueError("NFS 来源须为服务器:绝对导出路径，不含空白或NUL，IPv6须用方括号")
        return self


class StorageConfig(BaseModel):
    """存储访问预算；Web 挂载查询不执行数据目录访问（L2、ADR 0006）。

    Attributes:
        access_timeout_s: 单根完整 worker 检查的秒数，有限实数，
            MIN_STORAGE_ACCESS_TIMEOUT_S 至 MAX_STORAGE_ACCESS_TIMEOUT_S，含端点，默认十秒；
            允许整数秒，拒绝 bool、字符串、NaN 和无穷值。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, hide_input_in_errors=True)
    access_timeout_s: float = Field(
        default=DEFAULT_STORAGE_ACCESS_TIMEOUT_S,
        ge=MIN_STORAGE_ACCESS_TIMEOUT_S,
        le=MAX_STORAGE_ACCESS_TIMEOUT_S,
        allow_inf_nan=False,
    )


class WebConfig(BaseModel):
    """不可变的 Web 监听配置，不探测端口占用、不解析 DNS。

    Attributes:
        host: 监听地址或主机名，无单位；1 至 253 字符，不含空白、斜杠、反斜杠或 NUL；
            默认 0.0.0.0。只做字符串校验，可绑定性由第 11 张启动入口检查。
        port: TCP 端口，无单位；严格整数 1 至 65535，拒绝 bool 和字符串；默认 8600（S3）。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, hide_input_in_errors=True)
    # 工单 03 明确要求默认监听全部接口，局域网部署边界由启动/认证工单负责。
    host: str = Field(
        default="0.0.0.0",  # noqa: S104  # 理由：工单 03 已批准的监听地址默认值。
        min_length=1,
        max_length=253,
        pattern=r"^[^\s/\\\x00]+$",
    )
    port: int = Field(default=8600, ge=1, le=65535)


class LogConfig(BaseModel):
    """不可变的运行日志配置，仅配置文件可改变，网页不可修改（C3）。

    Attributes:
        level: 日志阈值，无单位；DEBUG、INFO、WARNING、ERROR 之一，区分大小写；默认 INFO。
        retention_days: 归档保留期，单位为当地日历天；严格整数 1 至 3650，拒绝 bool；默认 30。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, hide_input_in_errors=True)
    level: LogLevel = "INFO"
    retention_days: int = Field(default=30, ge=1, le=MAX_RETENTION_DAYS)


class ErrorRetentionConfig(BaseModel):
    """报错表保留配置（工单 05），不与运行日志的当地日历天混用。

    Attributes:
        retention_days: 保留期，单位 UTC 的 24 小时；严格整数 1-MAX_RETENTION_DAYS（3650），
            不可空、拒绝 bool 和字符串，默认 30；用于 clear_expired_errors，不负责调度。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, hide_input_in_errors=True)
    retention_days: int = Field(default=30, ge=1, le=MAX_RETENTION_DAYS)


# 09：单类型至多 32 个执行线程，防止误配造成无限制线程/数据库争用。
MAX_JOB_CONCURRENCY = 32
# 09：配置列表至多 64 张卡，物理索引限定为 16 位非负整数；与硬件存在性检查分开。
MAX_CONFIGURED_GPUS = 64
MAX_GPU_INDEX = 65535
GpuIndex = Annotated[int, Field(strict=True, ge=0, le=MAX_GPU_INDEX)]
ConcurrencyLimit = Annotated[int, Field(strict=True, ge=1, le=MAX_JOB_CONCURRENCY)]


class JobsConfig(BaseModel):
    """作业资源配置；字段校验不访问登记表或 nvidia-smi。

    Attributes:
        gpus: 平台可用物理卡号，默认 (0, 1)，空表示不用 GPU；最多 MAX_CONFIGURED_GPUS，
            每项严格整数 0 至 MAX_GPU_INDEX，不接受重复、bool、字符串。
        aria2c_path: aria2c 可执行文件路径或名称，非空，默认 aria2c。
        concurrency: 按稳定类型键覆盖的并发上限，默认空字典，每值 1 至 MAX_JOB_CONCURRENCY；
            启动时 resolve_scheduling 再核对类型存在性并复制成不可变快照。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    aria2c_path: str = Field(default="aria2c", strict=True, min_length=1)
    gpus: tuple[GpuIndex, ...] = Field(default=(0, 1), max_length=MAX_CONFIGURED_GPUS)
    concurrency: dict[str, ConcurrencyLimit] = Field(default_factory=dict)

    @field_validator("gpus")
    @classmethod
    def _unique_gpus(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        """拒绝重复物理编号，保留配置输入顺序以供来源诊断；排序只在冻结配置时进行。"""
        if len(value) != len(set(value)):
            raise ValueError("GPU 编号不得重复")
        return value

    @field_validator("concurrency")
    @classmethod
    def _type_keys(cls, value: dict[str, int]) -> dict[str, int]:
        """只接受 [a-z][a-z0-9_]{0,63} 类型键，未知类型由入口带登记表检查。"""
        if any(re.fullmatch(JOB_TYPE_KEY_PATTERN, key) is None for key in value):
            raise ValueError("并发覆盖必须使用合法作业类型键")
        return value


def _default_tool_registry() -> Path:
    """沿用前端产物的源码部署布局定位登记包，不依赖启动时的工作目录。"""
    return deployment_layout(Path(__file__).parents[1] / "__init__.py").root / "tools"


class ToolsConfig(BaseModel):
    """工具登记位置（M4-01），只校验路径，不读取工具库。

    Attributes:
        library_root: 工具库绝对路径，默认导航层下的工具目录；不含 NUL 或 ..。
        lerobot_python: 可选 LeRobot 解释器绝对路径；None 表示未配置。
        registry_dir: 登记包绝对根目录，默认平台安装目录下 tools/；不含 NUL 或 ..。
        cache_root: 工具缓存绝对根目录，不含 NUL 或 ..；load_config 默认取 state_dir/tool-cache。
            独立无参构造时取当前用户默认状态目录下的 tool-cache，不创建目录。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    library_root: Path = DEFAULT_NAV_ROOT / "工具"
    registry_dir: Path = Field(default_factory=_default_tool_registry)
    lerobot_python: Path | None = None
    cache_root: Path = Field(
        default_factory=lambda: Path.home() / _DEFAULT_STATE_DIR_RELATIVE / "tool-cache"
    )

    @field_validator("lerobot_python")
    @classmethod
    def _lerobot_location(cls, value: Path | None) -> Path | None:
        """解释器来自部署配置，不接受相对路径，不在配置加载时执行。"""
        return None if value is None else PlatformConfig.validate_state_dir(value)

    @field_validator("library_root", "registry_dir", "cache_root")
    @classmethod
    def _absolute_location(cls, value: Path) -> Path:
        """复用配置路径契约；不解析工具库软链接或要求路径当前存在。"""
        return PlatformConfig.validate_state_dir(value)


class PlatformConfig(BaseModel):
    """不可变的最终生效配置；嵌套模型也不可变，未知字段全部拒绝。

    Attributes:
        state_dir: 平台状态目录，无单位；绝对 Path，不含 NUL 或 .. 分量；构造时必填。
            load_config 的缺省值是注入 home 下的 .local/share/rdp。
            文件中允许绝对路径或 ~/ 前缀（也允许单独 ~），后者用注入 home 展开；
            不接受相对路径、~其他用户或环境变量展开，不解析软链接、不要求已存在。
        jobs: JobsConfig，默认两张卡、没有并发覆盖；允许 gpus/concurrency/aria2c_path。
        tools: 工具库和登记包位置，默认 ToolsConfig()；旧配置省略此节时不访问工具库。
        nav_root: 导航层绝对 Path，默认 DEFAULT_NAV_ROOT；文件输入的 home 展开规则同 state_dir。
        storage_roots: 按配置顺序的不可变登记元组，默认空；名字唯一，路径不得相等或互相包含。
            路径只按分量做词法比较，不访问软链接；运维须登记真实挂载点路径。
        storage: 访问预算，默认 StorageConfig()，未知项拒绝。
        web: WebConfig，无单位；默认 WebConfig()，只允许 host/port。
        log: LogConfig，无单位；默认 LogConfig()，只允许 level/retention_days。
        errors: ErrorRetentionConfig，无单位、不可空；默认 ErrorRetentionConfig()，
            TOML [errors] 只允许 retention_days；工单 05 对 C1 的新增已知项。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, hide_input_in_errors=True)
    state_dir: Path
    web: WebConfig = Field(default_factory=WebConfig)
    log: LogConfig = Field(default_factory=LogConfig)
    errors: ErrorRetentionConfig = Field(default_factory=ErrorRetentionConfig)
    jobs: JobsConfig = Field(default_factory=JobsConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    nav_root: Path = DEFAULT_NAV_ROOT
    storage_roots: tuple[StorageRootConfig, ...] = ()
    storage: StorageConfig = Field(default_factory=StorageConfig)

    @field_validator("nav_root")
    @classmethod
    def validate_nav_root(cls, value: Path) -> Path:
        """校验已由显式 home 展开的导航层位置。

        Args:
            value: 绝对 Path，不含 NUL 或 ..；不要求存在。

        Returns:
            原路径，不解析软链接；与 state_dir 共用路径合法性规则。

        Raises:
            ValueError: 路径相对、含 NUL 或 ..；模型包装为 ValidationError。

        Side Effects:
            无；不会探测导航层。

        Time Semantics:
            启动配置快照校验，不监控目录变化。
        """
        return cls.validate_state_dir(value)

    @field_validator("storage_roots")
    @classmethod
    def validate_storage_roots(
        cls, value: tuple[StorageRootConfig, ...]
    ) -> tuple[StorageRootConfig, ...]:
        """拒绝无法唯一归属名字或路径的存储根集合。

        Args:
            value: 已完成单根校验的不可变元组，允许空；保持 TOML 登记顺序。

        Returns:
            原元组，名字唯一、路径按分量不相等且互不包含；同前缀兄弟目录合法。

        Raises:
            ValueError: 重复名字或路径相等/嵌套，每种独立错误可形成一个配置诊断；
                pydantic 包装后由 load_config 补来源和点分项名，不读取真实目录求值。

        Side Effects:
            无；不创建存储根、不解析软链接。

        Time Semantics:
            同步启动校验，无 I/O 等待。
        """
        if len({root.name for root in value}) != len(value):
            raise ValueError("存储根名字不得重复")
        for left, right in combinations(value, 2):
            if left.path.is_relative_to(right.path) or right.path.is_relative_to(left.path):
                raise ValueError("存储根路径不得相等或互相包含")
        return value

    @field_validator("state_dir")
    @classmethod
    def validate_state_dir(cls, value: Path) -> Path:
        """校验已经展开的状态目录，不访问文件系统。

        Args:
            value: 无单位的绝对 Path；不含 NUL 或 .. 分量。

        Returns:
            原 Path 值，不解析软链接、不创建目录。

        Raises:
            ValueError: value 是相对路径或含 NUL、..；经模型调用时由 pydantic
                包装为 ValidationError，load_config 再转换成带来源的 ValueError。

        Side Effects:
            无。

        Time Semantics:
            无时钟读取或等待。
        """
        if not value.is_absolute() or "\x00" in str(value) or ".." in value.parts:
            raise ValueError("状态目录须为不含 NUL 或 .. 的绝对路径")
        return value


@dataclass(frozen=True)
class LoadedConfig:
    """配置读取结果及启动日志所需的来源，不增加配置文件字段。

    Attributes:
        config: 最终生效的 PlatformConfig，无单位；必填，无默认值。
        source: 实际尝试读取的配置文件绝对 Path，无单位；必填，无默认值。
        used_defaults: 是否因为缺省路径不存在而全部使用默认配置；布尔值，必填，无默认值。
            空文件或只写部分配置时为 False，即使所有生效值恰好等于默认值。
    """

    config: PlatformConfig
    source: Path
    used_defaults: bool


def load_config(*, environ: Mapping[str, str], home: Path) -> LoadedConfig:
    """读取唯一配置文件并校验最终生效值，保留来源供启动边界报告。

    Args:
        environ: 环境变量快照，无单位；只读取 RDP_CONFIG，其他变量完全忽略（C2）。
            未设置或空字符串表示缺省路径；非空值须为绝对路径或 ~、~/ 前缀路径。
        home: 注入的用户目录，绝对 Path，不含 NUL 或 ..；不读取真实 home 或进程环境。

    Returns:
        LoadedConfig：RDP_CONFIG 有值时读指定文件；否则读 home/.config/rdp/config.toml。
        仅后者不存在时 used_defaults=True，所有项取默认值（C1）；
        文件存在时用 tomllib 读取 UTF-8 TOML，缺项补默认值，再由 pydantic 严格校验。
        state_dir 字符串先按上述规则展开成 Path；空表、空文件也合法。
        tools.cache_root 未指定时取最终 state_dir 下的 tool-cache，显式配置须为绝对路径。
        nav_root 同样由注入 home 展开；storage_roots 的 TOML 数组转不可变元组，
        每项 path 字符串转 Path 但不展开 ~；全部未知字段仍拒绝。
        不转换字符串端口、不把 bool 当整数、不忽略任意层级的未知项。

    Raises:
        ValueError: home、RDP_CONFIG 或 state_dir 的路径形式非法，TOML/UTF-8 损坏，
            或任一配置项类型、范围、未知项校验失败。配置错误逐项包含文件绝对路径、
            点分项名、实际值和期望；拒绝启动并提示修正配置。解析错误项名为 <document>，
            实际值只含行列或编码错误位置，不回显整份文档。非法 home 的来源为 <arguments>。
            捕获 pydantic.ValidationError，按 errors(include_input=False) 的 loc/type
            构建逐项中文消息，再 raise ValueError(...) from error；不直接 str(error)。
            只回显本票五个已知叶子字段的标量实际值；未知项或容器用 <已隐藏>，
            后续敏感字段不加入回显白名单，避免异常链显示密码（模型隐藏输入）。
            存储根重复名字、相等/嵌套路径、非绝对路径分别指出 storage_roots 的位置和原因；
            nav_root、storage.* 的错误同样使用来源、项名、实际值和期望，不回显整个登记表。
        FileNotFoundError: 非空 RDP_CONFIG 指定的文件不存在；含文件名，绝不回退默认值。
        OSError: 文件是目录、无读取权限或其他读取失败；保留原异常及路径，不吞掉。

    Side Effects:
        无（只读指定文件）；不建目录、不修改 environ、不读其他配置文件、不打日志。
        第 11 张入口先读配置、建目录、配置日志，再调用 log_config_source，
        由该函数在 used_defaults=True 时记录一次“使用默认配置”；失败仅由入口报告。

    Time Semantics:
        同步读取本地文件，无重试；结果是本次读取快照，不监控修改，变更须重启。
    """
    _validate_location(home, "<arguments>", "home")
    selected = environ.get("RDP_CONFIG", "")
    source = _expand_path(selected, home) if selected else home / _DEFAULT_CONFIG_FILE_RELATIVE
    _validate_location(source, str(source), "RDP_CONFIG" if selected else "config_file")
    try:
        with source.open("rb") as stream:
            data = tomllib.load(stream)
    except UnicodeDecodeError as error:
        raise ValueError(
            f"配置文件 {source}，项 <document>：实际 编码错误位置 {error.start}；期望合法 UTF-8 TOML；拒绝启动，请修正配置"
        ) from error
    except tomllib.TOMLDecodeError as error:
        # Python 3.12 的 TOMLDecodeError 没有 lineno/colno（3.14 才新增），只能提取文案后缀。
        # 只接受已知的位置格式；文案变化时标明位置未知，不能把整段未知文本当位置回显。
        location = _TOML_ERROR_POSITION.search(str(error))
        position = location.group(1) if location else "位置未知"
        raise ValueError(
            f"配置文件 {source}，项 <document>：实际 {position}；期望合法 UTF-8 TOML；拒绝启动，请修正配置"
        ) from error
    except FileNotFoundError:
        if selected:
            raise
        state_dir = home / _DEFAULT_STATE_DIR_RELATIVE
        return LoadedConfig(
            PlatformConfig(
                state_dir=state_dir, tools=ToolsConfig(cache_root=state_dir / "tool-cache")
            ),
            source,
            True,
        )
    original = dict(data)
    nav_value = data.get("nav_root")
    if isinstance(nav_value, str):
        data["nav_root"] = _expand_path(nav_value, home)
    state_value = data.get("state_dir", home / _DEFAULT_STATE_DIR_RELATIVE)
    data["state_dir"] = (
        _expand_path(state_value, home) if isinstance(state_value, str) else state_value
    )
    tools_value = data.setdefault("tools", {})
    if isinstance(tools_value, dict) and isinstance(data["state_dir"], Path):
        # 只有加载器知道本次注入 home 和最终 state_dir；不能沿用独立 ToolsConfig 的默认 home。
        tools_data = cast(dict[str, object], tools_value)
        data["tools"] = {"cache_root": data["state_dir"] / "tool-cache", **tools_data}
    if isinstance(data.get("storage_roots"), list):
        # TOML数组转不可变集合；只转换已知路径叶子，其他坏值交模型提供来源诊断。
        data["storage_roots"] = tuple(_root_path(item) for item in data["storage_roots"])

    try:
        config = PlatformConfig.model_validate(data)
    except ValidationError as error:
        raise ValueError(_validation_message(source, original, error)) from error
    return LoadedConfig(config, source, False)


# 只回显已批准且不含秘密的叶子字段；新增字段默认隐藏，不能靠黑名单猜密码名称。
_VISIBLE_FIELDS = frozenset(
    {"state_dir", "web.host", "web.port", "log.level", "log.retention_days"}
)


def _validation_message(source: Path, data: Mapping[str, object], error: ValidationError) -> str:
    """给 pydantic 的逐项错误补文件与安全实际值，不直接展示载荷。"""
    messages: list[str] = []
    for detail in error.errors(include_input=False):
        item = ".".join(str(part) for part in detail["loc"])
        actual: object = data
        for part in detail["loc"]:
            actual = (
                cast(Mapping[object, object], actual).get(part)
                if isinstance(actual, Mapping)
                else None
            )
        visible = (
            repr(actual)
            if item in _VISIBLE_FIELDS and isinstance(actual, (str, int, float, bool))
            else "<已隐藏>"
        )
        messages.append(
            f"配置文件 {source}，项 {item}：实际 {visible}；期望 {detail['msg']}（{detail['type']}）；拒绝启动，请修正配置"
        )
    return "\n".join(messages)


def _expand_path(value: str, home: Path) -> Path:
    """只展开显式注入的当前用户目录，不读取环境或解析软链接。"""
    if value == "~":
        return home
    if value.startswith("~/"):
        return home / value[2:]
    return Path(value)


def _validate_location(value: Path, source: str, item: str) -> None:
    """在文件 I/O 之前校验位置，并补齐配置来源和期望。"""
    try:
        PlatformConfig.validate_state_dir(value)
    except ValueError as error:
        raise ValueError(
            f"配置文件 {source}，项 {item}：实际 {str(value)!r}；期望不含 NUL 或 .. 的绝对路径；拒绝启动，请修正配置"
        ) from error


def _root_path(value: object) -> object:
    """只转换TOML根登记的已知路径字段，坏形状保留给模型提供诊断。"""
    if not isinstance(value, dict):
        return value
    entry = cast(dict[str, object], value)
    path = entry.get("path")
    return {**entry, "path": Path(path)} if isinstance(path, str) else entry
