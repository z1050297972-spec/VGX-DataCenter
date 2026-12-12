// Tab 1 · 架构与规则：全局默认权重存储根配置、模型架构台账、补建目录与管理员 CRUD/停用恢复。
import { useState, type ReactElement } from "react";
import { Link } from "@tanstack/react-router";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Card,
  Flex,
  Input,
  Popconfirm,
  Segmented,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useCurrentAccount } from "../accounts/runtime";
import { LEROBOT_PROFILE_LABELS, type ModelArchitecture, type ModelSettings } from "../api/models";
import { canWriteToStorageRoot, type StorageRoot } from "../api/storage";
import { toFailureView } from "../api/problems";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { formatBytes } from "../datasets/formatBytes";
import { InlineJobProgressBanner } from "../jobs/InlineJobProgressBanner";
import { useStorageRoots } from "../storage/queries";
import {
  useDeleteModelArchitecture,
  useEnsureModelArchitectureDir,
  useModelArchitectures,
  useModelJobFeedback,
  useModelSettings,
  useModelTemplates,
  useReactivateModelArchitecture,
  useRetireModelArchitecture,
  useUpdateModelSettings,
} from "./queries";
import { ArchDirStatusTag, ArchStatusTag, isWritableWeightRoot } from "./badges";
import { ArchitectureFormModal } from "./ArchitectureFormModal";

interface FormModalState {
  readonly open: boolean;
  readonly sessionId: number;
  readonly mode: "create" | "edit";
  readonly arch: ModelArchitecture | null;
}

const INITIAL_MODAL: FormModalState = {
  open: false,
  sessionId: 0,
  mode: "create",
  arch: null,
};

function GlobalWeightSettingsCard({
  isAdmin,
  settings,
  storageRoots,
}: {
  readonly isAdmin: boolean;
  readonly settings: ModelSettings | undefined;
  readonly storageRoots: readonly StorageRoot[];
}): ReactElement {
  const updateSettings = useUpdateModelSettings();
  const [savedNotice, setSavedNotice] = useState<string | null>(null);
  const eligibleRoots = storageRoots.filter(isWritableWeightRoot);
  const settingsKey = `${settings?.default_storage_root_name ?? ""}|${settings?.default_base_rel_dir ?? ""}`;

  if (!isAdmin) {
    return (
      <Card size="small" title="全局默认模型权重存储配置">
        <div className="models-soft-panel">
          <div className="models-kv-strip">
            <div className="models-kv-tile">
              <span className="models-kv-label">默认权重存储根</span>
              <span className="models-kv-value">
                {settings?.default_storage_root_name ?? "未配置"}
              </span>
            </div>
            <div className="models-kv-tile">
              <span className="models-kv-label">默认基础目录</span>
              <span className="models-kv-value">{settings?.default_base_rel_dir ?? "未配置"}</span>
            </div>
          </div>
        </div>
      </Card>
    );
  }

  return (
    <AdminWeightSettingsEditor
      key={settingsKey}
      settings={settings}
      eligibleRoots={eligibleRoots}
      updateSettings={updateSettings}
      savedNotice={savedNotice}
      onSavedNotice={setSavedNotice}
    />
  );
}

