// 全局活动作业浮层卡片；复用 antd Card 和 useJob，已成功的短作业延迟自动收起，避免遮挡右侧抽屉按钮。
import { useCallback, useEffect, useState, type ReactElement, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { createLink } from "@tanstack/react-router";
import { Button, Card, Flex, Progress, Typography } from "antd";
import { useCurrentAccount } from "../accounts/runtime";
import type { Job } from "../api/jobs";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { JobCardContext, type ShowJobCard } from "./cardContext";
import { formatJobWaitReason } from "./InlineJobProgressBanner";
import { isJobTerminal, jobStatusLabel } from "./progress";
import { useJob } from "./queries";
import "./cards.css";

/** 已成功完成的作业卡片自动收起延时（毫秒）；失败/警告/取消等需人工关注的结果不自动关闭。 */
export const AUTO_CLOSE_SUCCEEDED_MS = 6_000;
/** 浮层最多同时挂载的作业卡片数量上限，防止长会话累积无界 useJob 轮询观察者。 */
export const MAX_JOB_CARDS = 8;

// Router 注入类型化链接属性，实际锚点由 antd 渲染，避免嵌套两个交互元素。
const JobDetailsLink = createLink(Typography.Link);

interface ProviderProps {
  /** 已登录路由内容；业务页面切换时保留卡片，身份变化时清空卡片。 */
  children: ReactNode;
}
interface CardEntry {
  /** 入队响应，详情首次返回前用于显示已知状态；不伪造进度。 */
  job: Job;
  /** 操作入口给出的中文名称，无单位，非空。 */
  title: string;
}

export function JobCardsProvider({ children }: ProviderProps): ReactElement {
  const queryClient = useQueryClient();
  const account = useCurrentAccount();
  const accountId = account.data?.account_id;
  const [owner, setOwner] = useState(accountId);
  const [cards, setCards] = useState<CardEntry[]>([]);
  // 身份变化仅清空卡片，不重新挂载业务页，避免触发多余身份查询或重置页面生命周期。
  if (owner !== accountId) {
    setOwner(accountId);
    setCards([]);
  }
  const show = useCallback<ShowJobCard>(
    (job, title) => {
      setCards((current) => {
        if (current.some((entry) => entry.job.job_id === job.job_id)) {
          return current;
        }
        const next = [...current, { job, title }];
        if (next.length <= MAX_JOB_CARDS) {
          return next;
        }
        // 超过 8 张上限时优先淘汰最早已进入终态的卡片，保留排队或运行中的卡片；若均未终态则淘汰最早卡片。
        const oldestTerminalIndex = current.findIndex((entry) => {
          const latest =
            queryClient.getQueryData<Job>(["jobs", "detail", entry.job.job_id]) ?? entry.job;
          return isJobTerminal(latest);
        });
        const evictIndex = oldestTerminalIndex >= 0 ? oldestTerminalIndex : 0;
        return next.filter((_, index) => index !== evictIndex);
      });
    },
    [queryClient],
  );
  const close = useCallback((jobId: string) => {
    setCards((current) => current.filter((item) => item.job.job_id !== jobId));
  }, []);
  return (
    <JobCardContext.Provider value={show}>
      {children}
      {!!cards.length && (
        <Flex className="jobs-card-stack" role="region" aria-label="已提交作业">
          {cards.map((entry) => (
            <JobCard key={entry.job.job_id} entry={entry} onClose={close} />
          ))}
        </Flex>
      )}
    </JobCardContext.Provider>
  );
}

// 每张卡片单独持有查询观察者，移除卡片即可交由 Query 回收轮询与在途读取。
function JobCard({
  entry,
  onClose,
}: {
  entry: CardEntry;
  onClose: (jobId: string) => void;
}): ReactElement {
  const query = useJob(entry.job.job_id);
  const job = query.data ?? entry.job;
  const title = `${entry.title} #${job.job_id}`;
  const reason = failureReason(job);
  const waitReason = job.state === "queued" ? formatJobWaitReason(job) : "";
  const statusText = waitReason ? `${jobStatusLabel(job)} · ${waitReason}` : jobStatusLabel(job);
  const succeeded = job.state === "completed" && job.summary?.outcome === "succeeded";
  useEffect(() => {
    if (!succeeded) return;
    const timer = setTimeout(() => {
      onClose(entry.job.job_id);
    }, AUTO_CLOSE_SUCCEEDED_MS);
    return () => {
      clearTimeout(timer);
    };
  }, [succeeded, entry.job.job_id, onClose]);
  return (
    <Card
      size="small"
      className="jobs-card"
      role="region"
      aria-label={title}
      title={<Typography.Text className="jobs-card-title">{title}</Typography.Text>}
      extra={
        <Button
          type="text"
          aria-label={`关闭作业卡片 #${job.job_id}`}
          onClick={() => {
            onClose(entry.job.job_id);
          }}
        >
          ×
        </Button>
      }
    >
      <Flex vertical gap="small">
        <Typography.Text role="status">{statusText}</Typography.Text>
        <CardProgress job={job} />
        {reason && (
          <Typography.Text type="danger" role="alert">
            {reason}
          </Typography.Text>
        )}
        {query.error && <DiagnosticCard failure={toFailureView(query.error)} />}
        <Flex justify="space-between" align="center" gap="small">
          <JobDetailsLink to="/jobs/$jobId" params={{ jobId: job.job_id }}>
            查看详情
          </JobDetailsLink>
          {succeeded && (
            <Typography.Text type="secondary" className="jobs-card-autoclose">
              即将自动收起
            </Typography.Text>
          )}
        </Flex>
      </Flex>
    </Card>
  );
}

// 总数未知只显示已处理计数，避免编造百分比；总数已知显示 done/total unit；失败进度不能因计数达到总数显示成成功。
function CardProgress({ job }: { job: Job }): ReactElement | null {
  const progress = job.progress;
  if (!progress) return null;
  const countText =
    progress.total !== null
      ? `${String(progress.done)}/${String(progress.total)} ${progress.unit}`
      : `${String(progress.done)} ${progress.unit}`;
  return (
    <Flex vertical gap="small">
      <Typography.Text type="secondary">
        {progress.stage_name}：{countText}
      </Typography.Text>
      {progress.total !== null && (
        <Progress
          aria-label="作业卡片进度"
          percent={progress.total === 0 ? 0 : Math.round((100 * progress.done) / progress.total)}
          status={job.summary?.outcome === "failed" ? "exception" : "normal"}
          size="small"
        />
      )}
    </Flex>
  );
}

// 只提取第一条错误原因；程序缺陷沿用诊断组件的安全文案，完整诊断留在详情页。
function failureReason(job: Job): string | null {
  if (job.summary?.outcome !== "failed") return null;
  const diagnostic = job.diagnostics
    .flatMap((group) => group.samples)
    .find((item) => item.level === "error");
  if (!diagnostic) return "作业失败，请查看详情中的诊断。";
  return diagnostic.category === "defect"
    ? "作业发生程序缺陷，请按作业编号查看日志。"
    : (diagnostic.actual.split(/\r?\n/)[0] ?? "作业失败，请查看详情中的诊断。");
}
