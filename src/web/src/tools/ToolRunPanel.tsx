import "./tools.css";
// 工具运行产物与续跑/入库/清理控制面板（ADR 0013），直接嵌在 /jobs/$jobId 详情页。
import { useState, type ReactElement } from "react";
import {
  Alert,
  Button,
  Card,
  Descriptions,
  Flex,
  Input,
  Popconfirm,
  Space,
  Table,
  Tag,
  Typography,
} from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { JOB_POLL_INTERVAL_MS, type Job } from "../api/jobs";
import { toFailureView } from "../api/problems";
import {
  cleanupToolRun,
  getToolRun,
  ingestToolRun,
  resumeToolRun,
  type SubmitToolIngestInput,
  type ToolRunDetail,
  type ToolStagedItem,
} from "../api/tools";
import { DiagnosticCard } from "../DiagnosticCard";
import { isJobTerminal } from "../jobs/progress";

interface ToolRunPanelProps {
  /** 当前工具运行作业记录。 */
  job: Job;
}

/**
 * 在作业详情页展示本次工具运行的复现命令、溯源信息、发现的产物及续跑/入库/清理入口。
 * @param props - 包含工具运行作业的属性对象。
 * @returns 卡片视图；非工具运行或尚无元数据时返回提示。
 * @throws 无；请求失败以 DiagnosticCard 呈现。
 * @sideEffects 轮询 GET /api/tools/runs/{job_id}，并支持提交 resume、ingest、cleanup 作业。
 * @timeSemantics 运行中每 JOB_POLL_INTERVAL_MS 轮询，终态停止轮询。
 */
export function ToolRunPanel(props: ToolRunPanelProps): ReactElement {
  const { job } = props;
  const client = useAccountClient();
  const account = useCurrentAccount();
  const accountId = account.data?.account_id;
  const navigate = useNavigate();
  const cache = useQueryClient();
  const terminal = isJobTerminal(job);
  const [copied, setCopied] = useState(false);
  const [nameDrafts, setNameDrafts] = useState<Record<string, string>>({});
  const detail = useQuery({
    queryKey: ["tools", accountId, "run", job.job_id, terminal ? job.state : "active"],
    queryFn: ({ signal }) => getToolRun({ client, jobId: job.job_id, payload: undefined, signal }),
    refetchInterval: terminal ? false : JOB_POLL_INTERVAL_MS,
    retry: false,
    staleTime: 0,
    gcTime: 0,
  });
  const resume = useMutation({
    mutationFn: () =>
      resumeToolRun({
        client,
        jobId: job.job_id,
        payload: undefined,
        signal: new AbortController().signal,
      }),
    onSuccess: (created) => {
      void cache.invalidateQueries({ queryKey: ["jobs"] });
      void cache.invalidateQueries({ queryKey: ["scheduling"] });
      void navigate({ to: "/jobs/$jobId", params: { jobId: created.job_id } });
    },
  });
  const ingest = useMutation({
    mutationFn: (payload: SubmitToolIngestInput) =>
      ingestToolRun({
        client,
        jobId: job.job_id,
        payload,
        signal: new AbortController().signal,
      }),
    onSuccess: (created) => {
      void cache.invalidateQueries({ queryKey: ["jobs"] });
      void cache.invalidateQueries({ queryKey: ["scheduling"] });
      void navigate({ to: "/jobs/$jobId", params: { jobId: created.job_id } });
    },
  });
  const cleanup = useMutation({
    mutationFn: () =>
      cleanupToolRun({
        client,
        jobId: job.job_id,
        payload: undefined,
        signal: new AbortController().signal,
      }),
    onSuccess: (created) => {
      void cache.invalidateQueries({ queryKey: ["jobs"] });
      void cache.invalidateQueries({ queryKey: ["scheduling"] });
      void navigate({ to: "/jobs/$jobId", params: { jobId: created.job_id } });
    },
  });
  if (detail.isError) return <DiagnosticCard failure={toFailureView(detail.error)} />;
  const state = detail.data?.state;
  if (!state) {
    return (
      <Card title="工具运行信息">
        <Typography.Text type="secondary">
          作业尚未启动，启动后将展示执行命令与产物列表。
        </Typography.Text>
      </Card>
    );
  }
  const canOperate = terminal && !state.staging_cleaned;
  const failureInfo = terminal ? extractToolFailureInfo(job) : null;
  return (
    <Card title="工具运行信息与产物">
      <div className="tools-run-section">
        {failureInfo && (
          <Alert
            type="error"
            showIcon
            title={failureInfo.title}
            description={
              <div className="tools-failure-banner-body">
                {failureInfo.summary && (
                  <Typography.Paragraph className="tools-failure-summary">
                    {failureInfo.summary}
                  </Typography.Paragraph>
                )}
                {failureInfo.nextStep && (
                  <Typography.Text type="secondary">建议：{failureInfo.nextStep}</Typography.Text>
                )}
                <Typography.Text type="secondary">
                  可复制下方完整执行命令在终端复现定位，或排查后点击「原地续跑」。
                </Typography.Text>
              </div>
            }
          />
        )}
        <ToolTraceSummary state={state} />
        <ToolCommandBox commandLine={state.command_line} copied={copied} setCopied={setCopied} />
        {state.staging_cleaned && <Alert type="info" title="暂存目录与本机临时目录已清理" />}
        {state.items.length > 0 && (
          <StagedItemsTable
            items={state.items}
            nameDrafts={nameDrafts}
            canOperate={canOperate}
            busy={ingest.isPending}
            onDraftChange={(key, value) => {
              setNameDrafts((prev) => ({ ...prev, [key]: value }));
            }}
            onIngestOne={(item, customName) => {
              ingest.mutate({
                items: [{ relative_name: item.relative_name, dataset_name: customName }],
                target_dir: null,
              });
            }}
          />
        )}
        <ToolRunActions
          canOperate={canOperate}
          hasPending={state.items.some((item) => item.status !== "ingested")}
          isSinglePackage={isSinglePackageState(state.items)}
          resume={resume}
          ingest={ingest}
          cleanup={cleanup}
        />
      </div>
    </Card>
  );
}

