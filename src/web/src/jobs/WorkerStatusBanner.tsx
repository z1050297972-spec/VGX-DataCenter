// 全站 worker 状态横幅：离线时醒目提示，轮询遇到瞬时网络错误时显示简洁可重试的黄色 Alert。
import type { ReactElement } from "react";
import { Alert, Button } from "antd";
import { useWorkerStatus } from "./queries";
import { toFailureView } from "../api/problems";

export function WorkerStatusBanner(): ReactElement {
  const query = useWorkerStatus();
  if (query.isError) {
    const failure = toFailureView(query.error);
    const detail = failure.kind === "problem" ? failure.problem.detail : failure.message;
    return (
      <Alert
        type="warning"
        showIcon
        title="无法获取后台 worker 状态"
        description={detail}
        action={
          <Button
            size="small"
            loading={query.isFetching}
            onClick={() => {
              void query.refetch();
            }}
          >
            重试
          </Button>
        }
      />
    );
  }
  if (query.data?.online === false) {
    return (
      <Alert
        type="warning"
        showIcon
        title="worker 没在运行"
        description="后台执行进程未运行，新提交的下载、扫描、清洗与入库作业将排队等待，请在服务端启动 rdp worker。"
        action={
          <Button
            size="small"
            aria-label="重新检测"
            loading={query.isFetching}
            onClick={() => {
              void query.refetch();
            }}
          >
            重新检测
          </Button>
        }
      />
    );
  }
  return <></>;
}
