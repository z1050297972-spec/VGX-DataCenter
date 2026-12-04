import "./jobs.css";
// 作业页面契约（08）：Ant Design 与统一 DiagnosticCard；不直接 fetch、不计算后端结果。
import { DownloadDetail } from "./DownloadDetail";
import { IngestConversion, IngestDownload } from "../downloads/Ingest";
import { useEffect, useRef, useState, type ReactElement } from "react";
import {
  Alert,
  Breadcrumb,
  Button,
  Card,
  Col,
  Flex,
  Input,
  Row,
  Select,
  Space,
  Steps,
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
const CleaningReportButton = RouteLinkButton;
const DatasetLinkButton = RouteLinkButton;
const jobsRoute = getRouteApi("/jobs");
const JOB_SEARCH_DEBOUNCE_MS = 300;
/** 日志容器滚动条距离底部不超过该像素阈值时视为贴底，新日志到达自动滚到底部。 */
const LOG_STICK_BOTTOM_THRESHOLD_PX = 24;
const COPY_FEEDBACK_DURATION_MS = 2000;
const DATASET_APPLY_TYPES = new Set([
  "download_ingest_apply",
  "conversion_ingest_apply",
  "nav_write_apply",
]);

function cleanJobSearch(input: JobSearch): JobSearch {
  return {
    ...(input.state ? { state: input.state } : {}),
    ...(input.type_name ? { type_name: input.type_name } : {}),
    ...(input.q ? { q: input.q } : {}),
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
  const filterKey = `${search.state ?? ""}\0${search.type_name ?? ""}\0${search.q ?? ""}\0${String(search.limit ?? "")}`;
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
          <Typography.Title level={2} className="jobs-title">
            作业列表
          </Typography.Title>
          <Space wrap>
            <RouteLinkButton type="primary" to="/downloads">
              新建下载
            </RouteLinkButton>
            <RouteLinkButton to="/conversions">转换暂存</RouteLinkButton>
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
            />
          )}
        </div>
      </Card>
    </section>
  );
}

/**
 * 显示一个作业的状态、进度、摘要、诊断和控制按钮。
 * @returns /jobs/$jobId 的详情；增加等待原因及领到的 GPU 卡号（终态保留历史），未领卡明确显示未分配；仅账号编号为 null 时按系统身份显示；有编号的同名账号保持账号删除标记；展示“阶段 2/4 · 名称”、已知总数进度条（百分比四舍五入为整数）或未知总数已处理量、独立计数、已用时间、速度/剩余、日志最后几十行和 DiagnosticCard；取消/中断无结果仍保留进度。
 * @throws 无；服务端404、409 与其他错误用统一诊断；非法编号由路由显示404，不在页面拼接服务器失败信息。
 * @sideEffects 调 useJob/useJobLog；queued/running 可取消，cancelling 禁用取消，终态可重提；任意账号均可操作；显示重新提交自链接和历史名字删除标记，不输出工具 HTML。
 * @timeSemantics 进行中每秒轮询，终态取最后日志后停止；速度最近 10 秒、样本不足不显示，未知总数不显示百分比/剩余；已用时以服务器 elapsed_s 加本地单调增量，终态使用冻结摘要。
 */
