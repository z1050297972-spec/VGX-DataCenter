// 导航写入、入库写入、重新检查和统计大小终态后的数据集缓存刷新，覆盖详情、列表、树、面板、筛选、模型与创建缓存。
import { useEffect, useRef } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useAccountClient } from "../accounts/runtime";
import { listJobs, type Job } from "../api/jobs";
import { isJobSucceeded } from "../jobs/InlineJobProgressBanner";
import { isJobTerminal } from "../jobs/progress";

type AccountClient = ReturnType<typeof useAccountClient>;

const DATASET_WRITE_JOB_TYPES = new Set([
  "nav_write_apply",
  "dataset_rescan",
  "dataset_sizing",
  "dataset_enrich_metadata",
  "download_ingest_apply",
  "tool_ingest",
  "storage_sync_apply",
]);

// 会触发后台异步派生 dataset_sizing 子作业的写入作业类型。
const SIZING_PARENT_JOB_TYPES = new Set([
  "nav_write_apply",
  "download_ingest_apply",
  "tool_ingest",
  "storage_sync_apply",
]);

/** 追踪派生 dataset_sizing 子作业终态的延迟轮询间隔（毫秒）。 */
const DATASET_SIZING_POLL_DELAY_MS = 1_500;
/** 追踪派生 dataset_sizing 子作业的最大轮询轮数，有界防泄漏（ADR 0005 / 规范 2.8）。 */
const DATASET_SIZING_MAX_POLLS = 6;

const activeSizingTimers = new WeakMap<QueryClient, ReturnType<typeof setTimeout>>();
const activeSizingCleanups = new WeakMap<QueryClient, () => void>();

function clearSizingFollowup(cache: QueryClient): void {
  const existing = activeSizingTimers.get(cache);
  if (existing !== undefined) {
    clearTimeout(existing);
    activeSizingTimers.delete(cache);
  }
  const cleanup = activeSizingCleanups.get(cache);
  if (cleanup !== undefined) {
    cleanup();
    activeSizingCleanups.delete(cache);
  }
}

function scheduleDatasetSizingFollowup(cache: QueryClient, client?: AccountClient): void {
  clearSizingFollowup(cache);
  const waitUntilVisible = (resumeAttempt: number): void => {
    if (typeof document === "undefined") return;
    const onVisibilityChange = (): void => {
      if (document.hidden) return;
      clearSizingFollowup(cache);
      if (cache.getQueryCache().getAll().length === 0) return;
      poll(resumeAttempt);
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    activeSizingCleanups.set(cache, () => {
      document.removeEventListener("visibilitychange", onVisibilityChange);
    });
  };
  const poll = (attempt: number): void => {
    if (typeof document !== "undefined" && document.hidden) {
      waitUntilVisible(attempt);
      return;
    }
    const timer = setTimeout(() => {
      activeSizingTimers.delete(cache);
      // 页面或测试卸载调用 cache.clear() 后立即停止，避免残余请求。
      if (cache.getQueryCache().getAll().length === 0) return;
      if (typeof document !== "undefined" && document.hidden) {
        waitUntilVisible(attempt);
        return;
      }
      if (!client) {
        void cache.invalidateQueries({ queryKey: ["datasets"] });
        return;
      }
      void listJobs({
        client,
        payload: { type_name: "dataset_sizing", limit: 20 },
        signal: new AbortController().signal,
      })
        .then((page) => {
          if (cache.getQueryCache().getAll().length === 0) return;
          const hasRunningSizing = page.items.some((item) => !isJobTerminal(item));
          if (hasRunningSizing && attempt < DATASET_SIZING_MAX_POLLS) {
            poll(attempt + 1);
            return;
          }
          void cache.invalidateQueries({ queryKey: ["datasets"] });
          void cache.invalidateQueries({ queryKey: ["jobs", "list"] });
        })
        .catch(() => {
          if (cache.getQueryCache().getAll().length === 0) return;
          void cache.invalidateQueries({ queryKey: ["datasets"] });
        });
    }, DATASET_SIZING_POLL_DELAY_MS);
    activeSizingTimers.set(cache, timer);
  };
  poll(1);
}

/**
 * 统一失效数据集写入或同步完成后的关联缓存，并可选在派生 dataset_sizing 子作业结束后追加刷新数据集大小。
 */
export function invalidateDatasetWriteCaches(
  cache: QueryClient,
  options?: { readonly client?: AccountClient; readonly followSizing?: boolean },
): void {
  void cache.invalidateQueries({ queryKey: ["datasets"] });
  void cache.invalidateQueries({ queryKey: ["storage-roots"] });
  void cache.invalidateQueries({ queryKey: ["downloads"] });
  void cache.invalidateQueries({ queryKey: ["models"] });
  void cache.invalidateQueries({ queryKey: ["creation"] });
  void cache.invalidateQueries({ queryKey: ["navigation"] });
  void cache.invalidateQueries({ queryKey: ["jobs", "list"] });
  if (options?.followSizing) {
    scheduleDatasetSizingFollowup(cache, options.client);
  }
}

/**
 * 观察到导航写入、入库写入、重新检查或统计大小终态时刷新数据集及上下游关联视图。
 * @param job - 已读取的作业；未取得时为 undefined。
 * @returns 无。
 * @throws 无；刷新失败由对应查询的诊断处理。
 * @sideEffects 每次挂载对同一终态作业仅失效一次 datasets、models、creation、navigation、downloads 和作业列表缓存；若写入成功且会派生 dataset_sizing，追加有界延迟刷新使大小从“未统计”自动更新。
 * @timeSemantics 复用 useJob 轮询；派生统计追踪最多 6 轮 × 1.5 秒。
 */
export function useDatasetWriteRefresh(job: Job | undefined): void {
  const cache = useQueryClient();
  const client = useAccountClient();
  const refreshed = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (
      !job ||
      !DATASET_WRITE_JOB_TYPES.has(job.type_name) ||
      !isJobTerminal(job) ||
      refreshed.current === job.job_id
    )
      return;
    refreshed.current = job.job_id;
    invalidateDatasetWriteCaches(cache, {
      client,
      followSizing: SIZING_PARENT_JOB_TYPES.has(job.type_name) && isJobSucceeded(job),
    });
  }, [job, cache, client]);
}
