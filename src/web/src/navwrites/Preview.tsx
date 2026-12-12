// M1-09 预览展示与一键生效跟踪：只投影保存的报告与作业状态，不在前端重算替换规则。
import { useEffect, useRef, type ReactElement } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { Alert, Table, Typography } from "antd";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import {
  getJob,
  listJobs,
  JOB_GC_TIME_MS,
  JOB_POLL_INTERVAL_MS,
  JOB_STALE_TIME_MS,
  type Job,
} from "../api/jobs";
import { getNavigationPreview, type NavigationPreview } from "../api/dataOrigin";
import { invalidateDatasetWriteCaches } from "../datasets/useDatasetWriteRefresh";
import { formatJobWaitReason } from "../jobs/InlineJobProgressBanner";
import { isJobTerminal, jobStatusLabel } from "../jobs/progress";
import { useShowJobCard } from "../jobs/cardContext";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { formatDateTime } from "../time";
import "./writes.css";

/** 一键自动生效（auto_apply: true）的轮询与完成回调输入。 */
export interface AutoApplyTrackerOptions {
  /** 预览请求返回的作业编号；未进入自动生效流程时传 undefined。 */
  previewJobId: string | undefined;
  /** 可选公共作业卡片标题；发现后继写作业时在页面展示进度卡片。 */
  cardTitle?: string;
  /** 自动写入成功完成后的单次回调（例如关闭弹窗或收起内联编辑）。 */
  onSuccess?: () => void;
}

/** 一键自动生效的实时状态快照。 */
export interface AutoApplyTracker {
  /** 预览或后继写入是否仍在执行中。 */
  running: boolean;
  /** 预览作业快照。 */
  previewJob: Job | undefined;
  /** 后继 nav_write_apply 写作业快照（若已入队）。 */
  writeJob: Job | undefined;
  /** 轮询或查找过程中的请求错误。 */
  error: unknown;
}

/** 后继 nav_write_apply 查找的短暂重试间隔、次数与游标翻页上限，覆盖 >50 排队作业或瞬时派发延迟。 */
const FOLLOWUP_LOOKUP_INTERVAL_MS = 800;
const FOLLOWUP_LOOKUP_MAX_POLLS = 3;
const FOLLOWUP_LOOKUP_MAX_PAGES = 3;

async function findNavWriteFollowupJob(
  client: ReturnType<typeof useAccountClient>,
  previewJobId: string | undefined,
  signal: AbortSignal,
): Promise<Job | null> {
  if (!previewJobId) return null;
  let cursor: string | undefined = undefined;
  for (let pageIdx = 0; pageIdx < FOLLOWUP_LOOKUP_MAX_PAGES; pageIdx += 1) {
    const page = await listJobs({
      client,
      payload: { type_name: "nav_write_apply", limit: 50, ...(cursor ? { cursor } : {}) },
      signal,
    });
    const matched = page.items.find(
      (item) =>
        item.type_name === "nav_write_apply" &&
        String(item.parameters.preview_job_id) === previewJobId,
    );
    if (matched) return matched;
    if (!page.next_cursor) break;
    cursor = page.next_cursor;
  }
  return null;
}

function jobSucceeded(job: Job | undefined): boolean {
  return (
    job?.state === "completed" &&
    (job.summary?.outcome === "succeeded" || job.summary?.outcome === "succeeded_with_warnings")
  );
}

/**
 * 跟踪 auto_apply=true 导航预览及其原子后继写作业，完成后自动刷新 datasets 缓存。
 */
