// M1-09 确认流程：展示非阻塞并发排队提示并按用户审阅的预览编号提交，由 worker 串行写锁复核 L12。
import type { ReactElement } from "react";
import { Link } from "@tanstack/react-router";
import { Alert, Button, Flex } from "antd";
import { useAccountClient } from "../accounts/runtime";
import type { NavigationPreview } from "../api/dataOrigin";
import { confirmNavigationWrite } from "../api/navigationWrites";
import { toFailureView } from "../api/problems";
import { useJobAction } from "../jobs/_actions";
import { DiagnosticCard } from "../DiagnosticCard";

/** 确认控件的可信预览与外层在途门禁。 */
interface ConfirmationProps {
  /** 成功读取的保存预览；账号/编号变化由调用者重新挂载。 */
  preview: NavigationPreview;
  /** 外层预览刷新或表单在途时为 true。 */
  blocked?: boolean;
}

/**
 * 明确确认改指向预览并提交后台写入作业；网络波动报错后允许直接重试。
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
    { cardTitle: "修改指向" },
  );
  const disabled = Boolean(props.blocked) || action.isPending || action.isSuccess;
  return (
    <Flex vertical gap="small" className="navigation-write">
      {action.error && <DiagnosticCard failure={toFailureView(action.error)} />}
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
