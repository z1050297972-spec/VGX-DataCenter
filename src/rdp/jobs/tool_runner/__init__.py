"""极简外部工具接入领域包（领域层，ADR 0012 / ADR 0013）。

负责动态只读扫描导航层 `工具/` 下的自描述 `rdp-tool.toml` 清单、参数校验与 argv 组装、
受控子进程执行与流式日志、以及退出码为 0 时的零内容校验同根入库与血缘记录。
严禁在本包内重写任何独立工具的清洗、裁剪、对齐或质检算法，严禁设硬编码指纹准入锁。
"""

from rdp.jobs.tool_runner.manifest import (
    DEFAULT_TOOL_TIMEOUT_S,
    DiscoveredTool,
    IngestMode,
    ResolvedToolMode,
    ToolCategory,
    ToolCommandSpec,
    ToolContext,
    ToolManifest,
    ToolModeSpec,
    ToolParamSpec,
    build_command_argv,
    discover_tools,
    find_tool,
    normalize_params,
    resolve_output_version,
    resolve_tool_mode,
    tools_library_root,
)
from rdp.jobs.tool_runner.parameters import (
    TOOL_CLEANUP_TYPE,
    TOOL_INGEST_TYPE,
    TOOL_PREFLIGHT_TYPE,
    TOOL_RUN_GPU_TYPE,
    TOOL_RUN_TYPE,
    ToolCleanupParameters,
    ToolIngestItem,
    ToolIngestParameters,
    ToolPreflightParameters,
    ToolRunParameters,
)
from rdp.jobs.tool_runner.state import (
    StagedItem,
    ToolRunState,
    ToolTrace,
    read_run_state,
    write_run_state,
)

__all__ = [
    "DEFAULT_TOOL_TIMEOUT_S",
    "TOOL_CLEANUP_TYPE",
    "TOOL_INGEST_TYPE",
    "TOOL_PREFLIGHT_TYPE",
    "TOOL_RUN_GPU_TYPE",
    "TOOL_RUN_TYPE",
    "DiscoveredTool",
    "IngestMode",
    "ResolvedToolMode",
    "StagedItem",
    "ToolCategory",
    "ToolCleanupParameters",
    "ToolCommandSpec",
    "ToolContext",
    "ToolIngestItem",
    "ToolIngestParameters",
    "ToolManifest",
    "ToolModeSpec",
    "ToolParamSpec",
    "ToolPreflightParameters",
    "ToolRunParameters",
    "ToolRunState",
    "ToolTrace",
    "build_command_argv",
    "discover_tools",
    "find_tool",
    "normalize_params",
    "read_run_state",
    "resolve_output_version",
    "resolve_tool_mode",
    "tools_library_root",
    "write_run_state",
]
