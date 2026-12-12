// 数据集查询状态（M1-04）；使用现有 Query 的取消与账号生命周期，切换视角不重新读取统计数据。
import { useQuery } from "@tanstack/react-query";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import {
  DATASET_STALE_TIME_MS,
  DATASET_GC_TIME_MS,
  getDatasetPanel,
  getDatasetDetail,
  getDatasetFilters,
  listDatasets,
  type DatasetQuery,
} from "../api/datasets";

/** 列表分页，筛选摘要和体检结果各自读取完整可见范围。 */
export function useDatasetBrowser(filters: DatasetQuery) {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const options = {
    retry: false,
    staleTime: DATASET_STALE_TIME_MS,
    gcTime: DATASET_GC_TIME_MS,
    refetchOnWindowFocus: false,
  } as const;
  return {
    panel: useQuery({
      ...options,
      queryKey: ["datasets", identity.data?.account_id, "panel"],
      queryFn: ({ signal }) => getDatasetPanel({ client, payload: undefined, signal }),
    }),
    filters: useDatasetFilterOptions(),
    list: useQuery({
      ...options,
      queryKey: ["datasets", identity.data?.account_id, "list", filters],
      queryFn: ({ signal }) => listDatasets({ client, payload: filters, signal }),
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