function ToolTraceSummary(props: { state: NonNullable<ToolRunDetail["state"]> }): ReactElement {
  const { state } = props;
  const formatText = state.output_version
    ? `${state.output_format} ${state.output_version}`
    : state.output_format;
  const ingestLabel =
    state.ingest_mode === "none" ? "仅运行输出（不自动改列表）" : "自动整包登记为 1 个新数据集";
  return (
    <Descriptions size="small" column={{ xs: 1, sm: 2 }}>
      <Descriptions.Item label="工具">
        {state.tool.name}（{state.tool.version}）
      </Descriptions.Item>
      {(state.mode_label ?? state.mode_id) && (
        <Descriptions.Item label="运行模式">{state.mode_label ?? state.mode_id}</Descriptions.Item>
      )}
      <Descriptions.Item label="登记方式">{ingestLabel}</Descriptions.Item>
      <Descriptions.Item label="输出格式">{formatText}</Descriptions.Item>
      <Descriptions.Item label="Git 提交">
        {state.tool.git_commit ? state.tool.git_commit.slice(0, 10) : "非 Git 仓库"}
      </Descriptions.Item>
      <Descriptions.Item label="可执行文件 SHA-256">
        {state.tool.executable_sha256 ? state.tool.executable_sha256.slice(0, 12) : "未记录"}
      </Descriptions.Item>
      <Descriptions.Item label="输出目标">
        {state.output_root
          ? `${state.output_root} / ${state.target_dir}`
          : "本机工作区（tool_scratch，无输出根）"}
      </Descriptions.Item>
      {!state.staging_cleaned && (
        <Descriptions.Item label="暂存输出路径">{state.staging_dir}/out</Descriptions.Item>
      )}
    </Descriptions>
  );
}

function ToolCommandBox(props: {
  commandLine: string;
  copied: boolean;
  setCopied: (value: boolean) => void;
}): ReactElement {
  return (
    <div>
      <Flex justify="space-between" align="center" className="tools-command-head">
        <Typography.Text strong>执行命令（可直接复制到终端复现）</Typography.Text>
        <Button
          size="small"
          onClick={() => {
            void copyCommand(props.commandLine, props.setCopied);
          }}
        >
          {props.copied ? "已复制" : "复制命令"}
        </Button>
      </Flex>
      <pre className="tools-command-box">{props.commandLine}</pre>
    </div>
  );
}

function ToolRunActions(props: {
  canOperate: boolean;
  hasPending: boolean;
  isSinglePackage: boolean;
  resume: { isPending: boolean; isError: boolean; error: unknown; mutate: () => void };
  ingest: {
    isPending: boolean;
    isError: boolean;
    error: unknown;
    mutate: (payload: SubmitToolIngestInput) => void;
  };
  cleanup: { isPending: boolean; isError: boolean; error: unknown; mutate: () => void };
}): ReactElement {
  const anyBusy = props.resume.isPending || props.ingest.isPending || props.cleanup.isPending;
  return (
    <>
      {props.canOperate && (
        <Flex gap="small" wrap>
          <Button
            type="primary"
            loading={props.resume.isPending}
            disabled={anyBusy}
            onClick={() => {
              props.resume.mutate();
            }}
          >
            原地续跑
          </Button>
          {props.hasPending && (
            <Button
              loading={props.ingest.isPending}
              disabled={anyBusy}
              onClick={() => {
                props.ingest.mutate({ items: [], target_dir: null });
              }}
            >
              {props.isSinglePackage ? "整包登记为新数据集" : "入库全部未入库项"}
            </Button>
          )}
          <Popconfirm
            title="确认清理该次运行的暂存目录？清理后未入库产物将被删除。"
            okText="确认清理"
            cancelText="取消"
            onConfirm={() => {
              props.cleanup.mutate();
            }}
          >
            <Button danger loading={props.cleanup.isPending} disabled={anyBusy}>
              清理暂存
            </Button>
          </Popconfirm>
        </Flex>
      )}
      {props.resume.isError && <DiagnosticCard failure={toFailureView(props.resume.error)} />}
      {props.ingest.isError && <DiagnosticCard failure={toFailureView(props.ingest.error)} />}
      {props.cleanup.isError && <DiagnosticCard failure={toFailureView(props.cleanup.error)} />}
    </>
  );
}

