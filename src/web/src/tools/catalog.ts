// 工具库 3×3 卡片目录的动态单分类解析、分组排序、本地搜索与徽标提取纯函数（ADR 0013）。
import type { ToolSummary } from "../api/tools";

/** 工具单分类字符串类型；未声明或空白的清单在界面归入「未分类」。 */
export type ToolCategory = string;

/** 顶部分类胶囊筛选键（"all" 表示全部，其余为具体分类名）。 */
export type ToolCategoryFilter = string;

/** 清单未填或为空时的兜底展示分类名。 */
export const UNCATEGORIZED_TOOL_CATEGORY = "未分类";

/** 每页固定展示最多 3×3 = 9 张工具信息卡片。 */
export const TOOLS_PAGE_SIZE = 9;

/** 顶部分类胶囊条目。 */
export interface ToolCategoryPill {
  /** 筛选键值（"all" 或具体分类名）。 */
  readonly key: ToolCategoryFilter;
  /** 胶囊展示中文文本。 */
  readonly label: string;
}

/** 分组渲染时的单个分类段落。 */
export interface ToolCategoryGroup {
  /** 分类标题。 */
  readonly category: string;
  /** 属于该分类的当前页工具卡片列表。 */
  readonly items: readonly ToolSummary[];
}

const STANDARD_CATEGORY_ORDER: Readonly<Record<string, number>> = {
  数据集处理: 0,
  检验工具: 1,
  预训练与发布: 2,
  下载工具: 3,
};

/**
 * 比较两个工具分类的固定展示顺序：内置四类优先、自定义分类按本地语言序、未分类固定置于最后。
 */
export function compareToolCategories(left: string, right: string): number {
  if (left === right) return 0;
  if (left === UNCATEGORIZED_TOOL_CATEGORY) return 1;
  if (right === UNCATEGORIZED_TOOL_CATEGORY) return -1;
  const leftRank = STANDARD_CATEGORY_ORDER[left];
  const rightRank = STANDARD_CATEGORY_ORDER[right];
  if (leftRank !== undefined && rightRank !== undefined) return leftRank - rightRank;
  if (leftRank !== undefined) return -1;
  if (rightRank !== undefined) return 1;
  return left.localeCompare(right, "zh-Hans-CN");
}

/**
 * 解析工具所属单分类：严格以清单 `category` 字段为准，缺失或空白归入「未分类」（不使用父目录兜底）。
 */
export function resolveToolCategory(tool: ToolSummary): string {
  const trimmed = tool.category?.trim();
  return trimmed ? trimmed : UNCATEGORIZED_TOOL_CATEGORY;
}

/**
 * 按已发现工具实际在用的分类动态生成顶部分类胶囊（不显示空分类）。
 */
export function buildToolCategoryPills(items: readonly ToolSummary[]): readonly ToolCategoryPill[] {
  const used = new Set<string>();
  for (const item of items) {
    used.add(resolveToolCategory(item));
  }
  const sortedCategories = [...used].sort(compareToolCategories);
  return [
    { key: "all", label: "全部" },
    ...sortedCategories.map((category) => ({ key: category, label: category })),
  ];
}

/**
 * 提取管理员详情页可选的现有有效分类列表（不含「未分类」占位名）。
 */
export function listEditableToolCategories(items: readonly ToolSummary[]): string[] {
  const used = new Set<string>();
  for (const item of items) {
    const trimmed = item.category?.trim();
    if (trimmed && trimmed !== UNCATEGORIZED_TOOL_CATEGORY) {
      used.add(trimmed);
    }
  }
  return [...used].sort(compareToolCategories);
}

/**
 * 目录全局排序：先按分类顺序聚合，再按就绪状态、通用优先及 tool_id 升序保持稳定分页。
 */
export function sortToolsForCatalog(items: readonly ToolSummary[]): ToolSummary[] {
  return [...items].sort((left, right) => {
    const leftCat = resolveToolCategory(left);
    const rightCat = resolveToolCategory(right);
    const catDiff = compareToolCategories(leftCat, rightCat);
    if (catDiff !== 0) return catDiff;

    const leftReady = left.status === "ready" ? 0 : 1;
    const rightReady = right.status === "ready" ? 0 : 1;
    if (leftReady !== rightReady) return leftReady - rightReady;

    const leftSpecific = left.target_datasets.length > 0 ? 1 : 0;
    const rightSpecific = right.target_datasets.length > 0 ? 1 : 0;
    if (leftSpecific !== rightSpecific) return leftSpecific - rightSpecific;

    return left.tool_id.localeCompare(right.tool_id);
  });
}

/**
 * 将当前页（<= 9 张）已排序的工具按所属分类分组渲染。
 */
export function groupPageToolsByCategory(
  pageItems: readonly ToolSummary[],
): readonly ToolCategoryGroup[] {
  const groups: { category: string; items: ToolSummary[] }[] = [];
  for (const tool of pageItems) {
    const category = resolveToolCategory(tool);
    const lastGroup = groups[groups.length - 1];
    if (lastGroup?.category === category) {
      lastGroup.items.push(tool);
    } else {
      groups.push({ category, items: [tool] });
    }
  }
  return groups;
}

/**
 * 前端本地实时关键词匹配：覆盖 name、tool_id、category、target_datasets、robot_models 与 formats。
 */
export function matchesToolSearch(tool: ToolSummary, rawKeyword: string): boolean {
  const keyword = rawKeyword.trim().toLowerCase();
  if (!keyword) return true;
  const fields: readonly string[] = [
    tool.name,
    tool.tool_id,
    resolveToolCategory(tool),
    ...tool.target_datasets,
    ...tool.robot_models,
    ...tool.formats,
  ];
  return fields.some((field) => field.toLowerCase().includes(keyword));
}

/**
 * 判断工具是否包含原位修改输入模式（严格以清单布尔值 modifies_input 为准，不做文案猜测）。
 */
export function isToolInPlace(tool: ToolSummary): boolean {
  return tool.modifies_input || tool.modes.some((mode) => mode.modifies_input);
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
