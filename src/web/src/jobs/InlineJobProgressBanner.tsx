// 抽屉、弹窗与业务内嵌区域共用的作业实时状态横幅；明确区分排队等待、运行进度、取消中与真实终态结局。
import type { ReactElement } from "react";
import { createLink } from "@tanstack/react-router";
import { Alert, Button, Flex, Progress, Space, Tag, Typography } from "antd";
import type { Job } from "../api/jobs";
import { formatBytes } from "../datasets/formatBytes";
import { isJobTerminal, jobStatusLabel, useJobTiming } from "./progress";
import { useCancelJob } from "./queries";

const JobDetailsLink = createLink(Typography.Link);

/** 提取作业排队资源等待原因文案；无特定资源阻塞时返回空字符串。 */
export function formatJobWaitReason(job: Job): string {
  if (job.wait_reason === "gpu") return "等待 GPU 资源";
  if (job.wait_reason === "navigation_lock") return "等待目录写入保护锁";
  return "";
}

/** 判断终态作业是否真正成功（含带警告成功）；绝不把 failed/cancelled/interrupted 误判为成功。 */
export function isJobSucceeded(job: Job): boolean {
  return (
    job.state === "completed" &&
    (job.summary?.outcome === "succeeded" || job.summary?.outcome === "succeeded_with_warnings")
  );
}