function AdminWeightSettingsEditor({
  settings,
  eligibleRoots,
  updateSettings,
  savedNotice,
  onSavedNotice,
}: {
  readonly settings: ModelSettings | undefined;
  readonly eligibleRoots: readonly StorageRoot[];
  readonly updateSettings: ReturnType<typeof useUpdateModelSettings>;
  readonly savedNotice: string | null;
  readonly onSavedNotice: (notice: string | null) => void;
}): ReactElement {
  const [rootName, setRootName] = useState<string | null>(
    settings?.default_storage_root_name ?? null,
  );
  const [baseDir, setBaseDir] = useState<string>(settings?.default_base_rel_dir ?? "");

  function handleSave(): void {
    onSavedNotice(null);
    updateSettings.mutate(
      {
        default_storage_root_name: rootName,
        default_base_rel_dir: baseDir.trim() || null,
      },
      {
        onSuccess: () => {
          onSavedNotice("全局默认权重存储配置已保存。");
        },
      },
    );
  }

  return (
    <Card size="small" title="全局默认模型权重存储配置（新建架构默认继承）">
      <div className="models-stack">
        {updateSettings.error && <DiagnosticCard failure={toFailureView(updateSettings.error)} />}
        {savedNotice && <Alert type="success" showIcon title={savedNotice} />}
        <div className="models-soft-panel">
          <div className="models-inline-form">
            <div className="models-field">
              <label htmlFor="default-weight-root" className="models-field-label">
                默认权重存储根（仅列出可写的模型权重/混合根）
              </label>
              <Select<string | undefined>
                id="default-weight-root"
                aria-label="默认权重存储根"
                className="models-full-width"
                allowClear
                placeholder="选择默认权重存储根"
                value={rootName ?? undefined}
                disabled={updateSettings.isPending}
                options={eligibleRoots.map((root) => ({
                  value: root.name,
                  label: `${root.name} (${root.path})`,
                }))}
                onChange={(next) => {
                  setRootName(next ?? null);
                }}
              />
            </div>
            <div className="models-field">
              <label htmlFor="default-weight-base-dir" className="models-field-label">
                默认基础相对目录
              </label>
              <Input
                id="default-weight-base-dir"
                aria-label="默认基础相对目录"
                className="models-full-width"
                value={baseDir}
                disabled={updateSettings.isPending}
                placeholder="例如 _models 或 models"
                onChange={(event) => {
                  setBaseDir(event.target.value);
                }}
              />
            </div>
            <Button type="primary" loading={updateSettings.isPending} onClick={handleSave}>
              保存默认配置
            </Button>
          </div>
        </div>
        {eligibleRoots.length === 0 && (
          <Alert
            type="info"
            showIcon
            title="当前没有可用的模型权重存储根"
            description={
              <span>
                下拉列表仅显示用途为「模型权重」或「混合」且允许「可写」的存储根。请先
                <Link to="/storage-roots">前往「存储根」查看 NAS 接入流程并登记或调整用途</Link>。
              </span>
            }
          />
        )}
      </div>
    </Card>
  );
}

function ArchitectureJobFeedback({
  feedback,
}: {
  readonly feedback: ReturnType<typeof useModelJobFeedback>;
}): ReactElement | null {
  if (!feedback.bannerJob) return null;
  return (
    <>
      <InlineJobProgressBanner
        job={feedback.bannerJob}
        labelPrefix="架构目录补建"
        onClose={feedback.failedSettledJob ? feedback.clearJobFeedback : undefined}
      />
      {feedback.failedSettledJob && feedback.failedSettledJob.diagnostics.length > 0 && (
        <JobDiagnosticCard job={feedback.failedSettledJob} />
      )}
    </>
  );
}