export function useAutoApplyTracker(options: AutoApplyTrackerOptions): AutoApplyTracker {
  const { previewJobId, cardTitle, onSuccess } = options;
  const client = useAccountClient();
  const account = useCurrentAccount();
  const cache = useQueryClient();
  const showCard = useShowJobCard();
  const queryBase = {
    retry: false,
    staleTime: JOB_STALE_TIME_MS,
    gcTime: JOB_GC_TIME_MS,
    refetchOnWindowFocus: false,
  } as const;
  const previewJob = useQuery({
    ...queryBase,
    queryKey: ["navigation-auto-apply", account.data?.account_id, "preview", previewJobId],
    queryFn: ({ signal }) =>
      getJob({ client, payload: undefined, jobId: previewJobId ?? "", signal }),
    enabled: Boolean(previewJobId),
    refetchInterval: (query) =>
      query.state.data && isJobTerminal(query.state.data) ? false : JOB_POLL_INTERVAL_MS,
  });
  const previewSucceeded = jobSucceeded(previewJob.data);
  const attemptsByPreviewRef = useRef<Map<string, number>>(new Map());
  const followupLookup = useQuery({
    ...queryBase,
    queryKey: ["navigation-auto-apply", account.data?.account_id, "followup", previewJobId],
    queryFn: async ({ signal }) => {
      const attempt = (attemptsByPreviewRef.current.get(previewJobId ?? "") ?? 0) + 1;
      if (previewJobId) attemptsByPreviewRef.current.set(previewJobId, attempt);
      const matched = await findNavWriteFollowupJob(client, previewJobId, signal);
      return { job: matched, exhausted: matched !== null || attempt >= FOLLOWUP_LOOKUP_MAX_POLLS };
    },
    enabled: Boolean(previewJobId) && previewSucceeded,
    refetchInterval: (query) =>
      query.state.error || query.state.data?.job || query.state.data?.exhausted
        ? false
        : FOLLOWUP_LOOKUP_INTERVAL_MS,
  });
  const followupJob = followupLookup.data?.job ?? null;
  const followupId = followupJob?.job_id;
  const lookupSettled = followupLookup.isSuccess && followupLookup.data.exhausted;
  // 复用全局 ["jobs", "detail", followupId] 查询键，消除与悬浮 JobCard 的并发双倍轮询。
  const writeDetail = useQuery({
    ...queryBase,
    queryKey: ["jobs", "detail", followupId],
    queryFn: ({ signal }) =>
      getJob({ client, payload: undefined, jobId: followupId ?? "", signal }),
    enabled: Boolean(previewJobId) && Boolean(followupId),
    refetchInterval: (query) =>
      query.state.data && isJobTerminal(query.state.data) ? false : JOB_POLL_INTERVAL_MS,
    refetchOnWindowFocus: (query) => !query.state.data || !isJobTerminal(query.state.data),
  });

  const shownCardRef = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!cardTitle || !followupJob || shownCardRef.current === followupJob.job_id) return;
    shownCardRef.current = followupJob.job_id;
    showCard(followupJob, cardTitle);
  }, [cardTitle, followupJob, showCard]);

  const status = resolveAutoApplyStatus(
    previewJobId,
    previewJob.data,
    lookupSettled,
    followupJob,
    writeDetail.data,
    previewJob.error ?? followupLookup.error ?? writeDetail.error,
  );
  const completedRef = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!previewJobId || !status.done || completedRef.current === previewJobId) return;
    completedRef.current = previewJobId;
    invalidateDatasetWriteCaches(cache, { client, followSizing: status.succeeded });
    void cache.invalidateQueries({ queryKey: ["jobs"] });
    if (status.succeeded) onSuccess?.();
  }, [previewJobId, status.done, status.succeeded, cache, client, onSuccess]);

  return {
    running: status.running,
    previewJob: previewJob.data,
    writeJob: writeDetail.data ?? followupJob ?? undefined,
    error: status.error,
  };
}

function resolveAutoApplyStatus(
  previewJobId: string | undefined,
  previewJob: Job | undefined,
  lookupDone: boolean,
  followupJob: Job | null | undefined,
  writeJob: Job | undefined,
  error: unknown,
): { running: boolean; done: boolean; succeeded: boolean; error: unknown } {
  if (!previewJobId) return { running: false, done: false, succeeded: false, error: undefined };
  if (error) return { running: false, done: true, succeeded: false, error };
  if (!previewJob || !isJobTerminal(previewJob))
    return { running: true, done: false, succeeded: false, error: undefined };
  if (!jobSucceeded(previewJob))
    return { running: false, done: true, succeeded: false, error: undefined };
  if (!lookupDone) return { running: true, done: false, succeeded: false, error: undefined };
  // 后端 _followups 在所有 auto_apply=true 预览成功同事务无条件入队 nav_write_apply；查不到说明漏扫或异常，不能谎报成功。
  if (followupJob === null)
    return { running: false, done: true, succeeded: false, error: undefined };
  if (!writeJob || !isJobTerminal(writeJob))
    return { running: true, done: false, succeeded: false, error: undefined };
  return { running: false, done: true, succeeded: jobSucceeded(writeJob), error: undefined };
}

