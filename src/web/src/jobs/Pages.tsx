import "./jobs.css";
// 作业页面契约（08）：Ant Design 与统一 DiagnosticCard；不直接 fetch、不计算后端结果。
import { ToolRunPanel } from "../tools/ToolRunPanel";
import { ToolStreamLog } from "../tools/ToolStreamLog";
import { useEffect, useRef, useState, type ReactElement } from "react";
import {
  Alert,
  Breadcrumb,
  Button,
  Card,
  Flex,
  Input,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
  Progress,
} from "antd";
import { createLink, getRouteApi, Link, useRouter } from "@tanstack/react-router";
import { useIsFetching, useQueryClient } from "@tanstack/react-query";
import type { Job, JobLog, JobSearch } from "../api/jobs";
import { toFailureView } from "../api/problems";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { exactBytes, formatBytes } from "../datasets/formatBytes";
import { useScheduling } from "../scheduling/queries";
import { formatDateTime } from "../time";
import {
  useJobs,
  useJob,
  useJobLog,
  useCancelJob,
  useResubmitJob,
  useBatchCancelJobs,
} from "./queries";
import type { JobTiming } from "./progress";
import { jobStatusLabel, useJobTiming, isJobTerminal } from "./progress";

const RouteLinkButton = createLink(Button);
const DatasetLinkButton = RouteLinkButton;
const jobsRoute = getRouteApi("/jobs");
const JOB_SEARCH_DEBOUNCE_MS = 300;
/** 日志容器滚动条距离底部不超过该像素阈值时视为贴底，新日志到达自动滚到底部。 */
const LOG_STICK_BOTTOM_THRESHOLD_PX = 24;
const COPY_FEEDBACK_DURATION_MS = 2000;
const DATASET_APPLY_TYPES = new Set([
  "download_ingest_apply",
  "tool_ingest",
  "nav_write_apply",
  "storage_sync_apply",
  "dataset_enrich_metadata",
]);
const SYSTEM_SUBJOB_TYPES = new Set([
  "dataset_sizing",
  "nav_size_sync",
  "nav_create_dataset_preview",
  "nav_create_link_preview",
  "nav_fields_preview",
  "nav_repoint_preview",
  "nav_lineage_preview",
  "nav_classification_rename_preview",
  "nav_classification_remove_preview",
  "dataset_size",
  "dataset_size_sync",
  "nav_write_preview",
  "download_ingest_preview",
]);

function cleanJobSearch(input: JobSearch): JobSearch {
  return {
    ...(input.state ? { state: input.state } : {}),
    ...(input.type_name ? { type_name: input.type_name } : {}),
    ...(input.q ? { q: input.q } : {}),
    ...(input.exclude_subjobs ? { exclude_subjobs: true } : {}),
    ...(input.limit !== undefined ? { limit: input.limit } : {}),
    ...(input.cursor ? { cursor: input.cursor } : {}),
  };
}

interface JobsCursorHistory {
  filterKey: string;
  targetCursor: string | undefined;
  settled: boolean;
  stack: (string | undefined)[];
}

// 按路由实例缓存游标栈，避免壳层在异步路由守卫过渡帧重挂载子页面时冲掉翻页历史。
const cursorHistoryByRouter = new WeakMap<object, JobsCursorHistory>();

/**
 * 显示所有提交人的作业列表及可分享的多维筛选与游标翻页。
 */
