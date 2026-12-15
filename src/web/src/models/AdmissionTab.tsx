// 检查页只提交作业和读取本次产物，原文格式与检查结论由 lerobot_validator 12 项工具决定。
import { useState, type ReactElement } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { Alert, Button, Card, Flex, Input, Select, Tag, Typography } from "antd";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { readFileText } from "../api/fileViewer";
import type { Job } from "../api/jobs";
import { listValidationReports, submitValidation, type SubmitValidationInput } from "../api/models";
import { toFailureView } from "../api/problems";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { InlineJobProgressBanner } from "../jobs/InlineJobProgressBanner";
import { isJobTerminal } from "../jobs/progress";
import { useRemoteDatasetSelectOptions } from "./datasetOptions";
import { AdmissionGuide } from "./AdmissionGuide";
import { useTrackedModelJob } from "./queries";

const route = getRouteApi("/models");

/** 前端输入控件默认预填的偏差比例（0.1%），后端模型不设隐式默认值。 */
export const DEFAULT_RATE_TOL_INPUT = "0.001";

/** 解析并校验时间步长与视频帧率偏差率：须为 [0, 1) 区间内的有限非负数字。 */
function parseRateTol(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed) || parsed < 0 || parsed >= 1) return null;
  return parsed;
}

/** 仅从已完成报告原文安全提取顶层结论（pass / warn），不修改或重序列化原文。 */
function extractReportVerdict(raw: string | undefined): "pass" | "warn" | null {
  if (!raw) return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null) return null;
    const record = parsed as Record<string, unknown>;
    const verdict = record.verdict ?? record.status;
    if (verdict === "pass" || verdict === "warn") return verdict;
    return null;
  } catch {
    return null;
  }
}

export function AdmissionTab(): ReactElement {
  const { datasetId, jobId } = route.useSearch();
  const navigate = route.useNavigate();
  const client = useAccountClient();
  const datasets = useRemoteDatasetSelectOptions(datasetId ? [datasetId] : []);
  const [rateTolInput, setRateTolInput] = useState(DEFAULT_RATE_TOL_INPUT);
  const parsedRateTol = parseRateTol(rateTolInput);
  const rateTolError =
    parsedRateTol === null ? "请输入 [0, 1) 区间内的有限非负数值（例如 0.001）" : null;

  const submit = useMutation({
    mutationFn: (payload: SubmitValidationInput) =>
      submitValidation({ client, payload, signal: new AbortController().signal }),
    onSuccess: (job, payload) =>
      navigate({
        search: { tab: "admission", datasetId: payload.dataset_id, jobId: job.job_id },
        replace: true,
      }),
  });
  const tracked = useTrackedModelJob(jobId ?? null);
  const job = tracked.data;
  const busy =
    submit.isPending || Boolean(jobId && (tracked.isPending || (job && !isJobTerminal(job))));
  const error = submit.error ?? tracked.error;

  return (
    <div className="models-tab-body">
      <ValidationControlsCard
        datasetId={datasetId}
        datasets={datasets}
        rateTolInput={rateTolInput}
        rateTolError={rateTolError}
        busy={busy}
        canSubmit={Boolean(datasetId) && parsedRateTol !== null}
        onDatasetChange={(id) => {
          submit.reset();
          datasets.recordSelection([id]);
          void navigate({ search: { tab: "admission", datasetId: id }, replace: true });
        }}
        onRateTolChange={setRateTolInput}
        onSubmit={() => {
          if (datasetId && parsedRateTol !== null) {
            submit.mutate({ dataset_id: datasetId, rate_tol: parsedRateTol });
          }
        }}
      />
      <AdmissionResults
        datasetId={datasetId}
        job={job}
        busy={busy}
        submitPending={submit.isPending}
        error={error}
      />
      <AdmissionGuide />
    </div>
  );
}

function AdmissionResults({
  datasetId,
  job,
  busy,
  submitPending,
  error,
}: {
  readonly datasetId: string | undefined;
  readonly job: Job | undefined;
  readonly busy: boolean;
  readonly submitPending: boolean;
  readonly error: Error | null;
}): ReactElement {
  const showFailedFallback = job?.summary?.outcome === "failed" && job.diagnostics.length === 0;
  return (
    <>
      {error && <DiagnosticCard failure={toFailureView(error)} />}
      {job && <InlineJobProgressBanner job={job} labelPrefix="数据集检查" />}
      {busy && <RunningStatusCard job={job} />}
      {job && job.diagnostics.length > 0 && <JobDiagnosticCard job={job} />}
      {showFailedFallback && (
        <Alert
          type="error"
          showIcon
          title="数据集检查因异常终止"
          description="未收到结构化诊断详情，请点击上方「查看作业详情」查阅完整执行日志。"
        />
      )}
      {datasetId && job?.state === "completed" && !submitPending && (
        <Reports key={job.job_id} datasetId={datasetId} jobId={job.job_id} />
      )}
    </>
  );
}

interface ValidationControlsProps {
  readonly datasetId: string | undefined;
  readonly datasets: ReturnType<typeof useRemoteDatasetSelectOptions>;
  readonly rateTolInput: string;
  readonly rateTolError: string | null;
  readonly busy: boolean;
  readonly canSubmit: boolean;
  readonly onDatasetChange: (id: string) => void;
  readonly onRateTolChange: (value: string) => void;
  readonly onSubmit: () => void;
}

