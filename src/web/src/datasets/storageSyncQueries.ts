// 存储根一键扫描与同步的 React Query 封装（Platform v2 F1）：管理轮询、终态停止与成功后数据集/一致性缓存刷新。
import { useEffect, useRef, useSyncExternalStore } from "react";
import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { getJob, type Job } from "../api/jobs";
import { listStorageScanIgnores, removeStorageScanIgnore } from "../api/storage";
import {
  applyStorageSync,
  getLatestStorageSyncScan,
  getStorageSyncScan,
  startStorageSyncScan,
  STORAGE_SYNC_GC_TIME_MS,
  STORAGE_SYNC_POLL_INTERVAL_MS,
  type StorageSyncApplyInput,
  type StorageSyncScanInput,
  type StorageSyncScanResult,
} from "../api/storageSync";
import { isJobTerminal } from "../jobs/progress";
import { isSyncApplyOutcomeApplied, recordAppliedScanJobId } from "./storageSyncState";
import { invalidateDatasetWriteCaches } from "./useDatasetWriteRefresh";

function subscribeStorageSyncVisibility(onStoreChange: () => void): () => void {
  if (typeof document === "undefined") return () => undefined;
  document.addEventListener("visibilitychange", onStoreChange);
  return () => {
    document.removeEventListener("visibilitychange", onStoreChange);
  };
}

function getStorageSyncDocumentVisible(): boolean {
  return typeof document === "undefined" || !document.hidden;
}

/** 标签页隐藏（document.hidden）时暂停存储同步轮询定时器，恢复可见后自动继续。 */
function useStorageSyncDocumentVisible(): boolean {
  return useSyncExternalStore(
    subscribeStorageSyncVisibility,
    getStorageSyncDocumentVisible,
    () => true,
  );
}

/** 判断管理员身份，普通成员绝不发起管理员同步端点请求。 */
function useCanAccessStorageSync(): { readonly allowed: boolean; readonly accountId?: string } {
  const identity = useCurrentAccount();
  return {
    allowed: identity.data?.role === "administrator",
    accountId: identity.data?.account_id,
  };
}

/**
 * 查询最近一次存储根扫描作业及预览报告；若该作业尚未进入终态则按 2.5 秒间隔自动轮询，终态、隐藏标签页或出错即停止。
 */
export function useLatestStorageSyncScan(enabled: boolean): UseQueryResult<StorageSyncScanResult> {
  const client = useAccountClient();
  const visible = useStorageSyncDocumentVisible();
  const { allowed, accountId } = useCanAccessStorageSync();
  return useQuery({
    queryKey: ["storage-sync", accountId, "latest"],
    enabled: enabled && allowed,
    queryFn: ({ signal }) => getLatestStorageSyncScan({ client, payload: undefined, signal }),
    refetchInterval: !visible
      ? false
      : (query) => {
          if (query.state.error) return false;
          const currentJob = query.state.data?.job;
          if (!currentJob) return false;
          return isJobTerminal(currentJob) ? false : STORAGE_SYNC_POLL_INTERVAL_MS;
        },
    refetchIntervalInBackground: false,
    staleTime: 0,
    gcTime: STORAGE_SYNC_GC_TIME_MS,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

/**
 * 按指定扫描作业编号轮询进度与冻结预览报告，进入终态、隐藏标签页或请求报错后停止轮询。
 */
export function useStorageSyncScan(
  jobId: string | null,
  enabled = true,
): UseQueryResult<StorageSyncScanResult> {
  const client = useAccountClient();
  const visible = useStorageSyncDocumentVisible();
  const { allowed, accountId } = useCanAccessStorageSync();
  return useQuery({
    queryKey: ["storage-sync", accountId, "scan", jobId],
    enabled: enabled && Boolean(jobId) && allowed,
    queryFn: ({ signal }) =>
      getStorageSyncScan({ client, jobId: jobId ?? "", payload: undefined, signal }),
    refetchInterval: !visible
      ? false
      : (query) => {
          if (query.state.error) return false;
          const currentJob = query.state.data?.job;
          if (!currentJob) return STORAGE_SYNC_POLL_INTERVAL_MS;
          return isJobTerminal(currentJob) ? false : STORAGE_SYNC_POLL_INTERVAL_MS;
        },
    refetchIntervalInBackground: false,
    staleTime: 0,
    gcTime: STORAGE_SYNC_GC_TIME_MS,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

/**
 * 轮询已提交的存储同步应用作业直到终态；作业结束后自动刷新数据集浏览、树、筛选项、一致性面板与存储根缓存。
 */
export function useStorageSyncApplyJob(jobId: string | null, enabled = true): UseQueryResult<Job> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  const visible = useStorageSyncDocumentVisible();
  const { allowed, accountId } = useCanAccessStorageSync();
  const query = useQuery({
    queryKey: ["storage-sync", accountId, "apply-job", jobId],
    enabled: enabled && Boolean(jobId) && allowed,
    queryFn: ({ signal }) => getJob({ client, jobId: jobId ?? "", payload: undefined, signal }),
    refetchInterval: !visible
      ? false
      : (current) => {
          if (current.state.error) return false;
          const job = current.state.data;
          if (!job) return STORAGE_SYNC_POLL_INTERVAL_MS;
          return isJobTerminal(job) ? false : STORAGE_SYNC_POLL_INTERVAL_MS;
        },
    refetchIntervalInBackground: false,
    staleTime: 0,
    gcTime: STORAGE_SYNC_GC_TIME_MS,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });

  // 同一终态作业仅触发一次全量缓存失效，覆盖数据集列表、树、筛选项、详情、模型、创建、导航与路径迁移状态。
  const refreshedJobId = useRef<string | null>(null);
  useEffect(() => {
    const job = query.data;
    if (!job || !isJobTerminal(job) || refreshedJobId.current === job.job_id) return;
    refreshedJobId.current = job.job_id;
    const applied = isSyncApplyOutcomeApplied(job);
    if (applied) {
      const rawScanId = job.parameters.scan_job_id;
      if (
        (typeof rawScanId === "number" && Number.isFinite(rawScanId)) ||
        (typeof rawScanId === "string" && rawScanId.trim().length > 0)
      ) {
        recordAppliedScanJobId(String(rawScanId));
      }
      void queryClient.invalidateQueries({ queryKey: ["storage-sync"] });
    }
    invalidateDatasetWriteCaches(queryClient, { client, followSizing: applied });
  }, [query.data, queryClient, client]);

  return query;
}

/**
 * 发起一次存储根一键只读扫描作业，并刷新作业列表与同步状态缓存。
 */
export function useStartStorageSyncScan(): UseMutationResult<
  Job,
  Error,
  StorageSyncScanInput | undefined
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload) =>
      startStorageSyncScan({ client, payload, signal: new AbortController().signal }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["storage-sync"] });
      void queryClient.invalidateQueries({ queryKey: ["jobs", "list"] });
    },
    retry: false,
  });
}

