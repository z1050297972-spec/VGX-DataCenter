// M1-04 可分享浏览状态；接口字段类型来自生成契约，布局 B/C 复用本模块。
import { UNLABELED_FILTER } from "./classificationLabels";
import type { DatasetQuery } from "../api/datasets";

export type DatasetSearch = Pick<
  DatasetQuery,
  | "q"
  | "data_origin"
  | "robot_model"
  | "storage_root"
  | "offset"
  | "fps"
  | "entry_path"
  | "scene"
  | "tasks"
  | "collection_status"
  | "collection_method"
  | "collection_purpose"
  | "collection_robot"
> & {
  /** URL 错误仅作页面提示，不传 API。 */ invalidDatasetSearch?: true;
  /** 顶栏一致性面板是否打开。 */ panel?: boolean;
  /** 管理员从外部页面深链进入时自动展开一键扫描存储根抽屉。 */ sync?: boolean;
  /** 当前详情入口，不用于筛选。 */ selected?: string;
  /** 仅决定树页签。 */ tree_view?: "task" | "format" | "scene";
};

// 按路由实例记住最近一次有效的数据集浏览参数，供新建/建链页“返回数据集”恢复上下文，不跨实例泄漏。
const rememberedSearches = new WeakMap<object, DatasetSearch>();

export function rememberDatasetSearch(router: object, search: DatasetSearch): void {
  if (!search.invalidDatasetSearch) rememberedSearches.set(router, search);
}

export function getRememberedDatasetSearch(router: object): DatasetSearch | undefined {
  return rememberedSearches.get(router);
}

/**
 * 从真实 Router 的 search 输入取得浏览条件。
 * @param input - Router 已解码的参数，不能假定值全是字符串。
 * @returns 类型化筛选；无效 FPS 或偏移返回 invalidDatasetSearch，不回显原始输入。
 * @throws 无。
 * @sideEffects 无。
 * @timeSemantics 同步纯转换，无时间参数。
 */
export function validateDatasetSearch(input: Record<string, unknown>): DatasetSearch {
  try {
    return {
      panel: input.panel === true ? true : undefined,
      sync:
        input.sync === true || input.sync === 1 || input.sync === "1" || input.sync === "true"
          ? true
          : undefined,
      selected: optionalText(input.selected),
      tree_view:
        input.tree_view === "scene" ? "scene" : input.tree_view === "task" ? "task" : "format",
      entry_path: optionalText(input.entry_path),
      q: optionalKeyword(input.q),
      fps: input.fps === "unknown" ? "unknown" : optionalInteger(input.fps),
      robot_model: optionalText(input.robot_model),
      storage_root: optionalText(input.storage_root),
      data_origin: optionalOrigin(input.data_origin),
      scene: optionalText(input.scene),
      collection_status: optionalCollectionStatus(input.collection_status),
      collection_method: optionalCollectionId(input.collection_method),
      collection_purpose: optionalCollectionId(input.collection_purpose),
      collection_robot: optionalCollectionId(input.collection_robot),
      tasks: optionalTasks(input.tasks),
      offset: optionalInteger(input.offset),
    };
  } catch {
    return { invalidDatasetSearch: true };
  }
}

// 关键词允许空串归一化为 undefined；Router 可能将纯数字关键词解成 number，还原为文本。
function optionalKeyword(value: unknown): string | undefined {
  if (value === undefined || value === null) return undefined;
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  if (typeof value !== "string") throw new Error("筛选参数不合法");
  const trimmed = value.trim();
  return trimmed ? trimmed : undefined;
}

// Router 的非字符串值不能被悄悄丢掉，否则坏筛选会显示全量数据。
function optionalText(value: unknown): string | undefined {
  if (value === undefined) return undefined;
  if (typeof value !== "string" || !value.trim()) throw new Error("筛选参数不合法");
  return value;
}

// FPS 和分页偏移均为非负整数；数值范围的最终判断仍由后端负责。
function optionalInteger(value: unknown): number | undefined {
  if (value === undefined) return undefined;
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0)
    throw new Error("筛选参数不合法");
  return value;
}

// 来源只接受已合并契约的六个稳定键；错误值不能默认为未知。
function optionalOrigin(value: unknown): DatasetQuery["data_origin"] {
  if (value === undefined) return undefined;
  if (
    value === "real" ||
    value === "umi" ||
    value === "ego" ||
    value === "simulation" ||
    value === "open_source" ||
    value === "unknown"
  )
    return value;
  throw new Error("筛选参数不合法");
}

// Router 把数组按 JSON 编解码；错误形状或“未标注+具体任务”不能默默丢掉筛选。
function optionalTasks(value: unknown): string[] | undefined {
  if (value === undefined) return undefined;
  if (!Array.isArray(value)) throw new Error("筛选参数不合法");
  const values: unknown[] = value;
  if (!values.every((item): item is string => typeof item === "string" && item.length > 0))
    throw new Error("筛选参数不合法");
  if (values.includes(UNLABELED_FILTER) && new Set(values).size > 1)
    throw new Error("筛选参数不合法");
  return [...new Set(values)];
}

// Router 会把未加引号的十进制编号解成 number，统一恢复为接口要求的文本。
function optionalCollectionId(value: unknown): string | undefined {
  if (typeof value === "number" && Number.isSafeInteger(value) && value > 0) return String(value);
  const text = optionalText(value);
  if (text !== undefined && text !== "unlabeled" && !/^[1-9]\d*$/.test(text))
    throw new Error("筛选参数不合法");
  return text;
}

// 状态是封闭枚举，非法 URL 与现有来源筛选一样在页面提示，不退回全量列表。
function optionalCollectionStatus(value: unknown): DatasetQuery["collection_status"] {
  if (
    value === undefined ||
    value === "planned" ||
    value === "collecting" ||
    value === "done" ||
    value === "unlabeled"
  )
    return value;
  throw new Error("筛选参数不合法");
}
