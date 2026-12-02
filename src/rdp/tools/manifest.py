"""工具清单模型（领域层，M4-01）；Pydantic 校验结构，pathlib 校验登记包边界。

仅校验登记包及配置文件存在性，不访问工具程序、存储根或执行命令。
命令占位符和命名规则是本平台登记契约，标准库没有对应业务模型。
"""

import tomllib
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)


def _relative_path(value: str) -> str:
    """拒绝绝对路径、父级分量和空路径；符号链接边界由登记读取时再核对。"""
    path = PurePosixPath(value)
    if not value or value == "." or path.is_absolute() or ".." in path.parts or "\x00" in value:
        raise ValueError("必须是不含 .. 或 NUL 的非空相对文件路径")
    return value


RelativePath = Annotated[str, AfterValidator(_relative_path)]


class _ManifestModel(BaseModel):
    """所有清单分节共用冻结和未知字段拒绝策略。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class ToolIdentity(_ManifestModel):
    """工具身份及说明；源码信息不参与可用性判断。

    Attributes:
        name: 输入2输出[-变体]，ASCII 小写字母和数字，与登记包目录名一致。
        version: 程序版本文本，非空。
        summary: 中文用途说明，非空。
        directory: 相对工具库根目录，不含 ..，解析后不得越出工具库。
        source_commit: 登记时的源码提交号，仅作说明；省略表示未知。
        source_note: 登记时源码状态说明；省略表示无补充。
    """

    name: str = Field(pattern=r"^[a-z0-9]+2[a-z0-9]+(-[a-z0-9]+)?$")
    version: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    directory: RelativePath
    source_commit: str | None = None
    source_note: str | None = None


class ToolProgram(_ManifestModel):
    """程序定位与登记时的指纹；平台不负责构建。

    Attributes:
        path: 相对工具目录的程序文件路径，不含 ..。
        size: 登记时程序大小，字节，严格正整数。
        sha256: 登记时程序 SHA-256，64 位小写十六进制。
        tree: 相对工具目录的源码目录；与 tree_sha256 同时给出或省略。
        tree_sha256: 源码目录 SHA-256，64 位小写十六进制；未登记时为 None。
    """

    path: RelativePath
    size: int = Field(gt=0, strict=True)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    tree: RelativePath | None = None
    tree_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _tree_pair(self) -> Self:
        """目录与期望指纹缺一就无法核对，不能把半份登记当成无源码工具。"""
        if (self.tree is None) != (self.tree_sha256 is None):
            raise ValueError("program.tree 与 tree_sha256 必须同时给出或省略")
        return self


class ToolIO(_ManifestModel):
    """输入输出格式声明，不读取数据或推断格式。

    Attributes:
        input_format: 输入格式名，非空。
        output_format: 输出格式名，非空。
        output_versions: 非空、无重复的输出版本元组，首项是默认值。
    """

    input_format: str = Field(min_length=1)
    output_format: str = Field(min_length=1)
    output_versions: tuple[str, ...] = Field(min_length=1)

    @field_validator("output_versions")
    @classmethod
    def _unique_versions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """保持默认版本顺序，同时拒绝重复版本。"""
        if len(set(value)) != len(value):
            raise ValueError("输出版本不得重复")
        return value


class ToolRuntime(_ManifestModel):
    """运行要求声明，本票不检测 GPU 或启动外部程序。

    Attributes:
        needs_gpu: 是否必须分配 GPU，布尔值。
        progress: 已知进度解析器名，支持 MCAP 终端、AgiBot/Pika 事件，或仅在工具库展示的 standalone-cli。
        external_programs: 工具运行时依赖的系统程序名，按清单顺序，可为空。
        space_ratio_percent: 产物空间估算默认百分比，严格整数 0 至 1000，默认 25。
    """

    needs_gpu: bool = Field(strict=True)
    progress: Literal[
        "mcap2lerobot-pty",
        "agibot2lerobot-events",
        "agibot2lerobot-g2-events",
        "pika2lerobot-events",
        "standalone-cli",
    ]
    external_programs: tuple[str, ...]
    space_ratio_percent: int = Field(default=25, strict=True, ge=0, le=1000)


class ToolCommands(_ManifestModel):
    """不经过 shell 的参数模板，不包含程序路径本身。

    Attributes:
        verify: 预检参数元组，须含 config 和 inputs 占位符。
        convert: 转换参数元组，config、output、format、inputs 各一次，exclude 至多一次，禁用 --force。
        preview: 可选预览模板，config、rules、result、inputs 各一次；Alpha 必须含 cache，G2 可省略。
    """

    verify: tuple[str, ...]
    convert: tuple[str, ...]
    preview: tuple[str, ...] | None = None

    @model_validator(mode="after")
    def _templates(self) -> Self:
        """限制危险参数与占位符写法，不允许通过模板强制覆盖产物。"""
        if any(arg == "--force" or arg.startswith("--force=") for arg in self.convert):
            raise ValueError("command.convert 不允许 --force")
        commands = (self.verify, self.convert)
        if self.preview is not None:
            commands = (*commands, self.preview)
        if sum(arg.count("{exclude}") for arg in self.convert) > 1:
            raise ValueError("{exclude} 至多出现一次")
        for command in commands:
            if sum(arg.count("{cache}") for arg in command) > 1:
                raise ValueError("{cache} 至多出现一次")
            if any("{inputs}" in arg and arg != "{inputs}" for arg in command):
                raise ValueError("{inputs} 必须单独作为一个参数")
        return self


class ToolManifest(_ManifestModel):
    """平台登记清单；上下文 package_dir 提供登记包身份及配置文件边界。

    Attributes:
        schema_version: 清单格式版本，固定为 1。
        tool: 工具身份及源码说明。
        program: 程序相对路径、字节数及完整 SHA-256。
        io: 输入输出格式和有序输出版本。
        models: robot_model 字符串到登记包内配置相对路径的映射。
        cleaning: 有清洗规则的型号到包内规则相对路径的映射，默认空。
        runtime: GPU、进度解析器与外部程序要求。
        command: 预检与转换命令模板。
    """

    schema_version: Literal[1]
    tool: ToolIdentity
    program: ToolProgram
    io: ToolIO
    models: dict[str, RelativePath]
    cleaning: dict[str, RelativePath] = Field(default_factory=dict)
    runtime: ToolRuntime
    command: ToolCommands

    @property
    def preview_models(self) -> tuple[str, ...]:
        """返回实际可提交预览的型号，保持清单顺序。

        Args:
            无。

        Returns:
            Pika 使用已登记的生效 YAML 型号；其他工具使用有清洗规则的型号。

        Raises:
            无。

        Side Effects:
            无。

        Time Semantics:
            同步读取当前清单，不访问磁盘。
        """
        return tuple(self.models if self.io.input_format == "pika_native" else self.cleaning)

    @model_validator(mode="after")
    def _preview_contract(self) -> Self:
        """按工具运行模式核对命令占位符契约；standalone-cli 仅在工具库展示说明与命令。"""
        if self.runtime.progress == "standalone-cli":
            self._standalone_cli_contract()
            return self
        self._managed_command_contract()
        if (
            self.tool.name == "pika2lerobot"
            or self.io.input_format == "pika_native"
            or self.runtime.progress == "pika2lerobot-events"
        ):
            self._pika_contract()
            return self
        if not self.command.verify:
            raise ValueError("command.verify 必须含 config、inputs")
        if self.command.preview is not None:
            self._preview_template_contract(self.command.preview)
        return self

    def _standalone_cli_contract(self) -> None:
        """独立 CLI 工具仅在工具库展示说明与推荐命令，不挂接旧版平台清洗或预览流程。"""
        if not self.command.convert:
            raise ValueError("standalone-cli 的 command.convert 不能为空")
        if self.cleaning or self.command.preview is not None:
            raise ValueError("standalone-cli 不支持登记平台清洗规则或 preview 命令")

    def _managed_command_contract(self) -> None:
        """托管转换工具要求 convert/verify 模板具备标准占位符。"""
        required_convert = ("{config}", "{output}", "{format}", "{inputs}")
        if any(
            sum(arg.count(key) for arg in self.command.convert) != 1 for key in required_convert
        ):
            raise ValueError("command.convert 必须含 config、output、format、inputs 各一次")
        if self.command.verify and any(
            not any(key in arg for arg in self.command.verify) for key in ("{config}", "{inputs}")
        ):
            raise ValueError("command.verify 必须含 config、inputs")

    def _preview_template_contract(self, preview: tuple[str, ...]) -> None:
        """校验由工具执行的预览命令模板占位符。"""
        required = ("{config}", "{rules}", "{result}", "{inputs}")
        if any(sum(arg.count(key) for arg in preview) != 1 for key in required):
            raise ValueError("command.preview 必须含 config、rules、result、inputs 各一次")
        if self.runtime.progress == "agibot2lerobot-g2-events":
            if self.io.input_format != "archives":
                raise ValueError("G2 预览只支持 archives")
        elif sum(arg.count("{cache}") for arg in preview) != 1:
            raise ValueError("Alpha command.preview 必须含 cache 一次")

    def _pika_contract(self) -> None:
        """锁定托管 ABI，仍由清单指定参数顺序；既不允许旧入口，也不允许覆盖。"""
        if (
            self.tool.name != "pika2lerobot"
            or self.io.input_format != "pika_native"
            or self.io.output_format != "lerobot"
            or self.io.output_versions != ("v3.0",)
            or self.runtime.needs_gpu
            or self.runtime.progress != "pika2lerobot-events"
            or self.program.tree_sha256 is None
            or self.command.verify
            or self.cleaning
            or not self.models
            or self.command.preview is None
        ):
            raise ValueError("Pika 清单必须登记 CPU 托管预检及 LeRobot v3.0 转换")
        common = {"--config": "{config}", "--episodes": "{episodes}"}
        for name, command, options in (
            ("preview", self.command.preview, common | {"--result": "{result}"}),
            (
                "convert",
                self.command.convert,
                common | {"--output": "{output}", "--format": "{format}"},
            ),
        ):
            expected = {name, "{inputs}", *options, *options.values()}
            if (
                not command
                or command[0] != name
                or set(command) != expected
                or len(command) != len(expected)
                or any(
                    command[command.index(flag) + 1 : command.index(flag) + 2] != (value,)
                    for flag, value in options.items()
                )
            ):
                raise ValueError(f"Pika command.{name} 必须使用受管参数和独立占位符")

    @model_validator(mode="after")
    def _package(self, info: ValidationInfo) -> Self:
        """提供登记包上下文时核对目录名和每个配置的真实位置。"""
        if not self.cleaning.keys() <= self.models.keys():
            raise ValueError("cleaning 的型号必须全部在 models 中")
        if self.command.preview is not None and not self.preview_models:
            raise ValueError("command.preview 必须登记 cleaning 规则")
        if info.context is None:
            return self
        package = Path(info.context["package_dir"])
        if self.tool.name != package.name:
            raise ValueError("tool.name 必须等于登记包目录名")
        for relative in (*self.models.values(), *self.cleaning.values()):
            config = (package / relative).resolve()
            if not config.is_relative_to(package.resolve()) or not config.is_file():
                raise ValueError(f"型号配置必须存在于登记包内：{relative}")
        return self


def read_package_manifest(package: Path, root: Path) -> ToolManifest | None:
    """读取受登记根约束的工具清单，坏清单不生成可提交类型。

    Args:
        package: 登记包目录路径，名称必须等于 tool.name。
        root: 配置的登记根目录，解析后的包不得越界。

    Returns:
        通过校验的清单；字段、包边界或配置路径无效时返回 None。

    Raises:
        OSError: 登记清单不能读取，由入口决定如何展示或终止启动。

    Side Effects:
        无（只读登记包和配置存在性，不打开工具程序或数据盘）。

    Time Semantics:
        同步读取当前文件；不缓存，不自动重试。
    """
    try:
        if not package.resolve().is_relative_to(root.resolve()) or not (
            package / "tool.toml"
        ).resolve().is_relative_to(package.resolve()):
            return None
        return ToolManifest.model_validate(
            tomllib.loads((package / "tool.toml").read_text(encoding="utf-8")),
            context={"package_dir": package},
        )
    except ValueError:
        return None
