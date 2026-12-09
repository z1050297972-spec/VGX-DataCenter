// 工具库 3×3 卡片目录的分类推导、默认排序、本地搜索与徽标提取纯函数（ADR 0013 / Contract C1）。
import type { ToolSummary } from "../api/tools";

/** Contract C1 定义的 5 个工具分类键。 */
export type ToolCategory =
  "native_ingest" | "format_convert" | "cleaning_adapt" | "l4_download" | "archive";

/** 顶部分类胶囊筛选键（含「全部」）。 */
export type ToolCategoryFilter = "all" | ToolCategory;

/** 每页固定展示 3×3 = 9 张工具信息卡片。 */
export const TOOLS_PAGE_SIZE = 9;

/** 顶部极简分类胶囊配置，顺序与平台工作流一致。 */
export const TOOL_CATEGORY_PILLS: readonly {
  readonly key: ToolCategoryFilter;
  readonly label: string;
}[] = [
  { key: "all", label: "全部" },
  { key: "native_ingest", label: "原生入库" },
  { key: "format_convert", label: "格式转换" },
  { key: "cleaning_adapt", label: "清洗与适配" },
  { key: "l4_download", label: "L4 与下载" },
  { key: "archive", label: "专项归档" },
];

const CATEGORY_ORDER: Readonly<Record<ToolCategory, number>> = {
  l4_download: 0,
  cleaning_adapt: 1,
  native_ingest: 2,
  format_convert: 3,
  archive: 4,
};

const VALID_CATEGORIES = new Set<string>([
  "native_ingest",
  "format_convert",
  "cleaning_adapt",
  "l4_download",
  "archive",
]);

function isArchiveTool(name: string, idLower: string): boolean {
  return (
    name.startsWith("[专项归档]") ||
    name.startsWith("[归档]") ||
    idLower.includes("archive") ||
    idLower.includes("legacy")
  );
}

function isL4OrDownloadTool(tool: ToolSummary, name: string, idLower: string): boolean {
  return (
    idLower === "rdp-dl" ||
    tool.allow_network ||
    tool.default_target_dir.trim() === "开源下载" ||
    name.startsWith("[L4") ||
    name.includes("预训练") ||
    name.includes("下载")
  );
}

function isCleaningOrAdaptTool(tool: ToolSummary, name: string, idLower: string): boolean {
  return (
    name.startsWith("[原位清洗]") ||
    name.startsWith("[清洗") ||
    name.startsWith("[适配") ||
    name.startsWith("[重打包]") ||
    isToolInPlace(tool) ||
    /(cleaner|adapter|adapt|repack|repair|fix)/u.test(idLower)
  );
}

function isNativeIngestTool(formats: ReadonlySet<string>, name: string, idLower: string): boolean {
  return (
    name.startsWith("[原生入库]") ||
    name.startsWith("[入库]") ||
    formats.has("mcap") ||
    formats.has("archives") ||
    formats.has("hdf5") ||
    formats.has("rosbag") ||
    /(mcap|egopro|agibot)/u.test(idLower)
  );
}

function isFormatConvertTool(formats: ReadonlySet<string>, name: string, idLower: string): boolean {
  return (
    name.startsWith("[格式转换]") ||
    name.startsWith("[转换]") ||
    formats.has("lerobot") ||
    /(v21_to_v30|2lerobot|to_lingbot|to_25hz|convert)/u.test(idLower)
  );
}

/**
 * 解析工具所属分类：优先使用清单显式声明的 category，未填时按名称前缀、目标目录、格式与标识推导默认值。
 */
export function resolveToolCategory(tool: ToolSummary): ToolCategory {
  if (tool.category && VALID_CATEGORIES.has(tool.category)) {
    return tool.category;
  }
  const name = tool.name.trim();
  const idLower = tool.tool_id.toLowerCase();
  const formats = new Set(tool.formats.map((item) => item.toLowerCase()));

  if (isArchiveTool(name, idLower)) return "archive";
  if (isL4OrDownloadTool(tool, name, idLower)) return "l4_download";
  if (isCleaningOrAdaptTool(tool, name, idLower)) return "cleaning_adapt";
  if (isNativeIngestTool(formats, name, idLower)) return "native_ingest";
  if (isFormatConvertTool(formats, name, idLower)) return "format_convert";
  return tool.target_datasets.length > 0 ? "archive" : "format_convert";
}

