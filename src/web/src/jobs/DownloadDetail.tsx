// 下载详情只轮询 worker 已发布的快照，不能把已提交请求当作已生效参数。
import { useEffect, useRef, useState, type ReactElement } from "react";
import { Button, Card, Flex, InputNumber, Typography } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useAccountClient } from "../accounts/runtime";
import { adjustDownload, getDownloadStatus, type DownloadStatus } from "../api/downloadAdjustments";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { exactBytes, formatBytes } from "../datasets/formatBytes";
import { JOB_POLL_INTERVAL_MS } from "../api/jobs";
import type { Job } from "../api/jobs";
import { isJobTerminal } from "./progress";

const MIB = 1024 * 1024;
// 后端总限速上限为 10 GiB/s（10240 MiB/s），非零下限为 1024 B/s。
const MAX_LIMIT_MIB_PER_S = 10 * 1024;
const MIN_NONZERO_LIMIT_BYTES_PER_S = 1024;

function formatSpeed(bytesPerSec: number | null | undefined): string {
  const text = formatBytes(bytesPerSec);
  return text === "未知" ? text : `${text}/s`;
}

function exactSpeed(bytesPerSec: number | null | undefined): string | undefined {
  const exact = exactBytes(bytesPerSec);
  return exact ? `${exact}/s` : undefined;
}

function bytesToMibPerSec(bytesPerSec: number | null | undefined): number | null {
  if (typeof bytesPerSec !== "number" || !Number.isFinite(bytesPerSec)) return null;
  if (bytesPerSec <= 0) return 0;
  return Number((bytesPerSec / MIB).toFixed(bytesPerSec < 0.01 * MIB ? 4 : 2));
}

function formatLimit(bytesPerSec: number | null | undefined): string {
  const mib = bytesToMibPerSec(bytesPerSec);
  if (mib === null) return "未知";
  if (mib === 0) return "不限速（0 MiB/s）";
  return `${String(mib)} MiB/s`;
}

function parameterBytes(value: unknown): ReactElement | string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "未知";
  return <span title={exactBytes(value)}>{formatBytes(value)}</span>;
}

/**
 * 显示下载运行快照，并允许运行中提交并发和限速调整。
 * @param props - 下载详情的属性。
 * @param props.job - 作业详情；编号不转换为 JavaScript 数字。
 * @returns 速度、文件计数、实际生效值及调整表单。
 * @throws Error 缺少应用客户端提供器。
 * @sideEffects 读取快照；提交只写调参通道，不操作下载进程。
 * @timeSemantics 运行中每秒轮询；请求上限 10 秒；提交不代表已生效。
 */
export function DownloadDetail({ job }: { job: Job }): ReactElement {
  const client = useAccountClient();
  const status = useQuery({
    queryKey: ["jobs", "download-status", job.job_id],
    queryFn: ({ signal }) => getDownloadStatus(client, job.job_id, signal),
    enabled: job.started_at !== null,
    refetchInterval: isJobTerminal(job) ? false : JOB_POLL_INTERVAL_MS,
    retry: false,
  });
  if (status.isError) return <DiagnosticCard failure={toFailureView(status.error)} />;
  if (!status.data) return <Typography.Text>下载状态尚未就绪</Typography.Text>;
  const data = status.data;
  return (
    <Card title="下载详情">
      <Flex vertical gap="small">
        <div>
          当前速度：
          <span title={exactSpeed(data.speed_bytes_per_s)}>
            {formatSpeed(data.speed_bytes_per_s)}
          </span>
        </div>
        {job.progress?.unit === "字节" && (
          <div>
            已下载 / 总大小：
            <span title={exactBytes(job.progress.done)}>
              {formatBytes(job.progress.done)}
            </span> /{" "}
            {job.progress.total === null ? (
              "未知"
            ) : (
              <span title={exactBytes(job.progress.total)}>{formatBytes(job.progress.total)}</span>
            )}
          </div>
        )}
        <div>
          文件：{data.completed_files} / {data.total_files}；失败 {data.failed_files}；跳过{" "}
          {data.skipped_files}
        </div>
        <div>
          实际并发：{data.effective.max_concurrent_downloads}；实际限速：
          <span title={exactSpeed(data.effective.max_overall_download_limit_bytes_per_s)}>
            {formatLimit(data.effective.max_overall_download_limit_bytes_per_s)}
          </span>
        </div>
        {/* 这五项运行中不可调整，使用作业保存的参数；动态项始终显示 worker 确认值。 */}
        <div>
          每服务器连接数：{parameterNumber(job.parameters.max_connection_per_server)}
          ；每文件分段数：
          {parameterNumber(job.parameters.split)}；最小分段大小：
          {parameterBytes(job.parameters.min_split_size_bytes)}；重试次数：
          {parameterNumber(job.parameters.max_tries)}；重试间隔：
          {parameterNumber(job.parameters.retry_wait_s)} 秒
        </div>
        <div>{adjustmentLabel(job, data)}</div>
        {job.state === "running" && <AdjustmentForm jobId={job.job_id} data={data} />}
      </Flex>
    </Card>
  );
}