/**
 * 渲染一键自动生效的进度提示与失败诊断。
 */
export function AutoApplyStatus({ tracker }: { tracker: AutoApplyTracker }): ReactElement | null {
  if (tracker.error) return <DiagnosticCard failure={toFailureView(tracker.error)} />;
  if (tracker.running) {
    if (!tracker.writeJob && tracker.previewJob && jobSucceeded(tracker.previewJob)) {
      return <Alert type="info" showIcon title="已提交修改，正在查询自动写入作业…" />;
    }
    const activeJob = tracker.writeJob ?? tracker.previewJob;
    if (activeJob?.state === "queued") {
      const waitReason = formatJobWaitReason(activeJob);
      return (
        <Alert
          type="info"
          showIcon
          title={`已提交修改，作业 #${activeJob.job_id} 排队中${waitReason ? `（${waitReason}）` : ""}`}
        />
      );
    }
    const suffix = activeJob ? `（${jobStatusLabel(activeJob)}）` : "";
    return <Alert type="info" showIcon title={`已提交修改，正在自动写入生效${suffix}`} />;
  }
  if (tracker.writeJob && isJobTerminal(tracker.writeJob) && !jobSucceeded(tracker.writeJob)) {
    return <JobDiagnosticCard job={tracker.writeJob} />;
  }
  if (
    tracker.previewJob &&
    isJobTerminal(tracker.previewJob) &&
    !jobSucceeded(tracker.previewJob)
  ) {
    return <JobDiagnosticCard job={tracker.previewJob} />;
  }
  if (tracker.previewJob && jobSucceeded(tracker.previewJob) && !tracker.writeJob) {
    return (
      <Alert
        type="error"
        showIcon
        title="预览已完成，但未找到自动派发的导航写入作业，请前往作业列表核查或手动确认写入"
        action={<Link to="/jobs">前往作业列表</Link>}
      />
    );
  }
  return null;
}

/**
 * 查询 worker 预览作业及其成功报告。
 * @param previewId - 预览作业文本编号，undefined 时不发请求。
 * @returns 作业和报告两个独立查询，失败不伪装成空预览。
 * @throws Error 缺少账号或 Query Provider。
 * @sideEffects 通过统一客户端读取作业与已保存预览；不写导航。
 * @timeSemantics 作业每秒轮询至终态，报告成功后读取一次；离页取消、缓存立即释放、无重试。
 */
export function useNavigationPreview(previewId: string | undefined) {
  const client = useAccountClient();
  const account = useCurrentAccount();
  const options = {
    retry: false,
    staleTime: JOB_STALE_TIME_MS,
    gcTime: JOB_GC_TIME_MS,
    refetchOnWindowFocus: false,
  } as const;
  const job = useQuery({
    ...options,
    queryKey: ["navigation-write", account.data?.account_id, "job", previewId],
    queryFn: ({ signal }) => getJob({ client, payload: undefined, jobId: previewId ?? "", signal }),
    enabled: !!previewId,
    refetchInterval: (query) =>
      query.state.data && isJobTerminal(query.state.data) ? false : JOB_POLL_INTERVAL_MS,
  });
  const successful =
    job.data?.state === "completed" &&
    (job.data.summary?.outcome === "succeeded" ||
      job.data.summary?.outcome === "succeeded_with_warnings");
  const report = useQuery({
    ...options,
    queryKey: ["navigation-write", account.data?.account_id, "report", previewId],
    queryFn: ({ signal }) => getNavigationPreview({ client, payload: previewId ?? "", signal }),
    enabled: !!previewId && successful,
  });
  return { job, report };
}

/**
 * 展示 worker 预览状态和失败诊断。
 * @param props - 同一个预览编号对应的查询结果。
 * @returns 当前状态、异步冲突或读取失败，不出现确认按钮。
 * @throws 无。
 * @sideEffects 无；请求由调用者的 hook 管理。
 * @timeSemantics 状态来自最近一次作业快照。
 */