export function JobsPage(): ReactElement {
  const routerInstance = useRouter();
  const search = jobsRoute.useSearch();
  const navigate = jobsRoute.useNavigate();
  const filterKey = `${search.state ?? ""}\0${search.type_name ?? ""}\0${search.q ?? ""}\0${search.exclude_subjobs ? "1" : "0"}\0${String(search.limit ?? "")}`;
  const [cursorStack, setCursorStackState] = useState<(string | undefined)[]>(() => {
    const saved = cursorHistoryByRouter.get(routerInstance);
    if (!saved || saved.filterKey !== filterKey) return [];
    if (saved.settled && !search.cursor) return [];
    return saved.stack;
  });
  const clearCursorStack = (): void => {
    setCursorStackState([]);
    cursorHistoryByRouter.delete(routerInstance);
  };
  const pushOrPopCursorStack = (
    nextStack: (string | undefined)[],
    targetCursor: string | undefined,
  ): void => {
    setCursorStackState(nextStack);
    if (nextStack.length === 0) {
      cursorHistoryByRouter.delete(routerInstance);
    } else {
      cursorHistoryByRouter.set(routerInstance, {
        filterKey,
        targetCursor,
        settled: search.cursor === targetCursor,
        stack: nextStack,
      });
    }
  };
  const savedHistory = cursorHistoryByRouter.get(routerInstance);
  if (savedHistory && !savedHistory.settled && search.cursor === savedHistory.targetCursor) {
    savedHistory.settled = true;
  }
  const [syncedFilterKey, setSyncedFilterKey] = useState(filterKey);
  const [syncedCursor, setSyncedCursor] = useState(search.cursor);
  if (syncedFilterKey !== filterKey) {
    setSyncedFilterKey(filterKey);
    if (cursorStack.length > 0) {
      clearCursorStack();
    }
  }
  if (syncedCursor !== search.cursor) {
    setSyncedCursor(search.cursor);
    if (!search.cursor && cursorStack.length > 0 && savedHistory?.targetCursor === undefined) {
      clearCursorStack();
    }
  }
  return (
    <section className="jobs-page">
      <header className="jobs-header">
        <Breadcrumb items={[{ title: "作业" }, { title: "列表" }]} />
        <Flex className="jobs-header-row" align="center" justify="space-between" wrap gap="middle">
          <div>
            <Typography.Title level={2} className="jobs-title">
              作业列表
            </Typography.Title>
            <Typography.Text type="secondary" className="jobs-header-sub">
              查看所有后台任务的排队、执行进度、实时输出与排障诊断。
            </Typography.Text>
          </div>
          <Space wrap>
            <RouteLinkButton type="primary" to="/downloads">
              新建下载
            </RouteLinkButton>
            <RouteLinkButton to="/tools">工具库</RouteLinkButton>
            <RouteLinkButton to="/scheduling">并发与调度</RouteLinkButton>
          </Space>
        </Flex>
      </header>
      <Card>
        <div className="jobs-list-content">
          <JobFilters
            search={search}
            invalid={Boolean(search.invalidJobSearch)}
            onUpdate={(next) => {
              clearCursorStack();
              void navigate({ search: cleanJobSearch({ ...next, cursor: undefined }) });
            }}
            onReset={() => {
              clearCursorStack();
              void navigate({ search: {} });
            }}
          />
          {search.invalidJobSearch ? (
            <Alert
              type="error"
              showIcon
              title="作业筛选参数不合法"
              description="当前地址栏中的筛选或翻页参数格式无效，请清空筛选后重新查询。"
              action={
                <Button
                  size="small"
                  onClick={() => {
                    clearCursorStack();
                    void navigate({ search: {} });
                  }}
                >
                  清空筛选
                </Button>
              }
            />
          ) : (
            <JobListContent
              search={search}
              canGoPrev={cursorStack.length > 0}
              onFirstPage={() => {
                clearCursorStack();
                void navigate({ search: cleanJobSearch({ ...search, cursor: undefined }) });
              }}
              onPrevPage={() => {
                if (cursorStack.length === 0) return;
                const copy = [...cursorStack];
                const prevCursor = copy.pop();
                pushOrPopCursorStack(copy, prevCursor);
                void navigate({ search: cleanJobSearch({ ...search, cursor: prevCursor }) });
              }}
              onNextPage={(nextCursor) => {
                pushOrPopCursorStack([...cursorStack, search.cursor ?? undefined], nextCursor);
                void navigate({ search: cleanJobSearch({ ...search, cursor: nextCursor }) });
              }}
              onToggleExcludeSubjobs={(exclude) => {
                clearCursorStack();
                void navigate({
                  search: cleanJobSearch({
                    ...search,
                    exclude_subjobs: exclude ? true : undefined,
                    cursor: undefined,
                  }),
                });
              }}
            />
          )}
        </div>
      </Card>
    </section>
  );
}

/**
 * 显示一个作业的状态、进度、摘要、诊断和控制按钮。
 * @returns /jobs/$jobId 的详情；支持工具运行面板/流式日志、下载调参与入库、等待原因及 GPU 卡号、诊断前置与日志工具栏。
 * @throws 无；服务端 404、409 与其他错误用统一诊断；非法编号由路由显示 404，不在页面拼接服务器失败信息。
 * @sideEffects 调 useJob/useJobLog 或 ToolStreamLog；queued/running 可取消，cancelling 禁用取消，终态可重提；任意账号均可操作。
 * @timeSemantics 进行中按间隔轮询，终态取最后日志后停止；已用时以服务器 elapsed_s 加本地单调增量，终态使用冻结摘要。
 */
