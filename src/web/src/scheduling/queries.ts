// 只读调度轮询；沿用第8张账号感知传输、身份缓存清理及取消生命周期。
import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import { getScheduling, type Scheduling } from "../api/scheduling";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { JOB_POLL_INTERVAL_MS, JOB_STALE_TIME_MS, JOB_GC_TIME_MS } from "../api/jobs";

/** 调度无活跃运行或排队作业时的空闲轮询间隔，单位毫秒；存在活跃占用时使用 JOB_POLL_INTERVAL_MS（2500ms）。 */
export const IDLE_SCHEDULING_POLL_MS = 10_000;

function hasActiveScheduling(data: Scheduling | undefined): boolean {
  if (!data) return false;
  if (data.navigation_job_id !== null) return true;
  if (data.types.some((item) => item.running_count > 0)) return true;
  if (data.gpus.some((card) => card.job_id !== null)) return true;
  return data.schedules.some(
    (item) =>
      item.last_state === "queued" ||
      item.last_state === "running" ||
      item.last_state === "cancelling",
  );
}

export interface UseSchedulingOptions {
  /** 是否周期轮询最新调度快照；仅读取静态作业类型筛选项时传 false，默认 true。 */
  readonly poll?: boolean;
}

/**
 * 轮询或单次读取只读调度状态，在同一页面同时显示资源和每日计划，或为作业页提供静态类型筛选项。
 * @param options - 可选轮询开关；默认开启轮询，传 `{ poll: false }` 时仅单次读取不后台轮询。
 * @returns Scheduling 的查询状态；请求失败保留 error，不合成空闲卡或零运行数。
 * @throws Error 账号 Provider 缺失；网络和服务端错误由查询结果返回供 DiagnosticCard 渲染。
 * @sideEffects 用 useAccountClient 调 getScheduling，queryKey 以 scheduling 为前缀并包含账号编号；身份改变清缓存、卸载取消请求，401 统一回登录。
 * @timeSemantics 开启轮询时活跃期按 JOB_POLL_INTERVAL_MS（2.5s）轮询、空闲退避至 IDLE_SCHEDULING_POLL_MS（10s）；关闭轮询时 refetchInterval=false，retry=false。
 */
export function useScheduling(options?: UseSchedulingOptions): UseQueryResult<Scheduling> {
  const poll = options?.poll ?? true;
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["scheduling", identity.data?.account_id],
    enabled: !!identity.data && !identity.data.must_change_password,
    queryFn: ({ signal }) => getScheduling({ client, payload: undefined, signal }),
    refetchInterval: poll
      ? (query) =>
          hasActiveScheduling(query.state.data) ? JOB_POLL_INTERVAL_MS : IDLE_SCHEDULING_POLL_MS
      : false,
    ...(poll ? {} : { refetchOnWindowFocus: false }),
    staleTime: JOB_STALE_TIME_MS,
    gcTime: JOB_GC_TIME_MS,
    retry: false,
  });
}
