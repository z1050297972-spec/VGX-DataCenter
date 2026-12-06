// 数据集查询状态（M1-04）；使用现有 Query 的取消与账号生命周期，布局偏好收敛为纯本地存储。
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import {
  DATASET_STALE_TIME_MS,
  DATASET_GC_TIME_MS,
  getDatasetPanel,
  type DatasetLayout,
  getDatasetDetail,
  getDatasetFilters,
  getDatasetTrees,
  listDatasets,
  type DatasetQuery,
} from "../api/datasets";

/** 数据集浏览页支持的本地双布局：A 分栏树表、B 目录大表。 */
export type ActiveDatasetLayout = "A" | "B";

/**
 * 订阅同一筛选下的列表及三棵浏览树。
 * @param filters - 生成接口类型约束的筛选及分页。
 * @param layout - 当前激活布局，默认 "A"；在布局 B（树形目录大表）下跳过仅布局 A 使用的分页列表请求。
 * @returns 列表、树、候选和面板四个独立查询，任一失败仍可展示其他项。
 */
export function useDatasetBrowser(
  filters: DatasetQuery,
  layout: DatasetLayout = DEFAULT_DATASET_LAYOUT,
) {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const options = {
    retry: false,
    staleTime: DATASET_STALE_TIME_MS,
    gcTime: DATASET_GC_TIME_MS,
    refetchOnWindowFocus: false,
  } as const;
  const treeFilters = {
    q: filters.q,
    robot_model: filters.robot_model,
    storage_root: filters.storage_root,
    data_origin: filters.data_origin,
    scene: filters.scene,
    collection_status: filters.collection_status,
    collection_method: filters.collection_method,
    collection_purpose: filters.collection_purpose,
    collection_robot: filters.collection_robot,
    tasks: filters.tasks,
    fps: filters.fps,
    // 不传 entry_path：目录选择只筛列表。树若按目录收窄，另一个视图和上级目录的数量会变成 0，无法再走回去。
  };
  return {
    panel: useQuery({
      ...options,
      queryKey: ["datasets", identity.data?.account_id, "panel"],
      queryFn: ({ signal }) => getDatasetPanel({ client, payload: undefined, signal }),
    }),
    filters: useDatasetFilterOptions(),
    // 布局 B（目录大表）直接消费 trees 还原树形表格，不消费分页 list；仅在布局 A 启用 list，避免在布局 B 白白拉取列表。
    list: useQuery({
      ...options,
      queryKey: ["datasets", identity.data?.account_id, "list", filters],
      queryFn: ({ signal }) => listDatasets({ client, payload: filters, signal }),
      enabled: layout === "A",
    }),
    trees: useQuery({
      ...options,
      queryKey: ["datasets", identity.data?.account_id, "trees", treeFilters],
      queryFn: ({ signal }) => getDatasetTrees({ client, payload: treeFilters, signal }),
    }),
  };
}

/**
 * 订阅当前入口详情，取消前一个入口的请求。
 */
export function useDatasetDetail(entryPath: string, enabled = true) {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["datasets", identity.data?.account_id, "detail", entryPath],
    queryFn: ({ signal }) => getDatasetDetail({ client, payload: entryPath, signal }),
    enabled,
    retry: false,
    staleTime: DATASET_STALE_TIME_MS,
    gcTime: DATASET_GC_TIME_MS,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

/** 默认数据集浏览布局（分栏树表）。 */
export const DEFAULT_DATASET_LAYOUT: ActiveDatasetLayout = "A";

/** 按账号隔离的本地布局偏好键名前缀；账号尚未就绪时退回通用键。 */
export const DATASET_LAYOUT_STORAGE_PREFIX = "rdp.datasetLayout.";
export const DATASET_LAYOUT_STORAGE_FALLBACK_KEY = "rdp.datasetLayout";

/** 计算指定账号的本地布局存储键。 */
export function datasetLayoutStorageKey(accountId: string | undefined): string {
  return accountId
    ? `${DATASET_LAYOUT_STORAGE_PREFIX}${accountId}`
    : DATASET_LAYOUT_STORAGE_FALLBACK_KEY;
}

function normalizeDatasetLayout(raw: string | null): ActiveDatasetLayout {
  // 历史已移除的 "C" 或任何非法值统一回退为默认布局 "A"。
  return raw === "B" ? "B" : DEFAULT_DATASET_LAYOUT;
}

function readStoredLayout(accountId: string | undefined): ActiveDatasetLayout {
  try {
    if (accountId) {
      const scoped = window.localStorage.getItem(`${DATASET_LAYOUT_STORAGE_PREFIX}${accountId}`);
      if (scoped !== null) return normalizeDatasetLayout(scoped);
    }
    return normalizeDatasetLayout(window.localStorage.getItem(DATASET_LAYOUT_STORAGE_FALLBACK_KEY));
  } catch {
    return DEFAULT_DATASET_LAYOUT;
  }
}

function writeStoredLayout(accountId: string | undefined, layout: ActiveDatasetLayout): void {
  try {
    window.localStorage.setItem(datasetLayoutStorageKey(accountId), layout);
  } catch {
    // 浏览器隐私模式或存储受限时忽略持久化异常，当前内存会话仍生效。
  }
}

/**
 * 纯本地读写数据集浏览页 A/B 布局偏好，不向服务端发请求。
 */
export function useDatasetLayout() {
  const identity = useCurrentAccount();
  const accountId = identity.data?.account_id;
  const scopeKey = datasetLayoutStorageKey(accountId);
  const [chosenByScope, setChosenByScope] = useState<Partial<Record<string, ActiveDatasetLayout>>>(
    {},
  );
  const layout: ActiveDatasetLayout = chosenByScope[scopeKey] ?? readStoredLayout(accountId);
  return {
    layout,
    choose: (next: DatasetLayout) => {
      const normalized = normalizeDatasetLayout(next);
      setChosenByScope((current) => ({ ...current, [scopeKey]: normalized }));
      writeStoredLayout(accountId, normalized);
    },
  };
}

/**
 * 共用服务端词表与筛选候选，编辑器和显示名称使用同一查询缓存。
 */
export function useDatasetFilterOptions() {
  const client = useAccountClient();
  const account = useCurrentAccount();
  return useQuery({
    queryKey: ["datasets", account.data?.account_id, "filters"],
    queryFn: ({ signal }) => getDatasetFilters({ client, payload: undefined, signal }),
    retry: false,
    staleTime: DATASET_STALE_TIME_MS,
    gcTime: DATASET_GC_TIME_MS,
    refetchOnWindowFocus: false,
  });
}