function StagedItemsTable(props: {
  items: ToolStagedItem[];
  nameDrafts: Record<string, string>;
  canOperate: boolean;
  busy: boolean;
  onDraftChange: (key: string, value: string) => void;
  onIngestOne: (item: ToolStagedItem, customName: string | null) => void;
}): ReactElement {
  return (
    <Table<ToolStagedItem>
      rowKey="relative_name"
      size="small"
      pagination={false}
      scroll={{ x: "max-content" }}
      dataSource={props.items}
      columns={[
        {
          title: "输出产物",
          render: (_value: unknown, item) => renderStagedLabel(item),
        },
        {
          title: "状态",
          render: (_value: unknown, item) => renderStatusTag(item.status),
        },
        {
          title: "目标数据集名 / 结果",
          render: (_value: unknown, item) => {
            if (item.status === "ingested" && item.entry_path) {
              return (
                <Space>
                  <Link to="/datasets" search={{ selected: item.entry_path }}>
                    {item.suggested_name}（{item.dataset_id}）
                  </Link>
                </Space>
              );
            }
            const current = props.nameDrafts[item.relative_name] ?? item.suggested_name;
            return (
              <Space orientation="vertical" size="small">
                <Input
                  aria-label={`数据集名 ${item.relative_name}`}
                  className="tools-name-input"
                  value={current}
                  disabled={!props.canOperate}
                  onChange={(event) => {
                    props.onDraftChange(item.relative_name, event.target.value);
                  }}
                />
                {item.error && <Typography.Text type="danger">{item.error}</Typography.Text>}
              </Space>
            );
          },
        },
        {
          title: "操作",
          render: (_value: unknown, item) =>
            item.status === "ingested" ? null : (
              <Button
                size="small"
                disabled={!props.canOperate || props.busy}
                onClick={() => {
                  const raw = (props.nameDrafts[item.relative_name] ?? item.suggested_name).trim();
                  props.onIngestOne(item, raw || null);
                }}
              >
                登记为新数据集
              </Button>
            ),
        },
      ]}
    />
  );
}

function isSinglePackageState(items: readonly ToolStagedItem[]): boolean {
  return items.length === 1 && items[0]?.relative_name === ".";
}

function renderStagedLabel(item: ToolStagedItem): ReactElement {
  const title = item.relative_name === "." ? "整包输出目录" : item.relative_name;
  const count = item.subdir_count;
  const preview = item.preview_subdirs;
  if (count <= 0) return <Typography.Text>{title}</Typography.Text>;
  const head = preview.slice(0, 6).join("、");
  const suffix = count > 6 ? "…" : "";
  return (
    <div className="tools-staged-label">
      <Typography.Text strong>{title}</Typography.Text>
      <Typography.Text type="secondary" className="tools-subdir-hint">
        含 {String(count)} 个一级子目录{head ? `：${head}${suffix}` : ""}
      </Typography.Text>
    </div>
  );
}

function renderStatusTag(status: ToolStagedItem["status"]): ReactElement {
  if (status === "ingested") return <Tag color="success">已入库</Tag>;
  if (status === "conflict") return <Tag color="warning">名称冲突</Tag>;
  if (status === "failed") return <Tag color="error">入库失败</Tag>;
  return <Tag color="default">待入库</Tag>;
}

interface ToolFailureInfo {
  readonly title: string;
  readonly summary: string | null;
  readonly nextStep: string | null;
}

function isFailedToolJob(job: Job): boolean {
  const exitCode = job.summary?.tool_exit_code ?? null;
  return (
    job.summary?.outcome === "failed" ||
    job.summary?.aborted === true ||
    (exitCode !== null && exitCode !== 0)
  );
}

function extractToolFailureInfo(job: Job): ToolFailureInfo | null {
  if (!isFailedToolJob(job)) return null;
  const firstDiag = job.diagnostics.flatMap((group) => group.samples)[0];
  const stage =
    firstDiag?.stage ??
    job.summary?.progress?.stage_name ??
    job.progress?.stage_name ??
    "运行独立工具";
  const exitCode = job.summary?.tool_exit_code ?? null;
  const exitSuffix = exitCode !== null ? ` · 退出码 ${String(exitCode)}` : "";
  return {
    title: `工具运行失败（阶段：${stage}${exitSuffix}）`,
    summary: firstDiag?.actual ?? null,
    nextStep: firstDiag?.next_step ?? null,
  };
}

async function copyCommand(text: string, setCopied: (value: boolean) => void): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
    setCopied(true);
    setTimeout(() => {
      setCopied(false);
    }, 1500);
  } catch {
    setCopied(false);
  }
}