/** 数据集选择、偏差容限（rate_tol）输入与检查提交控制卡。 */
function ValidationControlsCard(props: ValidationControlsProps): ReactElement {
  return (
    <Card>
      <div className="models-admission-controls">
        <div className="models-field">
          <label htmlFor="admission-dataset-select" className="models-field-label">
            目标数据集
          </label>
          <Select<string>
            id="admission-dataset-select"
            aria-label="选择数据集"
            className="models-select-wide"
            placeholder="搜索数据集名称或 ID"
            showSearch={{ filterOption: false, onSearch: props.datasets.onSearch }}
            virtual={false}
            value={props.datasetId}
            loading={props.datasets.loading}
            disabled={props.busy}
            options={props.datasets.options}
            onChange={props.onDatasetChange}
          />
        </div>

        <div className="models-field models-rate-tol-field">
          <label htmlFor="admission-rate-tol" className="models-field-label">
            时间步长与视频帧率偏差率（rate_tol）
          </label>
          <div className="models-rate-tol-row">
            <Input
              id="admission-rate-tol"
              aria-label="时间步长与视频帧率偏差率（rate_tol）"
              className="models-rate-tol-input"
              value={props.rateTolInput}
              disabled={props.busy}
              status={props.rateTolError ? "error" : undefined}
              placeholder="例如 0.001"
              onChange={(event) => {
                props.onRateTolChange(event.target.value);
              }}
            />
            <Typography.Text type="secondary" className="models-sub-caption">
              视频帧率及相邻帧时间步长相对 1/fps 的允许偏差比例；默认 0.001（即 0.1%），用于兼容
              29.97 与 30000/1001 等浮点差异。
            </Typography.Text>
          </div>
          {props.rateTolError && (
            <Typography.Text type="danger" role="alert" className="models-sub-caption">
              {props.rateTolError}
            </Typography.Text>
          )}
        </div>

        <div className="models-admission-submit">
          <Button
            type="primary"
            disabled={!props.canSubmit}
            loading={props.busy}
            onClick={props.onSubmit}
          >
            开始检查
          </Button>
        </div>
      </div>
    </Card>
  );
}

/** 运行中（非终态）在结果区清晰呈现 incomplete（正在执行）状态，不依赖提前落盘的 report.json。 */
function RunningStatusCard({ job }: { job: Job | undefined }): ReactElement {
  const title =
    job?.state === "queued"
      ? "检查任务排队中，尚未开始执行"
      : job?.state === "cancelling"
        ? "正在取消检查任务"
        : "正在执行 LeRobot 12 项全量校验";
  return (
    <Card className="models-validation-pending-card">
      <Flex vertical gap="small" role="status" aria-live="polite">
        <Flex align="center" gap="small" wrap>
          <Tag color="processing">incomplete（正在执行）</Tag>
          <Typography.Text strong>{title}</Typography.Text>
        </Flex>
        <Typography.Text type="secondary">
          工具完成 12 项校验并原子落盘前不会提前向数据集目录写入
          report.json；完成后将按原样读取并展示 pass / warn 报告。
        </Typography.Text>
        {job?.progress && (
          <Typography.Text type="secondary" className="models-mono">
            当前进度：{String(job.progress.done)} / {String(job.progress.total ?? "?")}{" "}
            {job.progress.unit}
          </Typography.Text>
        )}
      </Flex>
    </Card>
  );
}

/** 多子集默认显示第一份，按路径切换时只加载所选原文。 */
function Reports({ datasetId, jobId }: { datasetId: string; jobId: string }): ReactElement | null {
  const client = useAccountClient();
  const account = useCurrentAccount();
  const [selected, setSelected] = useState<string>();
  const key = ["models", account.data?.account_id, "validation", datasetId, jobId];
  const reports = useQuery({
    queryKey: key,
    queryFn: ({ signal }) =>
      listValidationReports({
        client,
        payload: { dataset_id: datasetId, job_id: jobId },
        signal,
      }),
  });
  const location = selected ?? reports.data?.[0] ?? "";
  const file = useQuery({
    queryKey: [...key, location],
    enabled: Boolean(location),
    queryFn: ({ signal }) => {
      const split = location.indexOf("/");
      return readFileText({
        client,
        signal,
        payload: { datasetId, linkName: location.slice(0, split), path: location.slice(split + 1) },
      });
    },
  });
  const error = reports.error ?? file.error;
  if (error) return <DiagnosticCard failure={toFailureView(error)} />;
  if (reports.isPending) {
    return (
      <Card>
        <Typography.Text type="secondary">正在读取本次报告列表…</Typography.Text>
      </Card>
    );
  }
  if (!location) return null;
  const verdict = extractReportVerdict(file.data);
  return (
    <Card>
      <div className="models-stack">
        <Flex align="center" justify="space-between" gap="small" wrap>
          {reports.data && reports.data.length > 1 ? (
            <Select
              aria-label="报告路径"
              value={location}
              onChange={setSelected}
              options={reports.data.map((path) => ({ value: path, label: path }))}
            />
          ) : (
            <Typography.Text strong>{location}</Typography.Text>
          )}
          {verdict === "pass" && <Tag color="success">pass（通过）</Tag>}
          {verdict === "warn" && <Tag color="warning">warn（存在告警）</Tag>}
        </Flex>
        <pre className="models-validation-report">
          {file.isPending ? "正在读取报告…" : file.data}
        </pre>
      </div>
    </Card>
  );
}