/** 格式化秒级耗时为人类易读中文文本。 */
export function formatJobElapsedText(seconds: number | null | undefined): string | null {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) {
    return null;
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

export interface InlineJobProgressBannerProps {
  /** 最新作业记录快照。 */
  job: Job;
  /** 可选业务前缀标题（如“存储盘扫描”、“准入检测”）；不传则使用作业 display_name。 */
  labelPrefix?: string;
  /** 是否在非终态显示内联“取消任务”按钮；默认允许。 */
  allowCancel?: boolean;
  /** 终态时可选的关闭横幅回调。 */
  onClose?: () => void;
}

/**
 * 在抽屉、弹窗或标签页内联展示作业排队原因、阶段名、done/total 进度条、实时已用时间与内联取消入口。
 *
 * @sideEffects 点击“取消任务”时调用 cancelJob 并失效 ["jobs"] 缓存；不修改 URL 参数。
 * @timeSemantics 运行中复用 useJobTiming 每秒推进本地单调耗时，终态自动停止计时器。
 */
export function InlineJobProgressBanner({
  job,
  labelPrefix,
  allowCancel = true,
  onClose,
}: InlineJobProgressBannerProps): ReactElement {
  const timing = useJobTiming(job);
  const cancelMutation = useCancelJob(job.job_id);
  const terminal = isJobTerminal(job);
  const waitReason = formatJobWaitReason(job);
  const titleBase = labelPrefix ?? job.display_name;
  const elapsedText = formatJobElapsedText(timing.elapsedSeconds ?? job.elapsed_s);
  const canCancel = allowCancel && !terminal && job.state !== "cancelling";

  return (
    <Alert
      showIcon
      type={resolveAlertType(job)}
      closable={terminal && onClose ? { onClose } : false}
      title={
        <BannerHeader
          job={job}
          titleBase={titleBase}
          waitReason={waitReason}
          elapsedText={elapsedText}
          canCancel={canCancel}
          cancelling={cancelMutation.isPending}
          onCancel={() => {
            cancelMutation.mutate();
          }}
        />
      }
      description={<BannerBody job={job} terminal={terminal} waitReason={waitReason} />}
    />
  );
}

function BannerHeader(props: {
  job: Job;
  titleBase: string;
  waitReason: string;
  elapsedText: string | null;
  canCancel: boolean;
  cancelling: boolean;
  onCancel: () => void;
}): ReactElement {
  const { job, titleBase, waitReason, elapsedText, canCancel, cancelling, onCancel } = props;
  return (
    <Flex justify="space-between" align="center" wrap gap="small">
      <Space size="small" wrap>
        <Typography.Text strong>{`${titleBase} #${job.job_id}`}</Typography.Text>
        <Tag color={resolveTagColor(job)}>{jobStatusLabel(job)}</Tag>
        {job.state === "queued" && <Tag color="gold">{waitReason || "排队等待空闲槽位"}</Tag>}
        {elapsedText && job.state !== "queued" && (
          <Typography.Text type="secondary">{`耗时 ${elapsedText}`}</Typography.Text>
        )}
      </Space>
      <Space size="small">
        {canCancel && (
          <Button size="small" danger loading={cancelling} onClick={onCancel}>
            取消任务
          </Button>
        )}
        <JobDetailsLink to="/jobs/$jobId" params={{ jobId: job.job_id }}>
          查看作业详情
        </JobDetailsLink>
      </Space>
    </Flex>
  );
}

function BannerBody(props: { job: Job; terminal: boolean; waitReason: string }): ReactElement {
  const { job, terminal, waitReason } = props;
  const progress = job.progress;
  const errorLine = extractFirstErrorLine(job);
  return (
    <Flex vertical gap={4}>
      {job.state === "queued" && !progress && (
        <Typography.Text type="secondary">
          {waitReason
            ? `当前正在${waitReason}，前序任务释放后将立即开始执行。`
            : "任务已入队，等待后台 Worker 领取执行。"}
        </Typography.Text>
      )}
      {progress && (
        <Flex vertical gap={4}>
          <Flex justify="space-between" align="center" wrap gap="small">
            <Typography.Text>{progress.stage_name}</Typography.Text>
            <Typography.Text type="secondary">{formatProgressCount(progress)}</Typography.Text>
          </Flex>
          {progress.total !== null && (
            <Progress
              size="small"
              percent={
                progress.total === 0
                  ? 0
                  : Math.min(100, Math.round((100 * progress.done) / progress.total))
              }
              status={resolveProgressStatus(job, terminal)}
            />
          )}
        </Flex>
      )}
      {errorLine && (
        <Typography.Text type="danger" role="alert">
          {errorLine}
        </Typography.Text>
      )}
    </Flex>
  );
}

function resolveProgressStatus(job: Job, terminal: boolean): "exception" | "success" | "active" {
  if (job.summary?.outcome === "failed" || job.state === "interrupted") return "exception";
  if (terminal && isJobSucceeded(job)) return "success";
  return "active";
}

function formatProgressCount(progress: NonNullable<Job["progress"]>): string {
  if (progress.unit === "字节") {
    const doneBytes = formatBytes(progress.done);
    if (progress.total === null) return `已处理 ${doneBytes}`;
    return `${doneBytes} / ${formatBytes(progress.total)}`;
  }
  if (progress.total === null) {
    return `已处理 ${String(progress.done)} ${progress.unit}`;
  }
  return `${String(progress.done)} / ${String(progress.total)} ${progress.unit}`;
}

function resolveAlertType(job: Job): "info" | "success" | "warning" | "error" {
  if (!isJobTerminal(job)) {
    return job.state === "cancelling" ? "warning" : "info";
  }
  if (job.state === "cancelled") return "warning";
  if (job.state === "interrupted") return "error";
  const outcome = job.summary?.outcome;
  if (outcome === "succeeded") return "success";
  if (outcome === "succeeded_with_warnings" || outcome === "partially_succeeded") return "warning";
  return "error";
}

function resolveTagColor(job: Job): string {
  if (job.state === "queued") return "default";
  if (job.state === "running") return "processing";
  if (job.state === "cancelling" || job.state === "cancelled") return "warning";
  if (job.state === "interrupted") return "error";
  const outcome = job.summary?.outcome;
  if (outcome === "succeeded") return "success";
  if (outcome === "succeeded_with_warnings" || outcome === "partially_succeeded") return "warning";
  return "error";
}

function extractFirstErrorLine(job: Job): string | null {
  if (job.state === "interrupted") {
    return "任务执行被中断（如服务重启或异常退出），未完成全部步骤。";
  }
  if (job.summary?.outcome !== "failed") return null;
  const diagnostic = job.diagnostics
    .flatMap((group) => group.samples)
    .find((item) => item.level === "error");
  if (!diagnostic) return "任务执行失败，请点击「查看作业详情」查阅完整诊断。";
  if (diagnostic.category === "defect") {
    return "任务发生内部程序异常，请点击「查看作业详情」查阅错误编号与日志。";
  }
  return diagnostic.actual.split(/\r?\n/)[0] ?? "任务执行失败，请查阅详情诊断。";
}