export function JobDetailPage(): ReactElement {
  const { jobId } = getRouteApi("/jobs/$jobId").useParams();
  const query = useJob(jobId);
  const timing = useJobTiming(query.data);
  if (query.isError) return <DiagnosticCard failure={toFailureView(query.error)} />;
  if (!query.data) return <Typography.Text>正在读取作业…</Typography.Text>;
  const job = query.data;
  const parentRunJobId = extractParentRunJobId(job);
  // 存在错误或警告诊断时将诊断卡上移至概要正下方，避免排障时先滚过长日志才能看到根因。
  const hasDiagnostics = job.diagnostics.length > 0;
  return (
    <section className="jobs-page">
      <JobDetailHeader job={job} />
      <Card title="概要">
        {job.wait_reason && (
          <Alert type="info" showIcon className="jobs-wait-alert" title={waitLabel(job)} />
        )}
        <div className="jobs-summary">
          <div className="jobs-meta-grid">
            <div className="jobs-meta-tile">提交人：{submitterLabel(job)}</div>
            <div className="jobs-meta-tile">GPU：{formatJobGpus(job)}</div>
            {job.progress && (
              <div className="jobs-meta-tile">
                阶段 {job.progress.stage_index}/{job.progress.stage_count} ·{" "}
                {job.progress.stage_name}
              </div>
            )}
          </div>
          <JobProgressView job={job} timing={timing} />
        </div>
        {(job.resubmitted_from || parentRunJobId) && (
          <div className="jobs-relations">
            <Space size="middle" wrap>
              {job.resubmitted_from && (
                <Link to="/jobs/$jobId" params={{ jobId: job.resubmitted_from }}>
                  重新提交自 #{job.resubmitted_from}
                </Link>
              )}
              {parentRunJobId && (
                <Link to="/jobs/$jobId" params={{ jobId: parentRunJobId }}>
                  父运行作业 #{parentRunJobId}
                </Link>
              )}
            </Space>
          </div>
        )}
        <div className="jobs-actions-bar">
          <JobActions key={job.job_id} job={job} />
        </div>
      </Card>
      {hasDiagnostics && (
        <Card title="诊断" className="jobs-diagnostics">
          <JobDiagnosticCard job={job} />
        </Card>
      )}
      <JobLogSection job={job} />
      {!hasDiagnostics && (
        <Card title="诊断" className="jobs-diagnostics">
          <Typography.Text type="secondary">当前作业无异常诊断</Typography.Text>
        </Card>
      )}
    </section>
  );
}

function formatJobGpus(job: Job): string {
  // 优先展示完整多卡列表，无 gpu_indices 的旧记录回退到主卡号 gpu_index。
  const indices =
    job.gpu_indices.length > 0
      ? job.gpu_indices
      : job.gpu_index !== null && job.gpu_index !== undefined
        ? [job.gpu_index]
        : [];
  return indices.length > 0 ? indices.join(", ") : "未分配";
}

function JobDetailHeader({ job }: { job: Job }): ReactElement {
  const jumpToDataset = canJumpToDataset(job);
  const datasetQuery = jumpToDataset ? extractDatasetQuery(job) : undefined;
  return (
    <header className="jobs-header">
      <Breadcrumb items={[{ title: "作业" }, { title: "详情" }]} />
      <Flex className="jobs-header-row" align="center" justify="space-between" wrap gap="small">
        <Flex align="center" wrap gap="small">
          <Typography.Title level={2} className="jobs-title">
            {job.display_name} #{job.job_id}
          </Typography.Title>
          <Tag color={jobStatusTagColor(job)}>{jobStatusLabel(job)}</Tag>
        </Flex>
        <Space wrap>
          <RouteLinkButton to="/jobs">← 返回作业列表</RouteLinkButton>
          {jumpToDataset &&
            (datasetQuery ? (
              <DatasetLinkButton type="primary" to="/datasets" search={{ q: datasetQuery }}>
                前往数据集
              </DatasetLinkButton>
            ) : (
              <DatasetLinkButton type="primary" to="/datasets">
                前往数据集
              </DatasetLinkButton>
            ))}
        </Space>
      </Flex>
    </header>
  );
}

// 保持已有组件导出路径；应用外壳直接引用独立模块，以便作业页按路由拆包。
export { WorkerStatusBanner } from "./WorkerStatusBanner";

function isToolStreamJob(typeName: string): boolean {
  return typeName === "tool_preflight" || typeName === "tool_run" || typeName === "tool_run_gpu";
}

function JobLogSection({ job }: { job: Job }): ReactElement {
  const showToolPanel = job.type_name === "tool_run" || job.type_name === "tool_run_gpu";
  const streaming = isToolStreamJob(job.type_name);
  return (
    <>
      {showToolPanel && <ToolRunPanel job={job} />}
      <Card title={streaming ? "实时工具输出" : "作业日志"}>
        {streaming ? <ToolStreamLog job={job} /> : <JobLogPanel key={job.job_id} job={job} />}
      </Card>
    </>
  );
}