export function JobDetailPage(): ReactElement {
  const { jobId } = getRouteApi("/jobs/$jobId").useParams();
  const query = useJob(jobId);
  const timing = useJobTiming(query.data);
  if (query.isError) return <DiagnosticCard failure={toFailureView(query.error)} />;
  if (!query.data) return <Typography.Text>正在读取作业…</Typography.Text>;
  const job = query.data;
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
          <Row gutter={[16, 8]}>
            <Col xs={24} sm={8}>
              <div>提交人：{submitterLabel(job)}</div>
            </Col>
            <Col xs={24} sm={8}>
              <div>GPU：{job.gpu_index ?? "未分配"}</div>
            </Col>
            {job.progress && (
              <Col xs={24} sm={8}>
                <div>
                  阶段 {job.progress.stage_index}/{job.progress.stage_count} ·{" "}
                  {job.progress.stage_name}
                </div>
              </Col>
            )}
          </Row>
          <JobProgressView job={job} timing={timing} />
        </div>
        {job.resubmitted_from && (
          <Link to="/jobs/$jobId" params={{ jobId: job.resubmitted_from }}>
            重新提交自 #{job.resubmitted_from}
          </Link>
        )}
        <JobActions key={job.job_id} job={job} />
      </Card>
      {hasDiagnostics && (
        <Card title="诊断" className="jobs-diagnostics">
          <JobDiagnosticCard job={job} />
        </Card>
      )}
      {job.type_name === "download" && (
        <>
          <DownloadDetail job={job} />
          <IngestDownload job={job} />
        </>
      )}
      <CleaningLinks job={job} />
      {canIngestConversion(job) && <IngestConversion jobId={job.job_id} />}
      <Card title="作业日志">
        <JobLogPanel key={job.job_id} job={job} />
      </Card>
      {!hasDiagnostics && (
        <Card title="诊断" className="jobs-diagnostics">
          <Typography.Text type="secondary">当前作业无异常诊断</Typography.Text>
        </Card>
      )}
    </section>
  );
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
  const scheduling = useScheduling();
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
    <Flex gap="small" wrap="wrap" align="center">
      <Input.Search
        aria-label="关键词搜索"
        placeholder="搜索作业名称、编号、类型或参数…"
        allowClear
        value={draftQ}
        style={{ width: 280, maxWidth: "100%" }}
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
    </Flex>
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
}: {
  search: JobSearch;
  canGoPrev: boolean;
  onFirstPage: () => void;
  onPrevPage: () => void;
  onNextPage: (nextCursor: string) => void;
}): ReactElement {
  const query = useJobs(search);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  if (query.isError) return <DiagnosticCard failure={toFailureView(query.error)} />;
  const items = query.data?.items ?? [];
  return (
    <>
      <JobBatchActions
        items={items}
        selectedIds={selectedIds}
        onClear={() => {
          setSelectedIds([]);
        }}
      />
      <Table<Job>
        scroll={{ x: "max-content" }}
        rowKey="job_id"
        pagination={false}
        loading={query.isPending}
        dataSource={query.data?.items}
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

// M4-07：终态也包含失败和取消，只有成功产物才能检查入库。
function canIngestConversion(job: Job): boolean {
  const outcome = job.summary?.outcome;
  return (
    job.type_name.startsWith("convert_") &&
    (outcome === "succeeded" || outcome === "succeeded_with_warnings")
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

function extractDatasetQuery(job: Job): string | undefined {
  for (const key of ["dataset_name", "dataset_id", "entry_path"] as const) {
    const raw = job.parameters[key];
    if (typeof raw === "string" && raw.trim()) return raw.trim();
  }
  const artifact = (job.summary?.artifacts ?? job.artifacts).find(
    (item) => Boolean(item.trim()) && !item.startsWith("/"),
  );
  return artifact?.trim() || undefined;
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

function summarizeJobTarget(job: Job): string {
  const params = job.parameters;
  for (const key of [
    "repo_id",
    "dataset_name",
    "dataset_id",
    "entry_path",
    "target_dir",
    "target_subdir",
    "link_path",
  ] as const) {
    const value = params[key];
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  const previewId = params.preview_job_id ?? params.cleaning_preview_job_id;
  if (
    (typeof previewId === "number" && Number.isFinite(previewId)) ||
    (typeof previewId === "string" && previewId.trim())
  ) {
    return `预览 #${String(previewId).trim()}`;
  }
  const robotId = params.robot_id;
  if (
    (typeof robotId === "number" && Number.isFinite(robotId)) ||
    (typeof robotId === "string" && robotId.trim())
  ) {
    return `机器人 #${String(robotId).trim()}`;
  }
  return "—";
}

function formatJobProgressSummary(job: Job): string {
  if (isJobTerminal(job) || !job.progress) return "—";
  const { stage_name, done, total } = job.progress;
  if (total === null) return stage_name || "—";
  const percent = total === 0 ? 0 : Math.round((100 * done) / total);
  return stage_name ? `${stage_name} · ${String(percent)}%` : `${String(percent)}%`;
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
      <ConversionArtifacts job={job} />
      <ConversionProgress progress={progress} />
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

// 逐特征进度与收尾产物一起展示；未知分项保持计数，结果只来自服务端快照。
function ConversionProgress({ progress }: { progress: Job["progress"] }): ReactElement {
  return (
    <>
      {progress?.parts.map((part) => (
        <ProgressPartView key={part.name} part={part} />
      ))}
      {progress?.conversion && (
        <div>
          产物：{progress.conversion.total_episodes} episodes · {progress.conversion.total_frames}{" "}
          帧 · {progress.conversion.codebase_version}
          <div>{progress.conversion.output_path}</div>
        </div>
      )}
    </>
  );
}

// 分项使用接口生成类型；未知总数保留计数文字，不推算百分比。
function ProgressPartView({
  part,
}: {
  part: NonNullable<Job["progress"]>["parts"][number];
}): ReactElement {
  return (
    <div>
      <Flex justify="space-between" gap="small" wrap>
        <Typography.Text>{part.name}</Typography.Text>
        <Typography.Text>
          {part.done}/{part.total ?? "未知"} {part.unit}
        </Typography.Text>
      </Flex>
      <Progress
        aria-label={`${part.name}进度`}
        percent={part.total ? Math.round((100 * part.done) / part.total) : 0}
        showInfo={part.total !== null}
      />
    </div>
  );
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

// M4.5：预览报告所有登录用户可读；成功含带警告成功，不为失败作业伪造报告入口。
function CleaningLinks({ job }: { job: Job }): ReactElement | null {
  const outcome = job.summary?.outcome;
  if (
    job.type_name.startsWith("cleaning_preview_") &&
    (outcome === "succeeded" || outcome === "succeeded_with_warnings")
  ) {
    return (
      <Card>
        <CleaningReportButton
          type="primary"
          to="/cleaning/$jobId"
          params={{ jobId: job.job_id }}
          search={{ onlyIssues: false }}
        >
          查看清洗报告
        </CleaningReportButton>
      </Card>
    );
  }
  if (!job.type_name.startsWith("convert_")) return null;
  const previewId = job.parameters.cleaning_preview_job_id;
  return (
    <Card title="转换阶段">
      <Steps
        size="small"
        current={job.progress ? job.progress.stage_index - 1 : -1}
        items={["核对工具", "核对输入", "扫描", "转换", "剔除", "收尾"].map((title) => ({ title }))}
      />
      {typeof previewId === "number" && Number.isSafeInteger(previewId) && previewId > 0 && (
        <Link
          to="/cleaning/$jobId"
          params={{ jobId: String(previewId) }}
          search={{ onlyIssues: false }}
        >
          清洗报告 #{previewId}
        </Link>
      )}
    </Card>
  );
}

// 只展示服务端已记录路径，禁止按当前存储配置重建历史位置。
function ConversionArtifacts({ job }: { job: Job }): ReactElement | null {
  if (!job.type_name.startsWith("convert_") || job.artifacts.length === 0) return null;
  return (
    <div aria-label="已记录转换路径">
      <Typography.Text>实际暂存及产物位置（后台已记录）</Typography.Text>
      {job.artifacts.map((path) => (
        <div key={path}>{path}</div>
      ))}
    </div>
  );
}
