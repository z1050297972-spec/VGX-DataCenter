// /tools 路由独立搜索参数解析模块：与 ToolsPage 重组件解耦，确保路由懒加载按需分包。

/** /tools 页面允许的 URL 搜索参数，支持从数据集详情页与模型准入页预选工具、模式与表单参数。 */
export interface ToolsSearch {
  /** 预选的输入数据集永久编号。 */
  datasetId?: string;
  /** 预选的输入数据集导航链接名（须与 datasetId 配套使用，避免多链接数据集误选默认首链）。 */
  linkName?: string;
  /** 预选的工具标识。 */
  toolId?: string;
  /** 预选的工具运行模式标识。 */
  mode?: string;
  /** 预选的输入存储根绝对路径（当目标模式需要输入时自动切至路径模式）。 */
  inputPath?: string;
  /** 预填的通过子集清单绝对路径（映射到参数 manifest）。 */
  manifest?: string;
  /** 预填的机器人型号名（映射到参数 robot_name）。 */
  robotName?: string;
  /** 预填的仅严格通过开关（映射到参数 pass_only）。 */
  passOnly?: boolean;
  /** 预填的仅已审核可进管线开关（映射到参数 only_ready）。 */
  onlyReady?: boolean;
  /** 预填的排除过期数据/规则开关（映射到参数 exclude_stale）。 */
  excludeStale?: boolean;
}

function parseOptionalString(raw: unknown): string | undefined {
  return typeof raw === "string" && raw.trim() ? raw.trim() : undefined;
}

// URL query 经 TanStack Router 解析后可能为 boolean、数字 1/0 或字符串 "true"/"1"/"false"/"0"，统一归一化。
function parseOptionalBoolean(raw: unknown): boolean | undefined {
  if (typeof raw === "boolean") return raw;
  if (typeof raw === "number") {
    if (raw === 1) return true;
    if (raw === 0) return false;
    return undefined;
  }
  if (typeof raw === "string") {
    const normalized = raw.trim().toLowerCase();
    if (normalized === "true" || normalized === "1") return true;
    if (normalized === "false" || normalized === "0") return false;
  }
  return undefined;
}

/**
 * 校验 /tools 路由的 URL 搜索参数。
 * @param raw - 路由解析得到的原始查询对象。
 * @returns 安全的 ToolsSearch 对象，忽略非法或空值项。
 */
export function validateToolsSearch(raw: Record<string, unknown>): ToolsSearch {
  return {
    datasetId: parseOptionalString(raw.datasetId),
    linkName: parseOptionalString(raw.linkName),
    toolId: parseOptionalString(raw.toolId),
    mode: parseOptionalString(raw.mode),
    inputPath: parseOptionalString(raw.inputPath),
    manifest: parseOptionalString(raw.manifest),
    robotName: parseOptionalString(raw.robotName),
    passOnly: parseOptionalBoolean(raw.passOnly),
    onlyReady: parseOptionalBoolean(raw.onlyReady),
    excludeStale: parseOptionalBoolean(raw.excludeStale),
  };
}