function buildArchitectureColumns(params: {
  readonly isAdmin: boolean;
  readonly canEnsureDir: (arch: ModelArchitecture) => boolean;
  readonly ensureDir: ReturnType<typeof useEnsureModelArchitectureDir>;
  readonly retireMutation: ReturnType<typeof useRetireModelArchitecture>;
  readonly reactivateMutation: ReturnType<typeof useReactivateModelArchitecture>;
  readonly deleteMutation: ReturnType<typeof useDeleteModelArchitecture>;
  readonly onEnsureDir: (arch: ModelArchitecture) => void;
  readonly onEdit: (arch: ModelArchitecture) => void;
  readonly onRetire: (arch: ModelArchitecture) => void;
  readonly onReactivate: (arch: ModelArchitecture) => void;
  readonly onDelete: (arch: ModelArchitecture) => void;
}): ColumnsType<ModelArchitecture> {
  const columns: ColumnsType<ModelArchitecture> = [
    {
      title: "架构名称与标识",
      key: "name",
      render: (_, arch) => (
        <div className="models-cell-stack">
          <Space size="small" wrap>
            <Typography.Text strong>{arch.name}</Typography.Text>
            <Tag className="models-mono">{arch.slug}</Tag>
          </Space>
          {arch.description && (
            <Typography.Text type="secondary" className="models-sub-caption">
              {arch.description}
            </Typography.Text>
          )}
        </div>
      ),
    },
    {
      title: "LeRobot 兼容档位",
      key: "profile",
      render: (_, arch) => (
        <Flex vertical gap={2}>
          <Tag>{LEROBOT_PROFILE_LABELS[arch.check_spec.lerobot_profile]}</Tag>
          <span className="models-sub-caption">
            版本：{arch.check_spec.allowed_versions.join(" / ")} · L3 清单{" "}
            {String(arch.check_spec.manual_checklist.length)} 项
          </span>
        </Flex>
      ),
    },
    {
      title: "规则版本",
      key: "spec_version",
      render: (_, arch) => <Tag className="models-mono">v{String(arch.spec_version)}</Tag>,
    },
    {
      title: "绑定权重根与相对目录",
      key: "storage",
      render: (_, arch) =>
        arch.storage_root_name ? (
          <div className="models-cell-stack">
            <span className="models-mono">{arch.storage_root_name}</span>
            <Tooltip title={arch.full_weights_path ?? arch.full_base_path ?? undefined}>
              <span className="models-sub-caption models-mono">
                {arch.effective_weights_rel_dir ?? arch.base_rel_dir ?? "未配置目录"}
              </span>
            </Tooltip>
          </div>
        ) : (
          <Typography.Text type="secondary">未绑定</Typography.Text>
        ),
    },
    {
      title: "目录状态",
      key: "dir_status",
      render: (_, arch) => (
        <Space size="small" wrap>
          <ArchDirStatusTag status={arch.dir_status} />
          {params.canEnsureDir(arch) && (
            <Button
              size="small"
              loading={params.ensureDir.isPending && params.ensureDir.variables === arch.arch_id}
              onClick={() => {
                params.onEnsureDir(arch);
              }}
            >
              补建目录
            </Button>
          )}
        </Space>
      ),
    },
    {
      title: "权重汇总",
      key: "weights",
      render: (_, arch) => (
        <span className="models-mono">
          {String(arch.weight_count)} 个 / {formatBytes(arch.total_weight_size_bytes)}
        </span>
      ),
    },
    {
      title: "状态",
      key: "status",
      render: (_, arch) => <ArchStatusTag status={arch.status} />,
    },
  ];

  if (params.isAdmin) {
    columns.push({
      title: "操作",
      key: "actions",
      render: (_, arch) => (
        <Space size="small" wrap>
          <Button
            aria-label="编辑"
            size="small"
            onClick={() => {
              params.onEdit(arch);
            }}
          >
            编辑
          </Button>
          {arch.status === "active" ? (
            <Popconfirm
              title={`确认停用架构「${arch.name}」？`}
              description="仅在平台台账停用，绝不会删除或移动磁盘上的任何物理目录与权重文件。"
              okText="确认停用"
              cancelText="取消"
              onConfirm={() => {
                params.onRetire(arch);
              }}
            >
              <Button
                aria-label="停用"
                size="small"
                danger
                loading={
                  params.retireMutation.isPending &&
                  params.retireMutation.variables === arch.arch_id
                }
              >
                停用
              </Button>
            </Popconfirm>
          ) : (
            <Button
              aria-label="恢复"
              size="small"
              loading={
                params.reactivateMutation.isPending &&
                params.reactivateMutation.variables === arch.arch_id
              }
              onClick={() => {
                params.onReactivate(arch);
              }}
            >
              恢复
            </Button>
          )}
          {arch.weight_count > 0 ? (
            <Tooltip title="该架构下仍有关联权重，请先到「权重仓库」编辑对应权重、改选为「独立模型（不绑定架构）」后再删除">
              <Button aria-label={`删除 ${arch.name}`} size="small" danger disabled>
                删除
              </Button>
            </Tooltip>
          ) : (
            <Popconfirm
              title={`确认删除架构「${arch.name}」？`}
              description="仅从平台移除该架构及准入核验记录，绝不会删除磁盘上的任何目录与权重文件。"
              okText="确认删除"
              cancelText="取消"
              onConfirm={() => {
                params.onDelete(arch);
              }}
            >
              <Button
                aria-label={`删除 ${arch.name}`}
                size="small"
                danger
                loading={
                  params.deleteMutation.isPending &&
                  params.deleteMutation.variables === arch.arch_id
                }
              >
                删除
              </Button>
            </Popconfirm>
          )}
        </Space>
      ),
    });
  }
  return columns;
}

