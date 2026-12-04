// 转换暂存只展示worker结果；删除与入库的最终许可始终由worker重新判定。
import { useState, type ReactElement } from "react";
import {
  Alert,
  Breadcrumb,
  Button,
  Card,
  Flex,
  Popconfirm,
  Space,
  Table,
  Tag,
  Typography,
} from "antd";
import { createLink, getRouteApi, Link } from "@tanstack/react-router";
import { useQuery } from "@tanstack/react-query";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import {
  deleteConversionStaging,
  getConversionStaging,
  type ConversionStaging,
} from "../api/conversionIngest";
import { JOB_POLL_INTERVAL_MS, type Job } from "../api/jobs";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { exactBytes, formatBytes } from "../datasets/formatBytes";
import { IngestConversion, type AutoIngestCompleted } from "../downloads/Ingest";
import { useAbortableMutation } from "../downloads/_useAbortableMutation";

const route = getRouteApi("/conversions");
const RouteLinkButton = createLink(Button);
type Item = ConversionStaging["items"][number];
/** 暂存列表无占用项时的空闲轮询间隔，单位毫秒；存在活跃 in_use 项时使用 JOB_POLL_INTERVAL_MS（2500ms）。 */
const IDLE_CONVERSION_STAGING_POLL_MS = 10_000;

interface AutoIngestNotice {
  conversionJobId: string;
  applyJobId: string;
  datasetQuery?: string;
}

/**
 * 展示转换暂存、检查结论和人工入库入口。
 * @returns 作业页附近的列表，含同页可展开预览和删除确认。
 * @throws Error 缺少应用客户端或路由上下文。
 * @sideEffects 查询作业投影；点击操作后才提交worker作业。
 * @timeSemantics 有占用项时每 2.5 秒轮询，空闲时降为 10 秒轮询，离页取消；大小标注为最近检查快照。
 */
export function ConversionStagingPage(): ReactElement {
  const client = useAccountClient();
  const search = route.useSearch();
  const navigate = route.useNavigate();
  const [notice, setNotice] = useState<AutoIngestNotice | null>(null);
  const result = useQuery({
    queryKey: ["conversions", "staging", search.before],
    queryFn: ({ signal }) => getConversionStaging(client, search.before, signal),
    refetchInterval: (query) =>
      query.state.data?.items.some((item) => item.in_use)
        ? JOB_POLL_INTERVAL_MS
        : IDLE_CONVERSION_STAGING_POLL_MS,
    retry: false,
  });
  return (
    <Flex vertical gap="large">
      <header className="app-page-header">
        <Breadcrumb items={[{ title: "作业" }, { title: "转换暂存" }]} />
        <Flex justify="space-between" align="center" wrap="wrap" gap="middle">
          <div>
            <Typography.Title level={2} className="app-page-title">
              转换暂存
            </Typography.Title>
            <Typography.Text type="secondary">大小与检查结果取最近一次检查快照。</Typography.Text>
          </div>
          <Space wrap>
            <RouteLinkButton to="/jobs">作业列表</RouteLinkButton>
            <RouteLinkButton to="/datasets">数据集浏览</RouteLinkButton>
            <Button
              autoInsertSpace={false}
              aria-label="刷新"
              loading={result.isFetching}
              onClick={() => {
                void result.refetch();
              }}
            >
              刷新
            </Button>
          </Space>
        </Flex>
      </header>
      {result.isError && <DiagnosticCard failure={toFailureView(result.error)} />}
      {notice && (
        <Alert
          type="success"
          showIcon
          closable={{
            onClose: () => {
              setNotice(null);
            },
          }}
          title={`转换 #${notice.conversionJobId} 已自动入库（作业 #${notice.applyJobId}）`}
          description={
            <Space size="middle">
              <Link to="/datasets" search={notice.datasetQuery ? { q: notice.datasetQuery } : {}}>
                前往数据集
              </Link>
              <Link to="/jobs/$jobId" params={{ jobId: notice.applyJobId }}>
                查看入库作业
              </Link>
            </Space>
          }
        />
      )}
      <Card>
        <Table<Item>
          rowKey="job_id"
          dataSource={result.data?.items ?? []}
          pagination={false}
          loading={result.isPending}
          scroll={{ x: "max-content" }}
          columns={[
            {
              title: "作业编号",
              render: (_, item) => (
                <Link to="/jobs/$jobId" params={{ jobId: item.job_id }}>
                  #{item.job_id}
                </Link>
              ),
            },
            { title: "输入数据集", dataIndex: "input_dataset" },
            { title: "工具", dataIndex: "tool" },
            { title: "格式", dataIndex: "output_format" },
            {
              title: "大小",
              render: (_, item) => (
                <span title={exactBytes(item.size_bytes)}>{formatBytes(item.size_bytes)}</span>
              ),
            },
            {
              title: "检查结果",
              render: (_, item) => {
                const label = item.check?.result ?? "待检查";
                return <Tag color={checkResultTagColor(label)}>{label}</Tag>;
              },
            },
            {
              title: "状态",
              dataIndex: "status",
              render: (status: Item["status"]) => (
                <Tag color={stagingStatusTagColor(status)}>{status}</Tag>
              ),
            },
            {
              title: "操作",
              render: (_, item) => (
                <Actions
                  item={item}
                  onAutoIngestSuccess={(completed) => {
                    setNotice({
                      conversionJobId: item.job_id,
                      applyJobId: completed.applyJobId,
                      datasetQuery: completed.datasetName ?? (item.input_dataset || undefined),
                    });
                  }}
                />
              ),
            },
          ]}
        />
        <Space>
          <Button
            disabled={!search.before}
            onClick={() => {
              void navigate({ search: {} });
            }}
          >
            最新
          </Button>
          <Button
            disabled={!result.data?.next_before}
            onClick={() => {
              if (result.data?.next_before)
                void navigate({ search: { before: result.data.next_before } });
            }}
          >
            更早
          </Button>
        </Space>
      </Card>
    </Flex>
  );
}

