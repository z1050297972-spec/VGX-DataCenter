// 直接通过同步接口展示下载暂存目录；占用状态由后端实时计算，删除前仍重新核对占用。
import { useEffect, useRef, useState, type ReactElement } from "react";
import { Alert, Button, Modal, Space, Table, Typography } from "antd";
import { Link } from "@tanstack/react-router";
import { useQuery } from "@tanstack/react-query";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { listStagingLive, submitStagingDelete, type DownloadStaging } from "../api/downloads";
import { JOB_GC_TIME_MS, JOB_STALE_TIME_MS } from "../api/jobs";
import { toFailureView, type RequestFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { exactBytes, formatBytes } from "../datasets/formatBytes";
import { formatDateTime } from "../time";

/**
 * 直接读取并展示下载暂存区实时列表，点击刷新立即重查。
 * @returns 刷新操作与暂存目录表格。
 * @throws Error 缺少页面客户端或路由提供器。
 * @sideEffects 发只读 GET 请求读取实时暂存列表，不走异步扫描作业队列。
 * @timeSemantics 进入页面自动加载，点击刷新立即重查，离页取消未完成请求。
 */
export function Staging(): ReactElement {
  const client = useAccountClient();
  const live = useQuery({
    queryKey: ["downloads", "staging", "live"],
    queryFn: ({ signal }) => listStagingLive(client, signal),
    staleTime: JOB_STALE_TIME_MS,
    gcTime: JOB_GC_TIME_MS,
    retry: false,
  });
  return (
    <section>
      <Typography.Title level={3} className="app-card-heading">
        下载暂存区
      </Typography.Title>
      <Typography.Paragraph>
        列表实时反映当前暂存目录状态；删除前后端会重新确认占用情况。
      </Typography.Paragraph>
      <Button
        className="downloads-staging-refresh"
        aria-label="刷新暂存列表"
        disabled={live.isFetching}
        loading={live.isFetching}
        onClick={() => {
          void live.refetch();
        }}
      >
        刷新暂存列表
      </Button>
      {live.isError && <DiagnosticCard failure={toFailureView(live.error)} />}
      {live.data ? (
        <StagingTable data={live.data} />
      ) : live.isError ? null : (
        <Typography.Text>正在加载暂存列表…</Typography.Text>
      )}
    </section>
  );
}

type StagingRow = DownloadStaging["items"][number];

function stagingRowKey(row: StagingRow): string {
  return JSON.stringify([row.storage_root, row.repo_type, row.repo_id, row.commit_prefix]);
}

function StagingTable({ data }: { data: DownloadStaging }): ReactElement {
  const identity = useCurrentAccount();
  const client = useAccountClient();
  const [selected, setSelected] = useState<StagingRow | null>(null);
  const [submittingKey, setSubmittingKey] = useState<string | null>(null);
  const [failure, setFailure] = useState<RequestFailureView | null>(null);
  // 按暂存行主键独立记录已提交的清理作业，避免单行提交清理后锁死整张表其它目录的删除入口。
  const [submittedByKey, setSubmittedByKey] = useState<Record<string, string>>({});
  const [latestSubmitted, setLatestSubmitted] = useState<string | null>(null);
  const busy = submittingKey !== null;
  const active = useRef<AbortController | null>(null);
  useEffect(
    () => () => {
      active.current?.abort();
    },
    [],
  );
  async function confirm(): Promise<void> {
    if (!selected || active.current) return;
    const targetKey = stagingRowKey(selected);
    const controller = new AbortController();
    active.current = controller;
    setSubmittingKey(targetKey);
    setFailure(null);
    try {
      const job = await submitStagingDelete(
        client,
        {
          storage_root: selected.storage_root,
          repo_type: selected.repo_type,
          repo_id: selected.repo_id,
          commit_prefix: selected.commit_prefix,
        },
        controller.signal,
      );
      if (!controller.signal.aborted) {
        setSubmittedByKey((previous) => ({ ...previous, [targetKey]: job.job_id }));
        setLatestSubmitted(job.job_id);
        setSelected(null);
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        setFailure(toFailureView(error));
        setSelected(null);
      }
    } finally {
      active.current = null;
      if (!controller.signal.aborted) setSubmittingKey(null);
    }
  }
  return (
    <div>
      <div>生成时间：{formatDateTime(data.created_at)}</div>
      {failure && <DiagnosticCard failure={failure} />}
      {latestSubmitted && (
        <Alert
          type="info"
          title="已提交清理作业，目录是否删除以作业结果为准。"
          description={
            <Link to="/jobs/$jobId" params={{ jobId: latestSubmitted }}>
              查看清理作业 #{latestSubmitted}
            </Link>
          }
        />
      )}
      <Table<StagingRow>
        rowKey={stagingRowKey}
        pagination={false}
        scroll={{ x: "max-content" }}
        dataSource={data.items}
        columns={[
          { title: "存储根", dataIndex: "storage_root" },
          {
            title: "类型",
            dataIndex: "repo_type",
            render: (kind: string) => (kind === "dataset" ? "数据集" : "模型"),
          },
          { title: "仓库", dataIndex: "repo_id" },
          { title: "commit", dataIndex: "commit_prefix" },
          {
            title: "大小",
            dataIndex: "size_bytes",
            render: (value: number) => <span title={exactBytes(value)}>{formatBytes(value)}</span>,
          },
          {
            title: "修改时间",
            dataIndex: "modified_at",
            render: (value: string) => formatDateTime(value),
          },
          { title: "占用", render: (_, row) => (row.in_use ? "使用中" : "未使用") },
          {
            title: "操作",
            render: (_, row) => {
              const rowKey = stagingRowKey(row);
              return (
                <Space size="small" wrap>
                  <Link to="/jobs" search={{ type_name: "download", q: row.repo_id }}>
                    关联作业
                  </Link>
                  {identity.data?.role === "administrator" && (
                    <Button
                      aria-label={`删除 ${row.repo_id}`}
                      disabled={
                        row.in_use || submittingKey === rowKey || Boolean(submittedByKey[rowKey])
                      }
                      danger
                      onClick={() => {
                        setSelected(row);
                      }}
                    >
                      删除
                    </Button>
                  )}
                </Space>
              );
            },
          },
        ]}
      />
      <Modal
        open={selected !== null}
        title="确认删除暂存目录？"
        onCancel={() => {
          if (!busy) setSelected(null);
        }}
        footer={[
          <Button
            key="cancel"
            aria-label="取消删除"
            disabled={busy}
            onClick={() => {
              setSelected(null);
            }}
          >
            取消
          </Button>,
          <Button
            key="confirm"
            aria-label="确认删除"
            danger
            type="primary"
            loading={busy}
            disabled={busy}
            onClick={() => {
              void confirm();
            }}
          >
            确认删除
          </Button>,
        ]}
      >
        <p>将提交清理作业；只删除暂存目录，无法撤销。后端会再次检查占用。</p>
        {selected && (
          <p>
            {selected.storage_root} / {selected.repo_id} @ {selected.commit_prefix}
          </p>
        )}
      </Modal>
    </div>
  );
}