/**
 * 提交管理员审阅勾选后的存储同步应用作业。
 */
export function useApplyStorageSync(): UseMutationResult<Job, Error, StorageSyncApplyInput> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload) =>
      applyStorageSync({ client, payload, signal: new AbortController().signal }),
    onSuccess: (job, payload) => {
      void queryClient.invalidateQueries({ queryKey: ["jobs", "list"] });
      if (isJobTerminal(job)) {
        const applied = isSyncApplyOutcomeApplied(job);
        if (applied) {
          recordAppliedScanJobId(payload.scan_job_id);
          void queryClient.invalidateQueries({ queryKey: ["storage-sync"] });
        }
        invalidateDatasetWriteCaches(queryClient, { client, followSizing: applied });
      }
    },
    retry: false,
  });
}

/** 一键取消命中的忽略路径请求参数。 */
export interface UnignoreScanPathInput {
  /** 命中的存储根名称。 */
  readonly storageRootName: string;
  /** 诊断条目记录的相对路径。 */
  readonly relPath: string;
}

/** 一键取消忽略后的结果摘要。 */
export interface UnignoreScanPathResult {
  /** 实际被移除的忽略规则相对路径；若规则已不存在则为 null。 */
  readonly removedRelPath: string | null;
}

/**
 * 根据诊断项的 (storageRootName, relPath) 查找并移除命中的管理员动态忽略规则。
 * 后端 ignored_hit 诊断不含 ignore_id，因此先读该根忽略列表并匹配最长前缀规则再删除。
 */
export function useUnignoreScanPath(): UseMutationResult<
  UnignoreScanPathResult,
  Error,
  UnignoreScanPathInput
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ storageRootName, relPath }) => {
      const signal = new AbortController().signal;
      const list = await listStorageScanIgnores({
        client,
        name: storageRootName,
        payload: undefined,
        signal,
      });
      const normalized = relPath.replace(/^\/+|\/+$/g, "");
      const matched = list.items
        .filter((entry) => {
          const rule = entry.rel_path.replace(/^\/+|\/+$/g, "");
          return normalized === rule || normalized.startsWith(`${rule}/`);
        })
        .sort((left, right) => right.rel_path.length - left.rel_path.length)[0];
      if (!matched) {
        return { removedRelPath: null };
      }
      await removeStorageScanIgnore({
        client,
        name: storageRootName,
        ignoreId: matched.ignore_id,
        payload: undefined,
        signal,
      });
      return { removedRelPath: matched.rel_path };
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["storage-scan-ignores"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-roots"] });
    },
    retry: false,
  });
}
