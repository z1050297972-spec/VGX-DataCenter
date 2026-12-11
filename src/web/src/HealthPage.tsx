// 平台概览工作台（/ 落地页）：顶部展示后端健康状态，主体提供常用业务模块快捷入口。
import type { ReactElement } from "react";
import { useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useRouter } from "@tanstack/react-router";
import { Breadcrumb, Button, Card, Flex, Space, Tag, Typography } from "antd";
import "./health.css";
import type { HealthClient } from "./api/client";
import { createHealthClient } from "./api/client";
import { DiagnosticCard } from "./DiagnosticCard";
import { toFailureView } from "./api/problems";
import { useHealth } from "./useHealth";
import { createErrorDetailsLoader } from "./api/errorDetails";

/** 页面输入不含物理量；依赖可注入，避免测试修改全局 fetch。 */
export interface HealthPageProps {
  /** 可选的稳定客户端；未提供时页面创建并复用默认客户端。 */
  client?: HealthClient;
}

type WorkbenchPath =
  | "/datasets"
  | "/models"
  | "/downloads"
  | "/jobs"
  | "/storage-roots"
  | "/robots"
  | "/tools"
  | "/monitoring"
  | "/scheduling";

interface WorkbenchEntry {
  to: WorkbenchPath;
  title: string;
  tag: string;
  description: string;
}

const WORKBENCH_ENTRIES: readonly WorkbenchEntry[] = [
  {
    to: "/datasets",
    title: "数据集浏览",
    tag: "核心数据",
    description: "按场景与任务浏览目录树、筛选检索、查看详情及管理导航层。",
  },
  {
    to: "/models",
    title: "模型与权重",
    tag: "模型准入",
    description: "管理模型架构准入规范、多版本 LeRobot 数据核验矩阵与 NAS 权重台账。",
  },
  {
    to: "/downloads",
    title: "开源下载",
    tag: "终端优先",
    description: "生成 rdp-dl 终端下载命令或一键在平台后台下载 Hugging Face 开源数据集与模型权重。",
  },
  {
    to: "/jobs",
    title: "作业队列",
    tag: "任务追踪",
    description: "查看下载、清洗、转换与入库作业的实时进度、日志及诊断记录。",
  },
  {
    to: "/storage-roots",
    title: "存储根",
    tag: "存储管理",
    description: "查看挂载状态、用途与访问权限，管理员可检测挂载路径并免重启热登记存储根。",
  },
  {
    to: "/robots",
    title: "机器人与预览",
    tag: "设备采集",
    description: "管理采集机器人档案、连接状态检测与实时采集预览入口。",
  },
  {
    to: "/tools",
    title: "工具库",
    tag: "工具执行",
    description: "动态扫描独立转换、清洗与验收工具清单，实时预览命令并流式查看输出。",
  },
  {
    to: "/monitoring",
    title: "网络与资源",
    tag: "状态监控",
    description: "查看磁盘容量、GPU 占用与外部镜像连通性状态。",
  },
  {
    to: "/scheduling",
    title: "并发与调度",
    tag: "队列配置",
    description: "查看后台 worker 并发上限、GPU 名额池、导航层写锁与定时任务状态。",
  },
];

export function HealthPage(props: HealthPageProps = {}): ReactElement {
  const [defaultClient] = useState(createHealthClient);
  const client = props.client ?? defaultClient;
  const queryClient = useQueryClient();
  const hasRouter = Boolean(useRouter({ warn: false }) as unknown);
  const loadDetails = useMemo(
    () => createErrorDetailsLoader(client, queryClient),
    [client, queryClient],
  );
  const health = useHealth(client);
  return (
    <section className="health-page">
      <header className="app-page-header">
        <Breadcrumb items={[{ title: "概览" }]} />
        <Flex justify="space-between" align="center" gap="small" wrap>
          <div>
            <Typography.Title level={2} className="app-page-title">
              平台概览
            </Typography.Title>
            <Typography.Text type="secondary" className="health-header-sub">
              查看服务运行状态，快速进入数据集、模型权重、工具库与运维工作台。
            </Typography.Text>
          </div>
          {hasRouter && <HeaderQuickActions />}
        </Flex>
      </header>
      {health.isError ? (
        <DiagnosticCard failure={toFailureView(health.error)} loadDetails={loadDetails} />
      ) : (
        <Card className="health-status" size="small">
          <div className="health-status-row">
            <span
              className={
                health.isSuccess
                  ? "health-status-dot health-status-ok"
                  : "health-status-dot health-status-pending"
              }
              aria-hidden="true"
            />
            <Typography.Text strong>
              {health.isSuccess ? "后端正常" : "正在检查后端…"}
            </Typography.Text>
            {health.isSuccess && (
              <Typography.Text type="secondary" className="health-status-hint">
                API 服务与作业调度接口运行正常
              </Typography.Text>
            )}
          </div>
        </Card>
      )}
      <section className="health-workbench" aria-label="快捷入口">
        <Typography.Title level={3} className="health-section-title">
          快捷入口
        </Typography.Title>
        <div className="health-shortcut-grid">
          {WORKBENCH_ENTRIES.map((entry) => (
            <WorkbenchCardLink key={entry.to} entry={entry} hasRouter={hasRouter} />
          ))}
        </div>
      </section>
    </section>
  );
}

function HeaderQuickActions(): ReactElement {
  const navigate = useNavigate();
  return (
    <Space wrap>
      <Button
        type="primary"
        onClick={() => {
          void navigate({ to: "/datasets" });
        }}
      >
        浏览数据集
      </Button>
      <Button
        onClick={() => {
          void navigate({ to: "/downloads" });
        }}
      >
        新建下载
      </Button>
      <Button
        onClick={() => {
          void navigate({ to: "/jobs" });
        }}
      >
        查看作业
      </Button>
    </Space>
  );
}

function WorkbenchCardLink({
  entry,
  hasRouter,
}: {
  entry: WorkbenchEntry;
  hasRouter: boolean;
}): ReactElement {
  const content = (
    <>
      <div className="health-shortcut-head">
        <span className="health-shortcut-title">{entry.title}</span>
        <Tag className="health-shortcut-tag">{entry.tag}</Tag>
      </div>
      <p className="health-shortcut-desc">{entry.description}</p>
      <span className="health-shortcut-action" aria-hidden="true">
        前往 →
      </span>
    </>
  );
  if (hasRouter) {
    return (
      <Link to={entry.to} className="health-shortcut-card">
        {content}
      </Link>
    );
  }
  return (
    <a href={entry.to} className="health-shortcut-card">
      {content}
    </a>
  );
}
