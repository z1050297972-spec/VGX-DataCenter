// 添加与编辑存储盘弹窗（管理员专属）：内嵌 5 项探针、编辑前实时影响评估与高危输入根名二次确认。
import { useState, type ReactElement } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Checkbox,
  Collapse,
  Flex,
  Input,
  Modal,
  Radio,
  Select,
  Space,
  Switch,
  Tag,
  Typography,
} from "antd";
import { listAccounts } from "../api/accounts";
import { useAccountClient } from "../accounts/runtime";
import {
  STORAGE_PERMISSION_LABELS,
  STORAGE_USAGE_KIND_LABELS,
  type HostMount,
  type StoragePermission,
  type StorageProbeResult,
  type StorageRoot,
  type StorageRootImpact,
  type StorageRootMutationResult,
  type StorageUsageKind,
} from "../api/storage";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { StorageProbePanel, type ProbePrefill } from "./ProbePanel";
import { useCreateStorageRoot, useStorageRootImpact, useUpdateStorageRoot } from "./queries";

const ROOT_NAME_PATTERN = /^[a-z][a-z0-9_]{0,63}$/u;

type MountKindChoice = "ext4" | "nfs" | "local";

interface MountIdentityDraft {
  readonly mountKind: MountKindChoice;
  readonly mountPoint: string;
  readonly uuid: string;
  readonly nfsExport: string;
}

export interface RootFormModalProps {
  readonly open: boolean;
  /** 每次打开弹窗递增的会话号，避免关闭动画未结束即重开同一根时复用旧表单与旧影响评估状态。 */
  readonly sessionId: number;
  readonly mode: "create" | "edit";
  readonly root: StorageRoot | null;
  readonly prefill: ProbePrefill | null;
  readonly onClose: () => void;
  readonly onSuccess: (result: StorageRootMutationResult, action: "create" | "edit") => void;
}

function defaultMountIdentity(
  mode: "create" | "edit",
  root: StorageRoot | null,
  prefill: ProbePrefill | null,
): MountIdentityDraft {
  if (mode === "create" && prefill) {
    return {
      mountKind: prefill.mountKind,
      mountPoint: prefill.mountPoint ?? "",
      uuid: prefill.uuid ?? "",
      nfsExport: prefill.nfsExport ?? "",
    };
  }
  if (mode === "edit" && root) {
    return {
      mountKind: root.mount_kind,
      mountPoint: root.mount_point ?? "",
      uuid: "",
      nfsExport: "",
    };
  }
  return { mountKind: "ext4", mountPoint: "", uuid: "", nfsExport: "" };
}

function permissionOptions(writable: boolean) {
  return (["none", "read", "read_write"] as const).map((value) => ({
    value,
    label: STORAGE_PERMISSION_LABELS[value],
    disabled: value === "read_write" && !writable,
  }));
}

function usageOptions() {
  return (["dataset", "model_weights", "mixed"] as const).map((value) => ({
    value,
    label: STORAGE_USAGE_KIND_LABELS[value],
  }));
}

/** 根据挂载身份类型规范化 uuid / nfs_export / mount_point 字段，保证两者互斥。 */
function normalizeMountPayload(identity: MountIdentityDraft): {
  mount_point: string | null;
  uuid: string | null;
  nfs_export: string | null;
} {
  const mountPoint = identity.mountPoint.trim() || null;
  if (identity.mountKind === "ext4") {
    return { mount_point: mountPoint, uuid: identity.uuid.trim() || null, nfs_export: null };
  }
  if (identity.mountKind === "nfs") {
    return { mount_point: mountPoint, uuid: null, nfs_export: identity.nfsExport.trim() || null };
  }
  return { mount_point: null, uuid: null, nfs_export: null };
}

