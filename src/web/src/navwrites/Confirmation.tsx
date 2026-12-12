// M1-09 确认流程：展示非阻塞并发排队提示并按用户审阅的预览编号提交，由 worker 串行写锁复核 L12。
import { useEffect, useRef, type ReactElement } from "react";
import { Link } from "@tanstack/react-router";
import { Alert, Button, Flex } from "antd";
import { useAccountClient } from "../accounts/runtime";
import type { NavigationPreview } from "../api/dataOrigin";
import { confirmNavigationWrite } from "../api/navigationWrites";
import { toFailureView } from "../api/problems";
import { isJobSucceeded } from "../jobs/InlineJobProgressBanner";
import { isJobTerminal } from "../jobs/progress";
import { useJob } from "../jobs/queries";
import { useJobAction } from "../jobs/_actions";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";

/** 确认控件的可信预览与外层在途门禁。 */
interface ConfirmationProps {
  /** 成功读取的保存预览；账号/编号变化由调用者重新挂载。 */
  preview: NavigationPreview;
  /** 外层预览刷新或表单在途时为 true。 */
  blocked?: boolean;
  /** 人工确认提交的后台写入作业成功完成后的单次回调（如自动关闭弹窗）。 */
  onCompleted?: () => void;
}

function ConfirmedWriteCompletion({
  jobId,
  onCompleted,
}: {
  readonly jobId: string;
  readonly onCompleted?: () => void;
}): ReactElement {
  const jobQuery = useJob(jobId);
  const job = jobQuery.data;
  const succeeded = Boolean(job && isJobSucceeded(job));
  const notifiedRef = useRef(false);

  useEffect(() => {
    if (!succeeded || notifiedRef.current) return;
    notifiedRef.current = true;
    onCompleted?.();
  }, [succeeded, onCompleted]);

  return (
    <>
      {jobQuery.error && <DiagnosticCard failure={toFailureView(jobQuery.error)} />}
      {job && isJobTerminal(job) && !succeeded && <JobDiagnosticCard job={job} />}
    </>
  );
}

/**
 * 明确确认修改存放路径预览并提交后台写入作业；网络波动报错后允许直接重试，写入终态成功后触发完成回调。
 */
export function NavigationConfirmation(props: ConfirmationProps): ReactElement {
  const client = useAccountClient();
  const queuedJobs = props.preview.queued_jobs;
  const action = useJobAction<string[]>(
    (ids, signal) =>
      confirmNavigationWrite({
        client,
        payload: {
          preview_job_id: props.preview.preview_job_id,
          acknowledged_queue_job_ids: ids,
        },
        signal,
      }),
    { cardTitle: "修改存放路径" },
  );
  const confirmedJobId = action.data?.job_id;
  const disabled = Boolean(props.blocked) || action.isPending || action.isSuccess;
  return (
    <Flex vertical gap="small" className="navigation-write">
      {action.error && <DiagnosticCard failure={toFailureView(action.error)} />}
      {confirmedJobId && (
        <ConfirmedWriteCompletion
          key={confirmedJobId}
          jobId={confirmedJobId}
          onCompleted={props.onCompleted}
        />
      )}
      {queuedJobs.length > 0 && (
        <Alert
          type="warning"
          showIcon
          title="当前有相关作业在队列中，提交后将按顺序排队执行"
          description={
            <Flex gap="small" wrap>
              {queuedJobs.map((item) => (
                <Link key={item.job_id} to="/jobs/$jobId" params={{ jobId: item.job_id }}>
                  作业 #{item.job_id}
                </Link>
              ))}
            </Flex>
          }
        />
      )}
      <div>
        <Button
          aria-label="确认导航写入"
          type="primary"
          loading={action.isPending}
          disabled={disabled}
          onClick={() => {
            if (!disabled) {
              action.mutate(queuedJobs.map((item) => item.job_id));
            }
          }}
        >
          确认写入
        </Button>
      </div>
    </Flex>
  );
}