function JobFilters({
  search,
  invalid,
  onUpdate,
  onReset,
}: {
  search: JobSearch;
  invalid: boolean;
  onUpdate: (next: JobSearch) => void;
  onReset: () => void;
}): ReactElement {
  const queryClient = useQueryClient();
  const listFetchingCount = useIsFetching({ queryKey: ["jobs", "list"] });
  // 筛选下拉仅需读取一次静态作业类型目录，关闭持续轮询避免驻留 /jobs 时后台刷 /api/worker/scheduling。
  const scheduling = useScheduling({ poll: false });
  const externalQ = search.q ?? "";
  const [syncedQ, setSyncedQ] = useState(externalQ);
  const [draftQ, setDraftQ] = useState(externalQ);
  if (syncedQ !== externalQ) {
    setSyncedQ(externalQ);
    setDraftQ(externalQ);
  }
  const timerRef = useRef<number | undefined>(undefined);
  useEffect(
    () => () => {
      window.clearTimeout(timerRef.current);
    },
    [],
  );
  const typeOptions = Array.isArray(scheduling.data?.types)
    ? scheduling.data.types.map((t) => ({ value: t.type_name, label: t.display_name }))
    : [];
  const hasFilter =
    Boolean(search.state) ||
    Boolean(search.type_name) ||
    Boolean(search.q) ||
    Boolean(search.cursor) ||
    Boolean(draftQ.trim()) ||
    search.limit !== undefined ||
    invalid;
  function commitKeyword(raw: string): void {
    window.clearTimeout(timerRef.current);
    const normalized = raw.trim() || undefined;
    if (normalized !== (search.q ?? undefined) || Boolean(search.cursor) || invalid) {
      onUpdate({ ...search, q: normalized });
    }
  }
  return (
    <div className="jobs-filter-bar">
      <Input.Search
        aria-label="关键词搜索"
        placeholder="搜索作业名称、编号、类型或参数…"
        allowClear
        value={draftQ}
        className="jobs-filter-search"
        onChange={(event) => {
          const nextValue = event.target.value;
          setDraftQ(nextValue);
          window.clearTimeout(timerRef.current);
          const normalized = nextValue.trim() || undefined;
          if (!normalized) {
            if (search.q !== undefined || Boolean(search.cursor)) {
              onUpdate({ ...search, q: undefined });
            }
            return;
          }
          timerRef.current = window.setTimeout(() => {
            onUpdate({ ...search, q: normalized });
          }, JOB_SEARCH_DEBOUNCE_MS);
        }}
        onSearch={(value) => {
          setDraftQ(value);
          commitKeyword(value);
        }}
      />
      <Select
        aria-label="作业类型"
        placeholder="全部作业类型"
        value={search.type_name ?? undefined}
        allowClear
        className="jobs-filter"
        onChange={(nextType) => {
          window.clearTimeout(timerRef.current);
          onUpdate({ ...search, type_name: nextType, q: draftQ.trim() || undefined });
        }}
        options={typeOptions}
      />
      <Select
        aria-label="作业状态"
        placeholder="全部状态"
        value={search.state ?? undefined}
        allowClear
        className="jobs-filter"
        onChange={(nextState) => {
          window.clearTimeout(timerRef.current);
          onUpdate({ ...search, state: nextState, q: draftQ.trim() || undefined });
        }}
        options={[
          { value: "queued", label: "排队中" },
          { value: "running", label: "运行中" },
          { value: "cancelling", label: "正在取消" },
          { value: "completed", label: "已完成" },
          { value: "cancelled", label: "已取消" },
          { value: "interrupted", label: "已中断" },
        ]}
      />
      <div className="jobs-filter-actions">
        <Button
          autoInsertSpace={false}
          disabled={!hasFilter}
          onClick={() => {
            window.clearTimeout(timerRef.current);
            setDraftQ("");
            onReset();
          }}
        >
          重置
        </Button>
        <Button
          autoInsertSpace={false}
          aria-label="刷新"
          disabled={invalid || listFetchingCount > 0}
          loading={!invalid && listFetchingCount > 0}
          onClick={() => {
            void queryClient.invalidateQueries({ queryKey: ["jobs", "list"] });
          }}
        >
          刷新
        </Button>
      </div>
    </div>
  );
}