/** 展示编辑存储盘前的实时影响评估与硬阻断原因。 */
function EditImpactSection({
  impact,
  pathChanged,
  writableToReadonly,
  usageKind,
}: {
  readonly impact: StorageRootImpact;
  readonly pathChanged: boolean;
  readonly writableToReadonly: boolean;
  readonly usageKind: StorageUsageKind;
}): ReactElement {
  const hasActiveJobs = impact.active_jobs.length > 0;
  const hasModelRefs = impact.model_architectures.length > 0 || impact.model_weights.length > 0;
  const blockModelUsage = usageKind === "dataset" && hasModelRefs;
  return (
    <div className="storage-impact-box">
      <Typography.Text strong>编辑前实时影响评估</Typography.Text>
      <Space wrap size="small">
        <Tag>受影响数据集：{impact.affected_dataset_count}</Tag>
        <Tag>引用模型架构：{impact.model_architectures.length}</Tag>
        <Tag>引用模型权重：{impact.model_weights.length}</Tag>
        <Tag>可写权限成员：{impact.write_member_count}</Tag>
        <Tag>扫描忽略项：{impact.scan_ignore_count}</Tag>
      </Space>

      {hasActiveJobs && (
        <Alert
          type="error"
          showIcon
          title="存在活跃占用作业，暂不可修改路径、用途或降为只读"
          description={impact.active_jobs
            .map((job) => `#${job.job_id}（${job.job_type} · ${job.status}）`)
            .join("；")}
        />
      )}

      {blockModelUsage && (
        <Alert
          type="error"
          showIcon
          title="存在模型架构或权重引用，不能将用途改为仅数据集"
          description={`引用架构：${impact.model_architectures.map((a) => `${a.name} (${a.slug})`).join("、") || "无"}；引用权重：${String(impact.model_weights.length)} 个`}
        />
      )}

      {!blockModelUsage && hasModelRefs && (pathChanged || writableToReadonly) && (
        <Alert
          type="warning"
          showIcon
          title="以下模型架构/权重正在引用此存储盘"
          description={`架构：${impact.model_architectures.map((a) => `${a.name} (${a.slug})`).join("、") || "无"}；权重数：${String(impact.model_weights.length)}`}
        />
      )}

      {writableToReadonly && impact.write_member_count > 0 && (
        <Alert
          type="warning"
          showIcon
          title={`将可写改为只读后，${String(impact.write_member_count)} 名普通成员的读写权限将同步降级为只读`}
        />
      )}

      {pathChanged && impact.affected_dataset_count > 0 && (
        <Alert
          type="info"
          showIcon
          title={`修改路径后将记录路径迁移提醒，涉及 ${String(impact.affected_dataset_count)} 个数据集需在数据集页核对修改存放路径`}
        />
      )}
    </div>
  );
}