// 历史作业可能缺失参数，不把无效值伪装成默认值。
function parameterNumber(value: unknown): string {
  return typeof value === "number" && Number.isFinite(value) ? String(value) : "未知";
}

// 只有 worker 确认版本才能称为生效，终态未确认时引导查看已归档的作业诊断。
function adjustmentLabel(job: Job, data: DownloadStatus): string {
  if (data.requested_version === data.applied_version) return "已生效";
  return isJobTerminal(job) ? "调参未生效，作业已结束；原因见下方作业诊断。" : "等待生效";
}

// 写请求的取消控制器属于表单本次挂载；成功只更新状态快照，不假定 worker 已应用。
function AdjustmentForm({ jobId, data }: { jobId: string; data: DownloadStatus }): ReactElement {
  const client = useAccountClient();
  const cache = useQueryClient();
  const [concurrency, setConcurrency] = useState<number | null>(null);
  const [limitMib, setLimitMib] = useState<number | null>(null);
  const [submittedNotice, setSubmittedNotice] = useState(false);
  const active = useRef<AbortController | null>(null);
  useEffect(
    () => () => {
      active.current?.abort();
    },
    [],
  );
  const limitBytes = limitMib === null ? null : Math.round(limitMib * MIB);
  const change = useMutation({
    mutationFn: async () => {
      const controller = new AbortController();
      active.current = controller;
      try {
        return await adjustDownload(
          client,
          jobId,
          {
            max_concurrent_downloads: concurrency,
            max_overall_download_limit_bytes_per_s: limitBytes,
          },
          controller.signal,
        );
      } finally {
        active.current = null;
      }
    },
    onSuccess: (result) => {
      cache.setQueryData(["jobs", "download-status", jobId], result);
    },
    retry: false,
  });
  const invalidLimit =
    limitMib !== null &&
    (!Number.isFinite(limitMib) ||
      limitMib < 0 ||
      limitMib > MAX_LIMIT_MIB_PER_S ||
      (limitMib > 0 && (limitBytes ?? 0) < MIN_NONZERO_LIMIT_BYTES_PER_S));
  const disabled = change.isPending || (concurrency === null && limitMib === null) || invalidLimit;
  return (
    <Flex gap="middle" wrap="wrap" align="center">
      <label>
        同时下几个文件{" "}
        <InputNumber
          aria-label="同时下几个文件"
          min={1}
          max={16}
          precision={0}
          value={concurrency ?? data.requested.max_concurrent_downloads}
          onChange={(next) => {
            setSubmittedNotice(false);
            setConcurrency(next);
          }}
        />
      </label>
      <label>
        总限速（MiB/s，0 不限）{" "}
        <InputNumber
          aria-label="总限速（MiB/s）"
          min={0}
          max={MAX_LIMIT_MIB_PER_S}
          value={
            limitMib ?? bytesToMibPerSec(data.requested.max_overall_download_limit_bytes_per_s)
          }
          onChange={(next) => {
            setSubmittedNotice(false);
            setLimitMib(next);
          }}
        />
      </label>
      <Button
        aria-label="调整下载参数"
        loading={change.isPending}
        disabled={disabled}
        onClick={() => {
          change.mutate(undefined, {
            onSuccess: () => {
              // 提交成功后复位本地草稿，交回最新 data.requested 控制展示并禁用重复空提交。
              setConcurrency(null);
              setLimitMib(null);
              setSubmittedNotice(true);
            },
          });
        }}
      >
        调整下载参数
      </Button>
      {submittedNotice && <Typography.Text type="secondary">调参请求已提交</Typography.Text>}
      {change.isError && <DiagnosticCard failure={toFailureView(change.error)} />}
    </Flex>
  );
}