type ArchStatusFilter = "active" | "retired" | "all";

function filterAndSortArchitectures(
  items: readonly ModelArchitecture[],
  statusFilter: ArchStatusFilter,
): ModelArchitecture[] {
  if (statusFilter === "active") {
    return items.filter((item) => item.status === "active");
  }
  if (statusFilter === "retired") {
    return items.filter((item) => item.status === "retired");
  }
  return [...items].sort((a, b) => {
    if (a.status === b.status) return a.arch_id - b.arch_id;
    return a.status === "active" ? -1 : 1;
  });
}

function emptyArchitectureText(statusFilter: ArchStatusFilter): string {
  if (statusFilter === "retired") return "暂无已停用架构";
  if (statusFilter === "active") return "暂无启用中的架构";
  return "暂无模型架构";
}

/** Tab 1：模型架构与准入规则管理页签。 */
export function ArchitectureTab(): ReactElement {
  const identity = useCurrentAccount();
  const isAdmin = identity.data?.role === "administrator";
  const queryClient = useQueryClient();

  const [statusFilter, setStatusFilter] = useState<ArchStatusFilter>("active");
  const [modalState, setModalState] = useState<FormModalState>(INITIAL_MODAL);
  const [notice, setNotice] = useState<string | null>(null);

  const settingsQuery = useModelSettings();
  const archQuery = useModelArchitectures(true);
  const templatesQuery = useModelTemplates(isAdmin);
  const rootsQuery = useStorageRoots();

  const ensureDir = useEnsureModelArchitectureDir();
  const retireMutation = useRetireModelArchitecture();
  const reactivateMutation = useReactivateModelArchitecture();
  const deleteMutation = useDeleteModelArchitecture();

  const jobFeedback = useModelJobFeedback((_settled, succeeded) => {
    void queryClient.invalidateQueries({ queryKey: ["models"] });
    if (succeeded) {
      setNotice("架构目录补建作业已完成，已刷新最新目录状态。");
    } else {
      setNotice(null);
    }
  });

  const storageRoots = rootsQuery.data?.items ?? [];
  const rootByName = new Map(storageRoots.map((root) => [root.name, root]));
  const allArchitectures = archQuery.data?.items ?? [];
  const sortedAllArchitectures = filterAndSortArchitectures(allArchitectures, "all");
  const visibleArchitectures = filterAndSortArchitectures(allArchitectures, statusFilter);
  const activeCount = allArchitectures.filter((item) => item.status === "active").length;
  const retiredCount = allArchitectures.filter((item) => item.status === "retired").length;
  const countLoaded = archQuery.data !== undefined;

  function canEnsureDir(arch: ModelArchitecture): boolean {
    if (!arch.storage_root_name || !arch.base_rel_dir) return false;
    if (isAdmin) return true;
    const root = rootByName.get(arch.storage_root_name);
    return root ? canWriteToStorageRoot(root) : false;
  }

  function openModal(mode: "create" | "edit", arch: ModelArchitecture | null): void {
    setNotice(null);
    setModalState((prev) => ({
      open: true,
      sessionId: prev.sessionId + 1,
      mode,
      arch,
    }));
  }

  const columns = buildArchitectureColumns({
    isAdmin,
    canEnsureDir,
    ensureDir,
    retireMutation,
    reactivateMutation,
    deleteMutation,
    onEnsureDir: (arch) => {
      setNotice(null);
      ensureDir.mutate(arch.arch_id, {
        onSuccess: (job) => {
          jobFeedback.trackSubmittedJob(job);
          setNotice(`已提交「${arch.name}」物理目录补建作业（#${job.job_id}）。`);
        },
      });
    },
    onEdit: (arch) => {
      openModal("edit", arch);
    },
    onRetire: (arch) => {
      setNotice(null);
      retireMutation.mutate(arch.arch_id, {
        onSuccess: () => {
          setNotice(`已停用架构「${arch.name}」（未删除任何磁盘文件）。`);
        },
      });
    },
    onReactivate: (arch) => {
      setNotice(null);
      reactivateMutation.mutate(arch.arch_id, {
        onSuccess: () => {
          setNotice(`已恢复启用架构「${arch.name}」。`);
        },
      });
    },
    onDelete: (arch) => {
      setNotice(null);
      deleteMutation.mutate(arch.arch_id, {
        onSuccess: () => {
          setNotice(`已删除架构「${arch.name}」（磁盘物理目录与权重文件未受任何影响）。`);
        },
      });
    },
  });

  const actionError =
    ensureDir.error ?? retireMutation.error ?? reactivateMutation.error ?? deleteMutation.error;

  return (
    <div className="models-tab-body">
      <Alert
        type="info"
        showIcon
        title="这里只登记「机器人训练准入架构」，通用模型请直接放进「权重仓库」"
        description={
          <span>
            「架构与规则」专用于需要对数据集做兼容性检查、进入「数据准入矩阵」的机器人策略架构（例如
            LingBot-VLA、Pi0、ACT 等）。像 <strong>Qwen、FLUX、SAM</strong>{" "}
            这类通用多模态基座、图像生成或分割组件模型不属于数据准入架构，无需在此新建架构，请直接切到{" "}
            <Link to="/models" search={{ tab: "weights" }}>
              「权重仓库」
            </Link>{" "}
            按「独立模型（不绑定架构）」登记即可。
          </span>
        }
      />
      {settingsQuery.error && <DiagnosticCard failure={toFailureView(settingsQuery.error)} />}
      <GlobalWeightSettingsCard
        isAdmin={isAdmin}
        settings={settingsQuery.data}
        storageRoots={storageRoots}
      />

      {notice && <Alert type="success" showIcon title={notice} />}
      <ArchitectureJobFeedback feedback={jobFeedback} />
      {actionError && <DiagnosticCard failure={toFailureView(actionError)} />}
      {archQuery.error && <DiagnosticCard failure={toFailureView(archQuery.error)} />}

      <Card
        title="模型架构与准入规则列表"
        extra={
          <Flex align="center" gap="middle" wrap>
            <Segmented<ArchStatusFilter>
              aria-label="按架构状态筛选"
              name="arch-status-filter"
              value={statusFilter}
              onChange={setStatusFilter}
              options={[
                {
                  value: "active",
                  label: countLoaded ? `启用中 (${String(activeCount)})` : "启用中",
                },
                {
                  value: "retired",
                  label: countLoaded ? `已停用 (${String(retiredCount)})` : "已停用",
                },
                {
                  value: "all",
                  label: countLoaded ? `全部 (${String(allArchitectures.length)})` : "全部",
                },
              ]}
            />
            <Button
              loading={archQuery.isFetching}
              onClick={() => {
                void archQuery.refetch();
              }}
            >
              刷新
            </Button>
            {isAdmin && (
              <Button
                type="primary"
                onClick={() => {
                  openModal("create", null);
                }}
              >
                新建架构
              </Button>
            )}
          </Flex>
        }
      >
        <Table<ModelArchitecture>
          rowKey="arch_id"
          loading={archQuery.isPending}
          dataSource={visibleArchitectures}
          columns={columns}
          pagination={false}
          locale={{ emptyText: emptyArchitectureText(statusFilter) }}
          scroll={{ x: "max-content" }}
        />
      </Card>

      {isAdmin && (
        <ArchitectureFormModal
          open={modalState.open}
          sessionId={modalState.sessionId}
          mode={modalState.mode}
          architecture={modalState.arch}
          architectures={sortedAllArchitectures}
          templates={templatesQuery.data?.items ?? []}
          settings={settingsQuery.data}
          storageRoots={storageRoots}
          onClose={() => {
            setModalState((prev) => ({ ...prev, open: false }));
          }}
          onSuccess={(arch, action) => {
            setModalState((prev) => ({ ...prev, open: false }));
            setNotice(
              action === "create"
                ? `已创建模型架构「${arch.name}」（slug: ${arch.slug}）。`
                : `已更新模型架构「${arch.name}」（当前规则版本 v${String(arch.spec_version)}）。`,
            );
          }}
        />
      )}
    </div>
  );
}