function JobBatchActions({
  items,
  selectedIds,
  onClear,
}: {
  items: readonly Job[];
  selectedIds: readonly string[];
  onClear: () => void;
}): ReactElement | null {
  const batchCancel = useBatchCancelJobs();
  const queuedIds = items.filter((item) => item.state === "queued").map((item) => item.job_id);
  const activeSelected = selectedIds.filter((id) =>
    items.some(
      (item) => item.job_id === id && (item.state === "queued" || item.state === "running"),
    ),
  );
  if (!queuedIds.length && !activeSelected.length && !batchCancel.data && !batchCancel.error) {
    return null;
  }
  return (
    <Flex vertical gap="small">
      <Flex gap="small" wrap>
        {activeSelected.length > 0 && (
          <Button
            danger
            loading={batchCancel.isPending}
            onClick={() => {
              batchCancel.mutate(activeSelected, { onSuccess: onClear });
            }}
          >
            取消选中作业（{activeSelected.length}）
          </Button>
        )}
        {queuedIds.length > 0 && (
          <Button
            loading={batchCancel.isPending}
            onClick={() => {
              batchCancel.mutate(queuedIds, { onSuccess: onClear });
            }}
          >
            一键取消本页排队作业（{queuedIds.length}）
          </Button>
        )}
      </Flex>
      {batchCancel.data && (
        <Alert
          type="info"
          title={`已批量取消 ${String(batchCancel.data.cancelled.length)} 个作业${
            batchCancel.data.skipped.length > 0
              ? `，跳过 ${String(batchCancel.data.skipped.length)} 个`
              : ""
          }`}
        />
      )}
      {batchCancel.error && <DiagnosticCard failure={toFailureView(batchCancel.error)} />}
    </Flex>
  );
}

function JobListContent({
  search,
  canGoPrev,
  onFirstPage,
  onPrevPage,
  onNextPage,
  onToggleExcludeSubjobs,
}: {
  search: JobSearch;
  canGoPrev: boolean;
  onFirstPage: () => void;
  onPrevPage: () => void;
  onNextPage: (nextCursor: string) => void;
  onToggleExcludeSubjobs: (exclude: boolean) => void;
}): ReactElement {
  const query = useJobs(search);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const hideSubjobs = Boolean(search.exclude_subjobs);
  if (query.isError) return <DiagnosticCard failure={toFailureView(query.error)} />;
  const allItems = query.data?.items ?? [];
  const items = hideSubjobs
    ? allItems.filter((item) => !SYSTEM_SUBJOB_TYPES.has(item.type_name))
    : allItems;
  return (
    <>
      <Flex justify="space-between" align="center" gap="small" wrap>
        <JobBatchActions
          items={items}
          selectedIds={selectedIds}
          onClear={() => {
            setSelectedIds([]);
          }}
        />
        <Space size="small">
          <Switch
            size="small"
            aria-label="隐藏派生子作业"
            checked={hideSubjobs}
            onChange={(checked) => {
              onToggleExcludeSubjobs(checked);
            }}
          />
          <Typography.Text type="secondary">隐藏体积刷新与预览子作业</Typography.Text>
        </Space>
      </Flex>
      <Table<Job>
        scroll={{ x: "max-content" }}
        rowKey="job_id"
        pagination={false}
        loading={query.isPending}
        dataSource={items}
        rowSelection={{
          selectedRowKeys: selectedIds,
          onChange: (keys) => {
            setSelectedIds(keys.map(String));
          },
          getCheckboxProps: (record) => ({
            disabled: record.state !== "queued" && record.state !== "running",
          }),
        }}
        columns={[
          {
            title: "编号",
            dataIndex: "job_id",
            render: (_value: unknown, job) => (
              <Link to="/jobs/$jobId" params={{ jobId: job.job_id }}>
                #{job.job_id}
              </Link>
            ),
          },
          { title: "类型", dataIndex: "display_name" },
          {
            title: "目标摘要",
            render: (_value: unknown, job) => {
              const target = summarizeJobTarget(job);
              return target === "—" ? (
                "—"
              ) : (
                <Typography.Text className="jobs-target-cell" ellipsis={{ tooltip: target }}>
                  {target}
                </Typography.Text>
              );
            },
          },
          {
            title: "状态",
            render: (_value: unknown, job) => (
              <Tag color={jobStatusTagColor(job)}>{jobStatusLabel(job)}</Tag>
            ),
          },
          {
            title: "进度 / 阶段",
            render: (_value: unknown, job) => formatJobProgressSummary(job),
          },
          { title: "等待原因", render: (_value: unknown, job) => waitLabel(job) },
          {
            title: "提交时间 / 耗时",
            render: (_value: unknown, job) => {
              const duration =
                job.state === "queued"
                  ? "—"
                  : formatElapsedDuration(
                      isJobTerminal(job) ? job.summary?.elapsed_s : job.elapsed_s,
                    );
              return (
                <div>
                  <div>{formatDateTime(job.submitted_at)}</div>
                  <Typography.Text type="secondary">耗时 {duration}</Typography.Text>
                </div>
              );
            },
          },
          {
            title: "提交人",
            render: (_value: unknown, job) => submitterLabel(job),
          },
        ]}
      />
      <Flex justify="end">
        <Space>
          {Boolean(search.cursor) && <Button onClick={onFirstPage}>回到首页</Button>}
          <Button disabled={!canGoPrev} onClick={onPrevPage}>
            上一页
          </Button>
          <Button
            disabled={!query.data?.next_cursor}
            onClick={() => {
              if (query.data?.next_cursor) {
                onNextPage(query.data.next_cursor);
              }
            }}
          >
            下一页
          </Button>
        </Space>
      </Flex>
    </>
  );
}