export function PreviewStatus(props: ReturnType<typeof useNavigationPreview>): ReactElement {
  const waitReason = props.job.data?.state === "queued" ? formatJobWaitReason(props.job.data) : "";
  return (
    <>
      {props.job.data && (
        <p role="status">
          预览作业：{jobStatusLabel(props.job.data)}
          {waitReason ? `（${waitReason}）` : ""}
        </p>
      )}
      {props.job.data && <JobDiagnosticCard job={props.job.data} />}
      {props.job.error && <DiagnosticCard failure={toFailureView(props.job.error)} />}
      {props.report.error && <DiagnosticCard failure={toFailureView(props.report.error)} />}
    </>
  );
}

/** 预览投影参数，不能携带客户端生成的计划。 */
interface DifferencesProps {
  /** worker 已成功保存的同一份报告。 */ preview: NavigationPreview;
}
/**
 * 展示分字段计数、全部正文替换及原本缺失的路径。
 * @param props - 服务端生成的完整报告。
 * @returns 有分页的差异表与独立缺失提示，不使用 HTML 注入。
 * @throws 无。
 * @sideEffects 只改变表格当前页，不提交请求。
 * @timeSemantics 预览时刻统一用 formatDateTime 显示本地时间。
 */
export function NavigationDifferences(props: DifferencesProps): ReactElement {
  const preview = props.preview;
  const counts = preview.report.field_counts;
  const changes = preview.report.repoint_changes ?? preview.report.listed_changes;
  const missing = preview.report.notices.filter((notice) => notice.code === "old_path_missing");
  return (
    <section className="navigation-write" aria-label="导航写入预览差异">
      <Typography.Title level={4}>预览差异</Typography.Title>
      <p>
        预览时间：<time dateTime={preview.created_at}>{formatDateTime(preview.created_at)}</time>
      </p>
      <p>
        文件 {preview.report.file_count} 个；链接 {preview.report.link_count} 条
      </p>
      <Table
        size="small"
        rowKey={(row) => `${row.file}:${row.field}`}
        scroll={{ x: 640 }}
        dataSource={counts}
        pagination={{ pageSize: 20 }}
        columns={[
          { title: "文件", dataIndex: "file" },
          { title: "字段", dataIndex: "field" },
          { title: "替换数量", dataIndex: "count" },
        ]}
      />
      <Table
        size="small"
        rowKey="key"
        scroll={{ x: 800 }}
        dataSource={changes.map((row, index) => ({ ...row, key: String(index) }))}
        pagination={{ pageSize: 20 }}
        columns={[
          { title: "文件", dataIndex: "file" },
          { title: "位置", dataIndex: "json_path" },
          { title: "修改前", dataIndex: "before" },
          { title: "修改后", dataIndex: "after" },
        ]}
      />
      {preview.changes.length > 0 && (
        <Table
          size="small"
          rowKey="key"
          scroll={{ x: 800 }}
          dataSource={preview.changes.map((row, index) => ({ ...row, key: String(index) }))}
          pagination={{ pageSize: 20 }}
          columns={[
            { title: "步骤路径", dataIndex: "file" },
            { title: "操作", dataIndex: "json_path" },
            { title: "修改前", dataIndex: "before" },
            { title: "修改后", dataIndex: "after" },
          ]}
        />
      )}
      {missing.length > 0 && (
        <section aria-label="旧位置原本不存在">
          <Alert type="warning" title="旧位置原本就不存在，仍将替换" />
          {missing.map((notice, index) => (
            <div className="navigation-write-scroll" key={index}>
              {notice.objects.map(([key, value]) => (
                <p key={key}>
                  {key}：{value}
                </p>
              ))}
            </div>
          ))}
        </section>
      )}
      {preview.report.notices
        .filter((notice) => notice.code !== "old_path_missing")
        .map((notice, index) => (
          <Alert key={index} type="info" title={notice.message} />
        ))}
      {preview.report.checks.map((check) => (
        <p key={check.name}>
          {check.name}：
          {check.scope === "full"
            ? "全量检查"
            : check.scope === "sampled"
              ? "抽样检查"
              : "执行后检查"}
          ；{check.detail}
        </p>
      ))}
    </section>
  );
}