/**
 * 默认目录排序：高频通用工具排在前、专项归档（archive）排在后，同优先级按 tool_id 升序保持稳定。
 */
export function sortToolsForCatalog(items: readonly ToolSummary[]): ToolSummary[] {
  return [...items].sort((left, right) => {
    const leftCat = resolveToolCategory(left);
    const rightCat = resolveToolCategory(right);
    const leftArchive = leftCat === "archive" ? 1 : 0;
    const rightArchive = rightCat === "archive" ? 1 : 0;
    if (leftArchive !== rightArchive) return leftArchive - rightArchive;

    const leftReady = left.status === "ready" ? 0 : 1;
    const rightReady = right.status === "ready" ? 0 : 1;
    if (leftReady !== rightReady) return leftReady - rightReady;

    const leftSpecific = left.target_datasets.length > 0 ? 1 : 0;
    const rightSpecific = right.target_datasets.length > 0 ? 1 : 0;
    if (leftSpecific !== rightSpecific) return leftSpecific - rightSpecific;

    const catDiff = CATEGORY_ORDER[leftCat] - CATEGORY_ORDER[rightCat];
    if (catDiff !== 0) return catDiff;

    return left.tool_id.localeCompare(right.tool_id);
  });
}

/**
 * 前端本地实时关键词匹配：覆盖 name、tool_id、target_datasets、robot_models 与 formats。
 */
export function matchesToolSearch(tool: ToolSummary, rawKeyword: string): boolean {
  const keyword = rawKeyword.trim().toLowerCase();
  if (!keyword) return true;
  const fields: readonly string[] = [
    tool.name,
    tool.tool_id,
    ...tool.target_datasets,
    ...tool.robot_models,
    ...tool.formats,
  ];
  return fields.some((field) => field.toLowerCase().includes(keyword));
}

/**
 * 判断工具是否包含原位修改输入模式（用于卡片轻量「原位」徽标展示）。
 */
export function isToolInPlace(tool: ToolSummary): boolean {
  if (tool.modifies_input) return true;
  if (tool.modes.some((mode) => mode.modifies_input)) return true;
  const text = `${tool.name} ${tool.description}`.toLowerCase();
  return (
    !tool.uses_output_dir &&
    tool.requires_input &&
    (text.includes("原位") || text.includes("in-place"))
  );
}

/**
 * 计算工具卡片顶行轻量 GPU 徽标文本：多卡时展示「N×GPU」，单卡展示「GPU」，不需 GPU 返回 null。
 */
export function getToolGpuBadge(tool: ToolSummary): string | null {
  const modeCounts = tool.modes.map((mode) => (mode.requires_gpu ? (mode.gpu_count ?? 1) : 0));
  const baseCount = tool.requires_gpu ? (tool.gpu_count ?? 1) : 0;
  const maxGpu = Math.max(baseCount, ...modeCounts);
  if (maxGpu <= 0) return null;
  return maxGpu > 1 ? `${String(maxGpu)}×GPU` : "GPU";
}

/**
 * 提取工具卡片第 3 层的适用范围标签（最多展示 maxVisible 个，超出计入 overflow 显示 +N）。
 */
export function extractToolScopeTags(
  tool: ToolSummary,
  maxVisible = 3,
): { readonly visible: readonly string[]; readonly overflow: number } {
  const tags: string[] = [];
  const seen = new Set<string>();
  const pushUnique = (raw: string): void => {
    const trimmed = raw.trim();
    if (!trimmed || seen.has(trimmed)) return;
    seen.add(trimmed);
    tags.push(trimmed);
  };
  for (const item of tool.target_datasets) pushUnique(item);
  for (const item of tool.robot_models) pushUnique(item);
  for (const item of tool.formats) pushUnique(item);
  if (tags.length === 0) {
    return { visible: ["通用"], overflow: 0 };
  }
  if (tags.length <= maxVisible) {
    return { visible: tags, overflow: 0 };
  }
  return { visible: tags.slice(0, maxVisible), overflow: tags.length - maxVisible };
}