function canJumpToDataset(job: Job): boolean {
  const outcome = job.summary?.outcome;
  return (
    DATASET_APPLY_TYPES.has(job.type_name) &&
    job.state === "completed" &&
    (outcome === "succeeded" || outcome === "succeeded_with_warnings")
  );
}

function extractParentRunJobId(job: Job): string | null {
  if (job.type_name !== "tool_ingest" && job.type_name !== "tool_cleanup") return null;
  const raw = job.parameters.run_job_id;
  if (typeof raw === "number" && Number.isInteger(raw) && raw >= 1) return String(raw);
  if (typeof raw === "string" && /^[1-9][0-9]*$/.test(raw.trim())) return raw.trim();
  return null;
}

function extractDatasetQuery(job: Job): string | undefined {
  for (const key of ["dataset_name", "dataset_id", "entry_path"] as const) {
    const raw = job.parameters[key];
    if (typeof raw === "string" && raw.trim()) return raw.trim();
  }
  const nonPathArtifacts = (job.summary?.artifacts ?? job.artifacts)
    .map((item) => item.trim())
    .filter((item) => Boolean(item) && !item.startsWith("/"));
  if (job.type_name === "storage_sync_apply" && nonPathArtifacts.length !== 1) {
    return undefined;
  }
  return nonPathArtifacts[0] || undefined;
}

function jobStatusTagColor(job: Job): "processing" | "success" | "warning" | "error" | "default" {
  if (job.state === "running") return "processing";
  if (job.state === "cancelling" || job.state === "interrupted") return "warning";
  if (job.state === "completed") {
    const outcome = job.summary?.outcome;
    if (outcome === "succeeded") return "success";
    if (outcome === "succeeded_with_warnings" || outcome === "partially_succeeded") {
      return "warning";
    }
    if (outcome === "failed") return "error";
  }
  return "default";
}

function summarizeStringTarget(params: Record<string, unknown>): string | null {
  if (typeof params.tool_id === "string" && params.tool_id.trim()) {
    const nested = params.params;
    if (nested && typeof nested === "object" && !Array.isArray(nested)) {
      const repo = (nested as Record<string, unknown>).repo;
      if (typeof repo === "string" && repo.trim()) {
        return `${params.tool_id.trim()} · ${repo.trim()}`;
      }
    }
  }
  for (const key of [
    "repo_id",
    "dataset_name",
    "dataset_id",
    "entry_path",
    "tool_id",
    "target_dir",
    "target_subdir",
    "link_path",
    "storage_root_name",
  ] as const) {
    const value = params[key];
    if (typeof value === "string" && value.trim()) {
      const baseRel = params.base_rel_dir;
      if (key === "storage_root_name" && typeof baseRel === "string" && baseRel.trim()) {
        return `${value.trim()}:${baseRel.trim()}`;
      }
      return value.trim();
    }
  }
  return null;
}

function summarizeToolIngestTarget(params: Record<string, unknown>): string | null {
  if (Array.isArray(params.items)) {
    const first: unknown = (params.items as unknown[])[0];
    if (first && typeof first === "object" && !Array.isArray(first)) {
      const rec = first as Record<string, unknown>;
      if (typeof rec.dataset_name === "string" && rec.dataset_name.trim()) {
        return rec.dataset_name.trim();
      }
      if (
        typeof rec.relative_name === "string" &&
        rec.relative_name.trim() &&
        rec.relative_name !== "."
      ) {
        return rec.relative_name.trim();
      }
    }
  }
  const runId = params.run_job_id;
  if (
    (typeof runId === "number" && Number.isFinite(runId)) ||
    (typeof runId === "string" && runId.trim())
  ) {
    const dirText =
      typeof params.target_dir === "string" && params.target_dir.trim()
        ? `${params.target_dir.trim()} · `
        : "";
    return `${dirText}运行 #${String(runId).trim()}`;
  }
  return null;
}