/** 新建存储盘弹窗内可选折叠的成员初始权限覆盖区块。 */
function InitialMemberOverrides({
  writable,
  defaultPermission,
  overrides,
  onOverrideChange,
}: {
  readonly writable: boolean;
  readonly defaultPermission: StoragePermission;
  readonly overrides: Record<string, StoragePermission>;
  readonly onOverrideChange: (accountId: string, permission: StoragePermission) => void;
}): ReactElement {
  const client = useAccountClient();
  const [expanded, setExpanded] = useState(false);
  const accountsQuery = useInfiniteQuery({
    queryKey: ["accounts", "storage-root-create-members"],
    enabled: expanded,
    initialPageParam: "0",
    queryFn: ({ pageParam, signal }) =>
      listAccounts({ client, signal, payload: undefined, afterId: pageParam }),
    getNextPageParam: (lastPage) => lastPage.next_after_id ?? undefined,
    staleTime: 0,
    gcTime: 0,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const members = (accountsQuery.data?.pages.flatMap((page) => page.items) ?? []).filter(
    (item) => item.role === "member",
  );
  return (
    <Collapse
      onChange={(keys) => {
        setExpanded(Array.isArray(keys) ? keys.length > 0 : Boolean(keys));
      }}
      items={[
        {
          key: "member-overrides",
          label: "成员初始权限覆盖（可选，未设置成员沿用默认权限）",
          children: (
            <div className="storage-member-overrides">
              {accountsQuery.error && (
                <DiagnosticCard failure={toFailureView(accountsQuery.error)} />
              )}
              {accountsQuery.isFetching && !accountsQuery.isFetchingNextPage && (
                <Typography.Text>正在加载成员列表…</Typography.Text>
              )}
              {!accountsQuery.isFetching &&
                members.length === 0 &&
                !accountsQuery.error &&
                !accountsQuery.hasNextPage && (
                  <Typography.Text type="secondary">当前暂无普通成员账号。</Typography.Text>
                )}
              {members.map((member) => {
                const rawPerm = overrides[member.account_id] ?? defaultPermission;
                const currentPerm: StoragePermission =
                  !writable && rawPerm === "read_write" ? "read" : rawPerm;
                return (
                  <Flex
                    key={member.account_id}
                    justify="space-between"
                    align="center"
                    gap="small"
                    wrap="wrap"
                    className="storage-perm-row"
                  >
                    <div>
                      <Typography.Text strong>{member.display_name}</Typography.Text>{" "}
                      <Typography.Text type="secondary">({member.login_name})</Typography.Text>
                    </div>
                    <Select<StoragePermission>
                      aria-label={`成员 ${member.display_name} 初始权限`}
                      className="storage-perm-select"
                      value={currentPerm}
                      options={permissionOptions(writable)}
                      onChange={(value) => {
                        onOverrideChange(member.account_id, value);
                      }}
                    />
                  </Flex>
                );
              })}
              {accountsQuery.hasNextPage && (
                <Flex justify="center">
                  <Button
                    size="small"
                    loading={accountsQuery.isFetchingNextPage}
                    onClick={() => {
                      void accountsQuery.fetchNextPage();
                    }}
                  >
                    加载更多成员
                  </Button>
                </Flex>
              )}
            </div>
          ),
        },
      ]}
    />
  );
}

interface EditRiskSummary {
  readonly pathChanged: boolean;
  readonly writableToReadonly: boolean;
  readonly isHighRisk: boolean;
  readonly blockedByActiveJobs: boolean;
  readonly blockedByModelUsage: boolean;
}

function evaluateEditRisk(params: {
  readonly root: StorageRoot | null;
  readonly impact: StorageRootImpact | undefined;
  readonly trimmedPath: string;
  readonly writable: boolean;
  readonly usageKind: StorageUsageKind;
}): EditRiskSummary {
  const { root, impact, trimmedPath, writable, usageKind } = params;
  if (!root) {
    return {
      pathChanged: false,
      writableToReadonly: false,
      isHighRisk: false,
      blockedByActiveJobs: false,
      blockedByModelUsage: false,
    };
  }
  const pathChanged = trimmedPath !== root.path;
  const writableToReadonly = root.writable && !writable;
  const readonlyToWritable = !root.writable && writable;
  const usageChanged = usageKind !== root.usage_kind;
  const hasActiveJobs = (impact?.active_jobs.length ?? 0) > 0;
  const hasModelRefs =
    (impact?.model_architectures.length ?? 0) > 0 || (impact?.model_weights.length ?? 0) > 0;
  return {
    pathChanged,
    writableToReadonly,
    isHighRisk: pathChanged || readonlyToWritable || usageChanged,
    blockedByActiveJobs: hasActiveJobs && (pathChanged || writableToReadonly || usageChanged),
    blockedByModelUsage: usageKind === "dataset" && hasModelRefs,
  };
}

function validateRootFields(params: {
  readonly isEdit: boolean;
  readonly name: string;
  readonly trimmedPath: string;
  readonly mount: MountIdentityDraft;
  readonly needsLocalAck: boolean;
  readonly localDirAck: boolean;
}): string | null {
  if (!params.isEdit && !ROOT_NAME_PATTERN.test(params.name.trim())) {
    return "存储盘名称须以小写字母开头，仅含小写字母、数字和下划线（长度 1-64）。";
  }
  if (!params.trimmedPath.startsWith("/")) {
    return "路径必须填写以 / 开头的绝对路径。";
  }
  if (params.mount.mountKind === "ext4" && !params.mount.uuid.trim()) {
    return "ext4 挂载方式需填写或通过路径检测获取磁盘 UUID。";
  }
  if (params.mount.mountKind === "nfs" && !params.mount.nfsExport.trim()) {
    return "NFS 挂载方式需填写或通过路径检测获取导出路径（如 server:/export）。";
  }
  if (params.needsLocalAck && !params.localDirAck) {
    return "使用系统盘本地目录前，请先勾选风险知情确认。";
  }
  return null;
}

function MountIdentityFields({
  mount,
  onChange,
  needsLocalAck,
  localDirAck,
  onLocalDirAckChange,
}: {
  readonly mount: MountIdentityDraft;
  readonly onChange: (next: MountIdentityDraft) => void;
  readonly needsLocalAck: boolean;
  readonly localDirAck: boolean;
  readonly onLocalDirAckChange: (checked: boolean) => void;
}): ReactElement {
  return (
    <>
      <div className="storage-field">
        <Typography.Text strong>挂载身份绑定</Typography.Text>
        <Radio.Group
          aria-label="挂载身份类型"
          value={mount.mountKind}
          onChange={(event) => {
            onChange({ ...mount, mountKind: event.target.value as MountKindChoice });
          }}
          options={[
            { value: "ext4", label: "外挂 ext4（UUID）" },
            { value: "nfs", label: "NFS 共享（nfs_export）" },
            { value: "local", label: "系统盘本地目录（无外挂防写爆）" },
          ]}
        />
      </div>

      {mount.mountKind !== "local" && (
        <div className="storage-form-grid">
          <div className="storage-field">
            <Typography.Text strong>挂载点（mount_point，可空）</Typography.Text>
            <Input
              aria-label="挂载点"
              placeholder="独立挂载点或最深祖先挂载点，例如 /mnt/nas"
              value={mount.mountPoint}
              onChange={(event) => {
                onChange({ ...mount, mountPoint: event.target.value });
              }}
            />
          </div>
          {mount.mountKind === "ext4" ? (
            <div className="storage-field">
              <Typography.Text strong>磁盘 UUID</Typography.Text>
              <Input
                aria-label="磁盘 UUID"
                placeholder="可由上方检测结果自动填入"
                value={mount.uuid}
                onChange={(event) => {
                  onChange({ ...mount, uuid: event.target.value });
                }}
              />
            </div>
          ) : (
            <div className="storage-field">
              <Typography.Text strong>NFS 导出来源（nfs_export）</Typography.Text>
              <Input
                aria-label="NFS 导出来源"
                placeholder="例如 192.168.0.247:/volume1/rdp-dataset"
                value={mount.nfsExport}
                onChange={(event) => {
                  onChange({ ...mount, nfsExport: event.target.value });
                }}
              />
            </div>
          )}
        </div>
      )}

      {needsLocalAck && (
        <Alert
          type="warning"
          showIcon
          title="系统盘本地目录无外挂防写爆保护"
          description={
            <Checkbox
              checked={localDirAck}
              onChange={(event) => {
                onLocalDirAckChange(event.target.checked);
              }}
            >
              我已知晓系统盘本地目录缺少外挂盘防写爆保护，确认继续提交
            </Checkbox>
          }
        />
      )}
    </>
  );
}

function HighRiskConfirmBox({
  rootName,
  value,
  onChange,
}: {
  readonly rootName: string;
  readonly value: string;
  readonly onChange: (next: string) => void;
}): ReactElement {
  return (
    <Alert
      type="warning"
      showIcon
      title="高危变更二次确认"
      description={
        <Space orientation="vertical" size="small" className="storage-confirm-box">
          <Typography.Text>
            本次修改涉及高危项（改路径 / 只读改可写 / 改用途），请手动输入存储盘名称{" "}
            <code>{rootName}</code> 以解锁保存：
          </Typography.Text>
          <Input
            aria-label="确认存储盘名称"
            placeholder={`请输入 ${rootName}`}
            value={value}
            onChange={(event) => {
              onChange(event.target.value);
            }}
          />
        </Space>
      }
    />
  );
}

function resolveEffectiveMount(
  override: MountIdentityDraft | null,
  impact: StorageRootImpact | undefined,
  mode: "create" | "edit",
  root: StorageRoot | null,
  prefill: ProbePrefill | null,
): MountIdentityDraft {
  if (override) return override;
  if (impact) {
    return {
      mountKind: impact.mount_kind,
      mountPoint: impact.mount_point ?? "",
      uuid: impact.uuid ?? "",
      nfsExport: impact.nfs_export ?? "",
    };
  }
  return defaultMountIdentity(mode, root, prefill);
}

function cleanMemberOverrides(
  overrides: Record<string, StoragePermission>,
  writable: boolean,
): Record<string, StoragePermission> | null {
  const entries = Object.entries(overrides);
  if (entries.length === 0) return null;
  const cleaned: Record<string, StoragePermission> = {};
  for (const [accountId, perm] of entries) {
    cleaned[accountId] = !writable && perm === "read_write" ? "read" : perm;
  }
  return cleaned;
}

function isSubmitBlocked(params: {
  readonly busy: boolean;
  readonly isEdit: boolean;
  readonly impactPending: boolean;
  readonly impactError: boolean;
  readonly risk: EditRiskSummary;
  readonly needsLocalAck: boolean;
  readonly localDirAck: boolean;
  readonly confirmRootName: string;
  readonly rootName: string;
}): boolean {
  if (params.busy) return true;
  if (params.isEdit && (params.impactPending || params.impactError)) return true;
  if (params.risk.blockedByActiveJobs || params.risk.blockedByModelUsage) return true;
  if (params.needsLocalAck && !params.localDirAck) return true;
  return params.risk.isHighRisk && params.confirmRootName !== params.rootName;
}

function EditImpactPanel({
  impactQuery,
  risk,
  usageKind,
}: {
  readonly impactQuery: ReturnType<typeof useStorageRootImpact>;
  readonly risk: EditRiskSummary;
  readonly usageKind: StorageUsageKind;
}): ReactElement {
  return (
    <>
      {impactQuery.isPending && (
        <Typography.Text type="secondary">正在加载存储盘影响评估…</Typography.Text>
      )}
      {impactQuery.error && <DiagnosticCard failure={toFailureView(impactQuery.error)} />}
      {impactQuery.data && (
        <EditImpactSection
          impact={impactQuery.data}
          pathChanged={risk.pathChanged}
          writableToReadonly={risk.writableToReadonly}
          usageKind={usageKind}
        />
      )}
    </>
  );
}

function RootBasicIdentityFields({
  isEdit,
  name,
  path,
  writable,
  onNameChange,
  onPathChange,
  onWritableChange,
}: {
  readonly isEdit: boolean;
  readonly name: string;
  readonly path: string;
  readonly writable: boolean;
  readonly onNameChange: (next: string) => void;
  readonly onPathChange: (next: string) => void;
  readonly onWritableChange: (next: boolean) => void;
}): ReactElement {
  return (
    <>
      <div className="storage-form-grid">
        <div className="storage-field">
          <Typography.Text strong>存储盘名称</Typography.Text>
          <Input
            aria-label="存储盘名称"
            disabled={isEdit}
            placeholder="例如 nas_models（小写字母开头，可含数字与下划线）"
            value={name}
            onChange={(event) => {
              onNameChange(event.target.value);
            }}
          />
          <Typography.Text type="secondary" className="storage-field-hint">
            以小写字母开头，仅含小写字母、数字和下划线（最长 64 字符），登记后不可修改。
          </Typography.Text>
        </div>

        <div className="storage-field">
          <Typography.Text strong>绝对路径</Typography.Text>
          <Input
            aria-label="存储盘路径"
            placeholder="例如 /mnt/nas_platform 或 /mnt/nas/rdp_datasets"
            value={path}
            onChange={(event) => {
              onPathChange(event.target.value);
            }}
          />
        </div>
      </div>

      {/* 将读写许可置于挂载路径预检上方，使第 4 项写权限检测一次到位，不在滑到底部切换时使预检失效。 */}
      <Flex align="center" gap="small" wrap="wrap">
        <Switch aria-label="允许平台写入" checked={writable} onChange={onWritableChange} />
        <Typography.Text>
          {writable ? "可写（允许下载、转换与写入）" : "只读（禁止任何平台写入，成员读写选项禁用）"}
        </Typography.Text>
      </Flex>
    </>
  );
}

function RootPolicyFields({
  usageKind,
  defaultPermission,
  writable,
  onUsageChange,
  onDefaultPermissionChange,
}: {
  readonly usageKind: StorageUsageKind;
  readonly defaultPermission: StoragePermission;
  readonly writable: boolean;
  readonly onUsageChange: (next: StorageUsageKind) => void;
  readonly onDefaultPermissionChange: (next: StoragePermission) => void;
}): ReactElement {
  return (
    <div className="storage-form-grid">
      <div className="storage-field">
        <Typography.Text strong>用途分类</Typography.Text>
        <Select<StorageUsageKind>
          aria-label="用途分类"
          value={usageKind}
          options={usageOptions()}
          onChange={onUsageChange}
        />
      </div>

      <div className="storage-field">
        <Typography.Text strong>新建普通成员默认权限</Typography.Text>
        <Select<StoragePermission>
          aria-label="默认成员权限"
          value={defaultPermission}
          options={permissionOptions(writable)}
          onChange={onDefaultPermissionChange}
        />
      </div>
    </div>
  );
}

function buildInitialState(
  mode: "create" | "edit",
  root: StorageRoot | null,
  prefill: ProbePrefill | null,
) {
  if (mode === "edit" && root) {
    return {
      name: root.name,
      path: root.path,
      writable: root.writable,
      usageKind: root.usage_kind,
      defaultPermission: root.default_member_permission,
      mountOverride: null as MountIdentityDraft | null,
      localDirAck: false,
    };
  }
  return {
    name: "",
    path: prefill?.path ?? "",
    writable: prefill?.writable ?? false,
    usageKind: "dataset" as StorageUsageKind,
    defaultPermission: "read" as StoragePermission,
    mountOverride: defaultMountIdentity(mode, root, prefill) as MountIdentityDraft | null,
    localDirAck: prefill?.acknowledgeLocalDir ?? false,
  };
}

function requiresLocalAck(
  mountKind: MountKindChoice,
  isEdit: boolean,
  pathChanged: boolean,
  mountOverride: MountIdentityDraft | null,
): boolean {
  if (mountKind !== "local") return false;
  return !isEdit || pathChanged || mountOverride !== null;
}

function submitRootMutation(params: {
  readonly isEdit: boolean;
  readonly root: StorageRoot | null;
  readonly name: string;
  readonly trimmedPath: string;
  readonly mount: MountIdentityDraft;
  readonly writable: boolean;
  readonly usageKind: StorageUsageKind;
  readonly effectiveDefaultPerm: StoragePermission;
  readonly localDirAck: boolean;
  readonly memberOverrides: Record<string, StoragePermission>;
  readonly isHighRisk: boolean;
  readonly confirmRootName: string;
  readonly createMutation: ReturnType<typeof useCreateStorageRoot>;
  readonly updateMutation: ReturnType<typeof useUpdateStorageRoot>;
  readonly onSuccess: (result: StorageRootMutationResult, action: "create" | "edit") => void;
}): void {
  const normalizedMount = normalizeMountPayload(params.mount);
  const ackPayload = params.mount.mountKind === "local" ? params.localDirAck : null;
  if (!params.isEdit || !params.root) {
    params.createMutation.mutate(
      {
        name: params.name.trim(),
        path: params.trimmedPath,
        ...normalizedMount,
        writable: params.writable,
        usage_kind: params.usageKind,
        default_member_permission: params.effectiveDefaultPerm,
        acknowledge_local_dir: ackPayload,
        member_permissions: cleanMemberOverrides(params.memberOverrides, params.writable),
      },
      {
        onSuccess: (res) => {
          params.onSuccess(res, "create");
        },
      },
    );
    return;
  }
  params.updateMutation.mutate(
    {
      name: params.root.name,
      payload: {
        path: params.trimmedPath,
        ...normalizedMount,
        writable: params.writable,
        usage_kind: params.usageKind,
        default_member_permission: params.effectiveDefaultPerm,
        acknowledge_local_dir: ackPayload,
        confirm_root_name: params.isHighRisk ? params.confirmRootName : null,
      },
    },
    {
      onSuccess: (res) => {
        params.onSuccess(res, "edit");
      },
    },
  );
}

function resolveInitialProbedLocalAck(prefill: ProbePrefill | null): boolean {
  return Boolean(prefill?.probeResult?.requires_local_dir_ack && prefill.probeResult.can_submit);
}

function resolveEmbeddedInitialProbe(
  isEdit: boolean,
  prefill: ProbePrefill | null,
): StorageProbeResult | null {
  if (isEdit) return null;
  return prefill?.probeResult ?? null;
}

/** 仅在弹窗打开时挂载的内部表单体，关闭卸载自动重置全部状态，避免在 useEffect 中同步 setState。 */
function RootFormBody({
  sessionId,
  mode,
  root,
  prefill,
  onClose,
  onSuccess,
}: Omit<RootFormModalProps, "open">): ReactElement {
  const isEdit = mode === "edit" && root !== null;
  const initial = buildInitialState(mode, root, prefill);
  const [name, setName] = useState(initial.name);
  const [path, setPath] = useState(initial.path);
  const [writable, setWritable] = useState(initial.writable);
  const [usageKind, setUsageKind] = useState<StorageUsageKind>(initial.usageKind);
  const [defaultPermission, setDefaultPermission] = useState<StoragePermission>(
    initial.defaultPermission,
  );
  const [mountOverride, setMountOverride] = useState<MountIdentityDraft | null>(
    initial.mountOverride,
  );
  const [localDirAck, setLocalDirAck] = useState(initial.localDirAck);
  const [confirmRootName, setConfirmRootName] = useState("");
  const [memberOverrides, setMemberOverrides] = useState<Record<string, StoragePermission>>({});
  const [formError, setFormError] = useState<string | null>(null);

  const impactQuery = useStorageRootImpact(isEdit ? root.name : null, sessionId);
  const createMutation = useCreateStorageRoot();
  const updateMutation = useUpdateStorageRoot();
  const busy = createMutation.isPending || updateMutation.isPending;

  const effectiveMount = resolveEffectiveMount(
    mountOverride,
    impactQuery.data,
    mode,
    root,
    prefill,
  );
  const effectiveDefaultPerm: StoragePermission =
    !writable && defaultPermission === "read_write" ? "read" : defaultPermission;
  const trimmedPath = path.trim();
  const risk = evaluateEditRisk({
    root: isEdit ? root : null,
    impact: impactQuery.data,
    trimmedPath,
    writable,
    usageKind,
  });
  const needsLocalAck = requiresLocalAck(
    effectiveMount.mountKind,
    isEdit,
    risk.pathChanged,
    mountOverride,
  );

  const [probedLocalAckVisible, setProbedLocalAckVisible] = useState(() =>
    resolveInitialProbedLocalAck(prefill),
  );

  function handlePathChange(nextPath: string): void {
    setProbedLocalAckVisible(false);
    setPath(nextPath);
  }

  function handleWritableChange(next: boolean): void {
    setWritable(next);
    if (!next && defaultPermission === "read_write") setDefaultPermission("read");
  }

  function handleProbeComplete(probeResult: StorageProbeResult): void {
    setPath(probeResult.normalized_path);
    setProbedLocalAckVisible(probeResult.requires_local_dir_ack && probeResult.can_submit);
    setMountOverride({
      mountKind: probeResult.mount_kind,
      mountPoint: probeResult.mount_point ?? "",
      uuid: probeResult.uuid ?? "",
      nfsExport: probeResult.nfs_export ?? "",
    });
    if (!probeResult.requires_local_dir_ack) setLocalDirAck(false);
  }

  function handleHostMountSelected(mount: HostMount): void {
    setMountOverride({
      mountKind: mount.mount_kind,
      mountPoint: mount.mount_point,
      uuid: mount.uuid ?? "",
      nfsExport: mount.nfs_export ?? "",
    });
    if (mount.read_only && writable) handleWritableChange(false);
  }

  function handleSubmit(): void {
    const error = validateRootFields({
      isEdit,
      name,
      trimmedPath,
      mount: effectiveMount,
      needsLocalAck,
      localDirAck,
    });
    if (error) {
      setFormError(error);
      return;
    }
    setFormError(null);
    submitRootMutation({
      isEdit,
      root,
      name,
      trimmedPath,
      mount: effectiveMount,
      writable,
      usageKind,
      effectiveDefaultPerm,
      localDirAck,
      memberOverrides,
      isHighRisk: risk.isHighRisk,
      confirmRootName,
      createMutation,
      updateMutation,
      onSuccess,
    });
  }

  const submitDisabled = isSubmitBlocked({
    busy,
    isEdit,
    impactPending: impactQuery.isPending || impactQuery.isFetching,
    impactError: Boolean(impactQuery.error),
    risk,
    needsLocalAck,
    localDirAck,
    confirmRootName,
    rootName: root?.name ?? "",
  });
  const mutationError = createMutation.error ?? updateMutation.error;

  return (
    <div className="storage-modal-body">
      {isEdit && <EditImpactPanel impactQuery={impactQuery} risk={risk} usageKind={usageKind} />}
      {mutationError && <DiagnosticCard failure={toFailureView(mutationError)} />}
      {formError && <Alert type="warning" showIcon title={formError} />}

      <RootBasicIdentityFields
        isEdit={isEdit}
        name={name}
        path={path}
        writable={writable}
        onNameChange={setName}
        onPathChange={handlePathChange}
        onWritableChange={handleWritableChange}
      />

      <StorageProbePanel
        mode="embedded"
        excludeRootName={isEdit ? root.name : undefined}
        path={path}
        writable={writable}
        localDirAck={localDirAck}
        initialResult={resolveEmbeddedInitialProbe(isEdit, prefill)}
        onPathChange={handlePathChange}
        onWritableChange={handleWritableChange}
        onLocalDirAckChange={setLocalDirAck}
        onProbeComplete={handleProbeComplete}
        onHostMountSelected={handleHostMountSelected}
      />

      <MountIdentityFields
        mount={effectiveMount}
        onChange={setMountOverride}
        needsLocalAck={needsLocalAck && !probedLocalAckVisible}
        localDirAck={localDirAck}
        onLocalDirAckChange={setLocalDirAck}
      />

      <RootPolicyFields
        usageKind={usageKind}
        defaultPermission={effectiveDefaultPerm}
        writable={writable}
        onUsageChange={setUsageKind}
        onDefaultPermissionChange={setDefaultPermission}
      />

      {!isEdit && (
        <InitialMemberOverrides
          writable={writable}
          defaultPermission={effectiveDefaultPerm}
          overrides={memberOverrides}
          onOverrideChange={(accountId, permission) => {
            setMemberOverrides((prev) => ({ ...prev, [accountId]: permission }));
          }}
        />
      )}

      {isEdit && risk.isHighRisk && (
        <HighRiskConfirmBox
          rootName={root.name}
          value={confirmRootName}
          onChange={setConfirmRootName}
        />
      )}

      <Flex justify="end" gap="small">
        <Button aria-label="取消" disabled={busy} onClick={onClose}>
          取消
        </Button>
        <Button type="primary" disabled={submitDisabled} loading={busy} onClick={handleSubmit}>
          {isEdit ? "保存修改" : "确认添加存储盘"}
        </Button>
      </Flex>
    </div>
  );
}

/** 添加 / 编辑存储盘弹窗壳层。 */
export function RootFormModal(props: RootFormModalProps): ReactElement {
  return (
    <Modal
      open={props.open}
      title={props.mode === "edit" ? `编辑存储盘：${props.root?.name ?? ""}` : "添加存储盘"}
      footer={null}
      width={720}
      destroyOnHidden
      onCancel={props.onClose}
    >
      {props.open && (
        <RootFormBody
          key={`${String(props.sessionId)}:${props.mode}:${props.root?.name ?? "new"}:${props.prefill?.path ?? ""}`}
          sessionId={props.sessionId}
          mode={props.mode}
          root={props.root}
          prefill={props.prefill}
          onClose={props.onClose}
          onSuccess={props.onSuccess}
        />
      )}
    </Modal>
  );
}
