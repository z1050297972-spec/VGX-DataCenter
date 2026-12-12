import "./storage.css";
// 存储盘页面（功能 3）：成员仅见有权访问的只读清单；管理员可执行 5 项挂载路径探针、动态增删改、按盘配权与扫描忽略管理。
import { useState, type ReactElement } from "react";
import { Link } from "@tanstack/react-router";
import { Alert, Breadcrumb, Button, Card, Flex, Space, Table, Tag, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import {
  OFFLINE_REASON_LABELS,
  STORAGE_MOUNT_KIND_LABELS,
  STORAGE_PERMISSION_LABELS,
  STORAGE_USAGE_KIND_LABELS,
  type DeleteStorageRootResult,
  type StorageRoot,
  type StorageRootMutationResult,
} from "../api/storage";
import { useCurrentAccount } from "../accounts/runtime";
import { useJob } from "../jobs/queries";
import { useDismissStoragePathMigration, useStorageRoots } from "./queries";
import { DiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { formatDateTime } from "../time";
import { NasGuide } from "./NasGuide";
import { StorageProbePanel, type ProbePrefill } from "./ProbePanel";
import { RootFormModal } from "./RootFormModal";
import { DeleteRootModal } from "./DeleteRootModal";
import { RootPermissionsDrawer } from "./RootPermissionsDrawer";
import { ScanIgnoresDrawer } from "./ScanIgnoresDrawer";

// 中文文案与后端唯一映射一致，生成类型负责核对枚举覆盖完整，测试与 openapi.json 对账。
const offlineLabels: Record<NonNullable<StorageRoot["reason"]>, string> = OFFLINE_REASON_LABELS;

interface ActionNotice {
  readonly message: string;
  readonly rescanJobId?: string | null;
  readonly showDatasetSyncGuide?: boolean;
  readonly showWeightSyncGuide?: boolean;
}

interface FormModalState {
  readonly open: boolean;
  readonly sessionId: number;
  readonly mode: "create" | "edit";
  readonly root: StorageRoot | null;
  readonly prefill: ProbePrefill | null;
}

const INITIAL_FORM_STATE: FormModalState = {
  open: false,
  sessionId: 0,
  mode: "create",
  root: null,
  prefill: null,
};

function renderStatus(root: StorageRoot): ReactElement {
  const label = root.online ? "在线" : root.reason ? offlineLabels[root.reason] : "离线";
  return (
    <span className="storage-status-badge">
      <span
        className={`storage-status-dot ${root.online ? "storage-status-dot-ok" : "storage-status-dot-fail"}`}
        aria-hidden="true"
      />
      <span>{label}</span>
    </span>
  );
}

function buildMemberColumns(): ColumnsType<StorageRoot> {
  return [
    { title: "名字", dataIndex: "name" },
    { title: "路径", dataIndex: "path", className: "storage-path" },
    {
      title: "用途",
      render: (_, root) => <Tag>{STORAGE_USAGE_KIND_LABELS[root.usage_kind]}</Tag>,
    },
    {
      title: "挂载方式",
      render: (_, root) => <Tag>{STORAGE_MOUNT_KIND_LABELS[root.mount_kind]}</Tag>,
    },
    {
      title: "我的权限",
      render: (_, root) => <Tag>{STORAGE_PERMISSION_LABELS[root.effective_permission]}</Tag>,
    },
    { title: "状态", render: (_, root) => renderStatus(root) },
    {
      title: "检查时间",
      render: (_, root) => (
        <time dateTime={root.checked_at}>{formatDateTime(root.checked_at)}</time>
      ),
    },
  ];
}

function buildAdminColumns(handlers: {
  readonly onEdit: (root: StorageRoot) => void;
  readonly onPermissions: (root: StorageRoot) => void;
  readonly onIgnores: (root: StorageRoot) => void;
  readonly onDelete: (root: StorageRoot) => void;
}): ColumnsType<StorageRoot> {
  return [
    { title: "名字", dataIndex: "name", fixed: "left" },
    {
      title: "路径",
      className: "storage-path",
      render: (_, root) => (
        <div className="storage-path-cell">
          <span>{root.path}</span>
          {root.mount_point && root.mount_point !== root.path && (
            <Typography.Text type="secondary" className="storage-sub-caption">
              挂载点：{root.mount_point}
            </Typography.Text>
          )}
        </div>
      ),
    },
    {
      title: "用途",
      render: (_, root) => <Tag>{STORAGE_USAGE_KIND_LABELS[root.usage_kind]}</Tag>,
    },
    {
      title: "挂载方式",
      render: (_, root) => <Tag>{STORAGE_MOUNT_KIND_LABELS[root.mount_kind]}</Tag>,
    },
    { title: "读写属性", render: (_, root) => (root.writable ? "可写" : "只读") },
    {
      title: "默认成员权限",
      render: (_, root) => (
        <Tag>默认{STORAGE_PERMISSION_LABELS[root.default_member_permission]}</Tag>
      ),
    },
    { title: "状态", render: (_, root) => renderStatus(root) },
    {
      title: "检查时间",
      render: (_, root) => (
        <time dateTime={root.checked_at}>{formatDateTime(root.checked_at)}</time>
      ),
    },
    {
      title: "操作",
      fixed: "right",
      render: (_, root) => (
        <Space wrap size="small">
          <Button
            aria-label="编辑"
            size="small"
            onClick={() => {
              handlers.onEdit(root);
            }}
          >
            编辑
          </Button>
          <Button
            size="small"
            onClick={() => {
              handlers.onPermissions(root);
            }}
          >
            访问权限
          </Button>
          {root.usage_kind !== "model_weights" && (
            <Button
              size="small"
              onClick={() => {
                handlers.onIgnores(root);
              }}
            >
              {root.scan_ignore_count > 0
                ? `扫描忽略 (${String(root.scan_ignore_count)})`
                : "扫描忽略"}
            </Button>
          )}
          <Button
            aria-label="删除"
            size="small"
            danger
            onClick={() => {
              handlers.onDelete(root);
            }}
          >
            删除
          </Button>
        </Space>
      ),
    },
  ];
}

/** 仅在存在后台 dataset_rescan 作业号时挂载轮询，终态通过 useDatasetWriteRefresh 自动失效 ["datasets"]。 */
function StorageRescanTracker({ jobId }: { readonly jobId: string }): null {
  useJob(jobId);
  return null;
}

function StorageActionNotice({
  notice,
  onClose,
}: {
  readonly notice: ActionNotice;
  readonly onClose: () => void;
}): ReactElement {
  const hasGuide = Boolean(notice.showDatasetSyncGuide || notice.showWeightSyncGuide);
  const hasDescription = Boolean(notice.rescanJobId || hasGuide);
  return (
    <Alert
      type="success"
      showIcon
      closable={{ onClose }}
      title={notice.message}
      description={
        hasDescription ? (
          <Flex vertical gap={4}>
            {notice.rescanJobId && (
              <>
                <StorageRescanTracker key={notice.rescanJobId} jobId={notice.rescanJobId} />
                <Space wrap size="small">
                  <Typography.Text>
                    已自动提交扫描作业 #{notice.rescanJobId}（仅检查已登记的数据集）：
                  </Typography.Text>
                  <Link to="/jobs/$jobId" params={{ jobId: notice.rescanJobId }}>
                    查看重扫作业
                  </Link>
                </Space>
              </>
            )}
            {hasGuide && (
              <Space wrap size="small">
                <Typography.Text type="secondary">
                  若该存储盘磁盘上已有存量文件，请继续执行扫描入库：
                </Typography.Text>
                {notice.showDatasetSyncGuide && (
                  <Link to="/datasets" search={{ sync: true }}>
                    前往扫描存储盘入库
                  </Link>
                )}
                {notice.showWeightSyncGuide && (
                  <Link to="/models" search={{ tab: "weights" }}>
                    前往扫描模型权重入账
                  </Link>
                )}
              </Space>
            )}
          </Flex>
        ) : undefined
      }
    />
  );
}

/** 展示存储盘列表及（管理员专属）挂载路径 5 项检测、动态登记编辑解绑、按盘配权与扫描忽略管理。 */
export function StorageRootsPage(): ReactElement {
  const identity = useCurrentAccount();
  const isAdmin = identity.data?.role === "administrator";
  const query = useStorageRoots();
  const dismissMigration = useDismissStoragePathMigration();

  const [formState, setFormState] = useState<FormModalState>(INITIAL_FORM_STATE);
  const [deleteTarget, setDeleteTarget] = useState<StorageRoot | null>(null);
  const [permissionsTarget, setPermissionsTarget] = useState<StorageRoot | null>(null);
  const [ignoresTarget, setIgnoresTarget] = useState<StorageRoot | null>(null);
  const [notice, setNotice] = useState<ActionNotice | null>(null);

  function closeForm(): void {
    setFormState((prev) => ({ ...prev, open: false }));
  }

  function openForm(
    mode: "create" | "edit",
    root: StorageRoot | null,
    prefill: ProbePrefill | null,
  ): void {
    setNotice(null);
    setFormState((prev) => ({
      open: true,
      sessionId: prev.sessionId + 1,
      mode,
      root,
      prefill,
    }));
  }

  const items = query.data?.items ?? [];
  const onlineCount = items.filter((item) => item.online).length;
  const writableCount = items.filter((item) => item.writable).length;
  const pendingMigrations = isAdmin ? items.filter((item) => item.has_pending_path_migration) : [];

  const columns = isAdmin
    ? buildAdminColumns({
        onEdit: (root) => {
          openForm("edit", root, null);
        },
        onPermissions: setPermissionsTarget,
        onIgnores: setIgnoresTarget,
        onDelete: (root) => {
          setNotice(null);
          setDeleteTarget(root);
        },
      })
    : buildMemberColumns();

  function handleMutationSuccess(
    result: StorageRootMutationResult,
    action: "create" | "edit",
  ): void {
    closeForm();
    const baseText =
      action === "create"
        ? `已新增存储盘 ${result.root.name} 并即时生效。`
        : `已更新存储盘 ${result.root.name}。`;
    const downgradeText =
      result.downgraded_member_count > 0
        ? `已同步将 ${String(result.downgraded_member_count)} 名成员的读写权限降为只读。`
        : "";
    setNotice({
      message: `${baseText}${downgradeText}`,
      rescanJobId: result.rescan_job_id,
      showDatasetSyncGuide: result.root.usage_kind !== "model_weights",
      showWeightSyncGuide: result.root.usage_kind !== "dataset",
    });
  }

  function handleDeleted(result: DeleteStorageRootResult): void {
    setDeleteTarget(null);
    setNotice({
      message: `已解绑存储盘 ${result.deleted_name}（未删除磁盘任何文件，关联数据集 ${String(result.affected_dataset_count)} 个）。`,
      rescanJobId: result.rescan_job_id,
    });
  }

  return (
    <section className="storage-page">
      <header className="app-page-header">
        <Breadcrumb items={[{ title: "数据" }, { title: "存储盘" }]} />
        <Flex justify="space-between" align="center" wrap="wrap" gap="small">
          <div>
            <Typography.Title level={2} className="app-page-title">
              存储盘
            </Typography.Title>
            <Typography.Text type="secondary" className="storage-header-sub">
              统一管理本地数据盘与 NAS 共享挂载点、成员读写权限及自动扫描规则。
            </Typography.Text>
          </div>
          <Space wrap>
            {isAdmin && (
              <Button
                type="primary"
                onClick={() => {
                  openForm("create", null, null);
                }}
              >
                添加存储盘
              </Button>
            )}
            <Button
              aria-label="重新检查"
              disabled={query.isFetching}
              loading={query.isFetching}
              onClick={() => {
                void query.refetch();
              }}
            >
              重新检查
            </Button>
          </Space>
        </Flex>
      </header>

      {query.data && (
        <div className="storage-summary-grid" aria-label="存储盘概览指标">
          <div className="storage-summary-tile">
            <span className="storage-summary-label">已登记存储位置</span>
            <span className="storage-summary-value">{items.length}</span>
          </div>
          <div className="storage-summary-tile">
            <span className="storage-summary-label">挂载正常</span>
            <span
              className={`storage-summary-value ${onlineCount === items.length ? "storage-summary-value-ok" : "storage-summary-value-warn"}`}
            >
              {onlineCount} / {items.length}
            </span>
          </div>
          <div className="storage-summary-tile">
            <span className="storage-summary-label">允许写入</span>
            <span className="storage-summary-value">{writableCount}</span>
          </div>
          <div className="storage-summary-tile">
            <span className="storage-summary-label">待迁路径提醒</span>
            <span
              className={`storage-summary-value ${pendingMigrations.length > 0 ? "storage-summary-value-warn" : ""}`}
            >
              {pendingMigrations.length}
            </span>
          </div>
        </div>
      )}

      {query.error && <DiagnosticCard failure={toFailureView(query.error)} />}
      {dismissMigration.error && <DiagnosticCard failure={toFailureView(dismissMigration.error)} />}

      {notice && (
        <StorageActionNotice
          notice={notice}
          onClose={() => {
            setNotice(null);
          }}
        />
      )}

      {pendingMigrations.map((root) => (
        <Alert
          key={`migration-${root.name}`}
          type="warning"
          showIcon
          title={`存储盘 ${root.name} 存在待处理的路径迁移`}
          description={
            <Space wrap size="small">
              <span className="storage-path">
                {root.pending_migration_old_path ?? "原路径"} →{" "}
                {root.pending_migration_new_path ?? root.path}
              </span>
              <Link to="/datasets" search={{ sync: true }}>
                一键扫描批量同步
              </Link>
              <Link to="/datasets">前往修改数据集存放路径</Link>
            </Space>
          }
          action={
            <Button
              size="small"
              loading={dismissMigration.isPending && dismissMigration.variables === root.name}
              onClick={() => {
                dismissMigration.mutate(root.name, {
                  onSuccess: () => {
                    setNotice({ message: `已关闭存储盘 ${root.name} 的路径迁移提醒。` });
                  },
                });
              }}
            >
              关闭提醒
            </Button>
          }
        />
      ))}

      <Card>
        <div className="storage-table-bar">
          <Typography.Paragraph className="storage-table-note">
            此处仅核对挂载位置和设备信息。访问是否超时，请查看作业检查结果。
          </Typography.Paragraph>
          {query.isFetching && <Typography.Text role="status">正在检查</Typography.Text>}
        </div>
        <Table<StorageRoot>
          scroll={{ x: "max-content" }}
          rowKey="name"
          pagination={false}
          dataSource={query.data?.items}
          locale={{ emptyText: query.data ? "未登记存储盘" : "暂无检查结果" }}
          columns={columns}
        />
      </Card>

      {isAdmin && (
        <StorageProbePanel
          mode="standalone"
          onApplyToCreate={(prefill) => {
            openForm("create", null, prefill);
          }}
        />
      )}

      <NasGuide />

      {isAdmin && (
        <>
          <RootFormModal
            open={formState.open}
            sessionId={formState.sessionId}
            mode={formState.mode}
            root={formState.root}
            prefill={formState.prefill}
            onClose={closeForm}
            onSuccess={handleMutationSuccess}
          />
          <DeleteRootModal
            root={deleteTarget}
            onClose={() => {
              setDeleteTarget(null);
            }}
            onDeleted={handleDeleted}
          />
          <RootPermissionsDrawer
            root={permissionsTarget}
            onClose={() => {
              setPermissionsTarget(null);
            }}
          />
          <ScanIgnoresDrawer
            root={ignoresTarget}
            onClose={() => {
              setIgnoresTarget(null);
            }}
          />
        </>
      )}
    </section>
  );
}