function checkResultTagColor(
  result: NonNullable<Item["check"]>["result"] | "待检查",
): "success" | "warning" | "error" | "default" {
  if (result === "通过") return "success";
  if (result === "有警告") return "warning";
  if (result === "不通过") return "error";
  return "default";
}

function stagingStatusTagColor(
  status: Item["status"],
): "success" | "processing" | "error" | "default" {
  if (status === "已入库") return "success";
  if (status === "待确认") return "processing";
  if (status === "不通过" || status === "失败") return "error";
  return "default";
}

// 删除请求绑定组件生命周期，服务端再次核对活动作业和已提交导航。
function Actions({
  item,
  onAutoIngestSuccess,
}: {
  item: Item;
  onAutoIngestSuccess: (completed: AutoIngestCompleted) => void;
}): ReactElement {
  const client = useAccountClient();
  const account = useCurrentAccount();
  const remove = useAbortableMutation<Job>((_variables, signal) =>
    deleteConversionStaging(client, item.job_id, signal),
  );
  return (
    <Space orientation="vertical">
      {(item.status === "待检查" || item.status === "待确认") && (
        <IngestConversion
          jobId={item.job_id}
          disabled={item.in_use}
          onAutoIngestSuccess={onAutoIngestSuccess}
        />
      )}
      {account.data?.role === "administrator" && (
        <Popconfirm
          title="确认删除未入库的转换暂存？"
          onConfirm={() => {
            remove.mutate();
          }}
        >
          <Button
            danger
            disabled={
              item.status === "已入库" || item.in_use || remove.isPending || remove.isSuccess
            }
          >
            删除
          </Button>
        </Popconfirm>
      )}
      {remove.isError && <DiagnosticCard failure={toFailureView(remove.error)} />}
      {remove.data && (
        <Link to="/jobs/$jobId" params={{ jobId: remove.data.job_id }}>
          查看删除作业
        </Link>
      )}
    </Space>
  );
}