function summarizeJobTarget(job: Job): string {
  const params = job.parameters;
  if (job.type_name === "tool_ingest") {
    const ingestTarget = summarizeToolIngestTarget(params);
    if (ingestTarget) return ingestTarget;
  }
  const direct = summarizeStringTarget(params);
  if (direct) return direct;
  if (Array.isArray(params.root_names)) {
    const names = params.root_names.filter((item): item is string => typeof item === "string");
    if (names.length > 0) return names.join("、");
  }
  if (Array.isArray(params.dataset_ids)) {
    const ids = params.dataset_ids.filter((item): item is string => typeof item === "string");
    if (ids.length === 1 && ids[0]) return ids[0];
    if (ids.length > 1) return `${String(ids.length)} 个数据集`;
  }
  for (const [key, prefix] of [
    ["preview_job_id", "预览"],
    ["scan_job_id", "扫描"],
    ["run_job_id", "运行"],
    ["arch_id", "架构"],
    ["robot_id", "机器人"],
  ] as const) {
    const raw = params[key];
    if (
      (typeof raw === "number" && Number.isFinite(raw)) ||
      (typeof raw === "string" && raw.trim())
    ) {
      return `${prefix} #${String(raw).trim()}`;
    }
  }
  return "—";
}

function formatProgressUnitCount(done: number, total: number | null, unit: string): string {
  if (unit === "字节") {
    const doneBytes = formatBytes(done);
    return total === null ? `已处理 ${doneBytes}` : `${doneBytes}/${formatBytes(total)}`;
  }
  const suffix = unit ? ` ${unit}` : "";
  return total === null
    ? `已处理 ${String(done)}${suffix}`
    : `${String(done)}/${String(total)}${suffix}`;
}

function formatJobProgressSummary(job: Job): string {
  if (isJobTerminal(job) || !job.progress) return "—";
  const { stage_name, done, total, unit } = job.progress;
  const countText = formatProgressUnitCount(done, total, unit);
  if (total === null) {
    return stage_name ? `${stage_name} · ${countText}` : countText;
  }
  const percent = total === 0 ? 0 : Math.round((100 * done) / total);
  const summary = `${countText}（${String(percent)}%）`;
  return stage_name ? `${stage_name} · ${summary}` : summary;
}

function formatElapsedDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) {
    return "—";
  }
  if (seconds < 60) return `${seconds.toFixed(1)} 秒`;
  if (seconds < 3600) {
    const mins = Math.floor(seconds / 60);
    const secs = Math.floor(seconds % 60);
    return `${String(mins)} 分 ${String(secs)} 秒`;
  }
  const hours = Math.floor(seconds / 3600);
  const mins = Math.floor((seconds % 3600) / 60);
  return `${String(hours)} 小时 ${String(mins)} 分`;
}

function copyTextToClipboard(text: string): Promise<boolean> {
  const clipboard = (
    window.navigator as { clipboard?: { writeText?: (value: string) => Promise<void> } }
  ).clipboard;
  if (!clipboard?.writeText) return Promise.resolve(false);
  return clipboard.writeText(text).then(
    () => true,
    () => false,
  );
}

function JobLogPanel({ job }: { job: Job }): ReactElement {
  const [paused, setPaused] = useState(false);
  const [frozenTail, setFrozenTail] = useState<JobLog["tail"] | null>(null);
  const [copied, setCopied] = useState(false);
  const copyTimerRef = useRef<number | undefined>(undefined);
  const logRef = useRef<HTMLPreElement | null>(null);
  const stickToBottomRef = useRef(true);
  const query = useJobLog(job, paused);

  useEffect(
    () => () => {
      window.clearTimeout(copyTimerRef.current);
    },
    [],
  );

  // 暂停时冻结展示快照，防止后台滑动窗口淘汰旧行导致用户阅读或划词选区错位。
  const activeTail = paused && frozenTail ? frozenTail : query.data?.tail;
  const text = activeTail?.status === "available" ? activeTail.lines.join("\n") : "";

  useEffect(() => {
    const element = logRef.current;
    if (!element || paused || activeTail?.status !== "available" || !stickToBottomRef.current) {
      return;
    }
    element.scrollTop = element.scrollHeight;
  }, [text, paused, activeTail?.status]);

  if (query.isError && !frozenTail) return <DiagnosticCard failure={toFailureView(query.error)} />;
  if (!activeTail) return <Typography.Text>正在读取日志…</Typography.Text>;
  if (activeTail.status === "cleared") return <Typography.Text>作业日志已清除</Typography.Text>;
  if (activeTail.status === "not_started") return <Typography.Text>作业未开始</Typography.Text>;

  const terminal = isJobTerminal(job);
  return (
    <section className="jobs-log-panel">
      <div className="jobs-log-toolbar">
        <Space size="small" wrap>
          {activeTail.truncated && (
            <Typography.Text type="secondary">仅显示日志末尾</Typography.Text>
          )}
          {paused && <Tag color="warning">已暂停刷新</Tag>}
          {copied && <Typography.Text type="secondary">已复制</Typography.Text>}
        </Space>
        <Space size="small" wrap>
          <Button
            size="small"
            disabled={terminal && !paused}
            onClick={() => {
              if (paused) {
                setPaused(false);
                setFrozenTail(null);
                void query.refetch();
              } else {
                setFrozenTail(activeTail);
                setPaused(true);
              }
            }}
          >
            {paused ? "恢复刷新" : "暂停刷新"}
          </Button>
          <Button
            size="small"
            aria-label="复制日志"
            onClick={() => {
              void copyTextToClipboard(text).then((ok) => {
                if (!ok) return;
                setCopied(true);
                window.clearTimeout(copyTimerRef.current);
                copyTimerRef.current = window.setTimeout(() => {
                  setCopied(false);
                }, COPY_FEEDBACK_DURATION_MS);
              });
            }}
          >
            复制日志
          </Button>
        </Space>
      </div>
      <pre
        ref={logRef}
        role="log"
        aria-label="作业日志"
        className="jobs-log"
        onScroll={(event) => {
          const element = event.currentTarget;
          const distance = element.scrollHeight - element.scrollTop - element.clientHeight;
          stickToBottomRef.current = distance <= LOG_STICK_BOTTOM_THRESHOLD_PX;
        }}
      >
        {text}
      </pre>
    </section>
  );
}

function JobActions({ job }: { job: Job }): ReactElement {
  const cancel = useCancelJob(job.job_id);
  const resubmit = useResubmitJob(job.job_id);
  return (
    <div>
      {isJobTerminal(job) ? (
        <Button
          aria-label="重新提交"
          loading={resubmit.isPending}
          disabled={resubmit.isPending}
          onClick={() => {
            resubmit.mutate();
          }}
        >
          重新提交
        </Button>
      ) : (
        <Button
          aria-label="取消作业"
          loading={cancel.isPending}
          disabled={cancel.isPending || job.state === "cancelling"}
          onClick={() => {
            cancel.mutate();
          }}
        >
          取消作业
        </Button>
      )}
      {cancel.isError && <DiagnosticCard failure={toFailureView(cancel.error)} />}
      {resubmit.isError && <DiagnosticCard failure={toFailureView(resubmit.error)} />}
    </div>
  );
}

function JobProgressView({ job, timing }: { job: Job; timing: JobTiming }): ReactElement {
  const progress = job.progress;
  return (
    <div className="jobs-summary">
      {progress &&
        (progress.total === null ? (
          <div>
            已处理{" "}
            {progress.unit === "字节" ? (
              <span title={exactBytes(progress.done)}>{formatBytes(progress.done)}</span>
            ) : (
              `${String(progress.done)} ${progress.unit}`
            )}
          </div>
        ) : (
          <Progress
            aria-label="作业进度"
            percent={progress.total === 0 ? 0 : Math.round((100 * progress.done) / progress.total)}
          />
        ))}
      <Flex gap="large" wrap>
        {progress && (
          <div>
            条目 {progress.total_items} · 失败 {progress.failed_items} · 警告{" "}
            {progress.warning_count}
          </div>
        )}
        {timing.elapsedSeconds !== null && (
          <div>已用时间 {timing.elapsedSeconds.toFixed(1)} 秒</div>
        )}
        {timing.unitsPerSecond !== null && (
          <div>速度 {formatProgressSpeed(timing.unitsPerSecond, progress?.unit)}</div>
        )}
        {timing.remainingSeconds !== null && (
          <div>剩余时间 {timing.remainingSeconds.toFixed(1)} 秒</div>
        )}
      </Flex>
    </div>
  );
}

function formatProgressSpeed(unitsPerSecond: number, unit: string | undefined): string {
  if (unit === "字节") {
    const text = formatBytes(unitsPerSecond);
    return text === "未知" ? text : `${text}/s`;
  }
  return `${unitsPerSecond.toFixed(1)} ${unit ?? ""}/秒`;
}

// 等待是资源展示原因，独立于后端作业状态与结局。
function waitLabel(job: Job): string {
  return job.wait_reason === "gpu"
    ? "等待 GPU"
    : job.wait_reason === "navigation_lock"
      ? "等待导航层写锁"
      : "";
}

// 固定系统身份由空编号判断；同名账号仍显示账号身份及删除标记。
function submitterLabel(job: Job): string {
  const actor = job.submitted_by;
  if (actor.account_id === null) return "系统";
  return (
    actor.name +
    (actor.name === "系统" ? `（账号 #${actor.account_id}）` : "") +
    (actor.deleted ? "（已删除）" : "")
  );
}
