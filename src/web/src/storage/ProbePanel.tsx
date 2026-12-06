// 5 项可视化挂载路径检测面板（管理员专属）：独立面板与添加/编辑弹窗共用同一检查清单。
import { useState, type ReactElement } from "react";
import { Alert, Button, Card, Checkbox, Flex, Input, Select, Space, Tag, Typography } from "antd";
import {
  STORAGE_MOUNT_KIND_LABELS,
  type HostMount,
  type ProbeCheckItem,
  type ProbeItemStatus,
  type StorageProbeResult,
} from "../api/storage";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { useHostMounts, useProbeStoragePath } from "./queries";

/** 探针一键带入添加/编辑表单的结构化回填数据。 */
export interface ProbePrefill {
  readonly path: string;
  readonly writable: boolean;
  readonly mountPoint: string | null;
  readonly mountKind: StorageProbeResult["mount_kind"];
  readonly uuid: string | null;
  readonly nfsExport: string | null;
  readonly acknowledgeLocalDir: boolean;
  readonly probeResult?: StorageProbeResult;
}

interface ProbeRuleDefinition {
  readonly key: ProbeCheckItem["key"];
  readonly title: string;
  readonly description: string;
}

// 事前说明清单与后端 5 项探针键严格一一对应，检测后原地更新状态与排查建议。
const PROBE_RULES: readonly ProbeRuleDefinition[] = [
  {
    key: "exists",
    title: "1. 目录是否存在",
    description: "检查路径是否存在且为有效目录；不存在时请先核对拼写或在宿主机终端创建目录。",
  },
  {
    key: "mount_identity",
    title: "2. 是否挂载成功（核心）",
    description:
      "识别外挂 ext4（自动反查 UUID）或 NFS（读出导出路径与最深祖先挂载点）；落在系统盘 / 时标黄风险提醒。",
  },
  {
    key: "mount_health",
    title: "3. 挂载方式与响应",
    description: "检查是否误配 x-systemd.automount 叠加挂载，以及 5 秒超时保护内能否正常响应。",
  },
  {
    key: "writable",
    title: "4. 实际写入权限",
    description:
      "仅勾选“可写”时检查：核验挂载非只读（ro）且平台服务进程账号对该目录具备实际写权限。",
  },
  {
    key: "path_conflict",
    title: "5. 路径冲突预检",
    description: "检查是否与已有存储根重复、发生父子嵌套（禁止）或误落入 /mnt/datasets 导航层。",
  },
];

const STATUS_META: Record<
  ProbeItemStatus | "idle",
  { readonly label: string; readonly color?: string; readonly className: string }
> = {
  idle: { label: "待检测", className: "storage-probe-idle" },
  pass: { label: "通过", color: "success", className: "storage-probe-pass" },
  warn: { label: "警告", color: "warning", className: "storage-probe-warn" },
  fail: { label: "失败", color: "error", className: "storage-probe-fail" },
  skip: { label: "跳过", className: "storage-probe-skip" },
};

interface SharedProbeProps {
  /** 编辑模式下排除自身存储根，避免与当前已登记路径报冲突。 */
  readonly excludeRootName?: string;
}

export interface StandaloneProbePanelProps extends SharedProbeProps {
  readonly mode: "standalone";
  /** 检测通过后点击“一键带入添加存储根”的回调。 */
  readonly onApplyToCreate: (prefill: ProbePrefill) => void;
}

export interface EmbeddedProbePanelProps extends SharedProbeProps {
  readonly mode: "embedded";
  readonly path: string;
  readonly writable: boolean;
  readonly localDirAck: boolean;
  readonly initialResult?: StorageProbeResult | null;
  readonly onPathChange: (nextPath: string) => void;
  readonly onWritableChange: (nextWritable: boolean) => void;
  readonly onLocalDirAckChange: (checked: boolean) => void;
  readonly onProbeComplete: (result: StorageProbeResult) => void;
  readonly onHostMountSelected?: (mount: HostMount) => void;
}

export type StorageProbePanelProps = StandaloneProbePanelProps | EmbeddedProbePanelProps;

function formatHostMountOption(mount: HostMount): string {
  const kindLabel = mount.mount_kind === "nfs" ? "NFS" : "ext4";
  const roLabel = mount.read_only ? "只读挂载" : "可读写";
  const autofsLabel = mount.is_autofs_stacked ? " · automount 叠加" : "";
  const regLabel =
    mount.registered_roots.length > 0 ? `已登记（${mount.registered_roots.join("、")}）` : "未登记";
  return `${mount.mount_point}（${kindLabel} · ${roLabel}${autofsLabel} · ${regLabel}）`;
}

function buildPrefill(
  result: StorageProbeResult,
  writable: boolean,
  acknowledgeLocalDir: boolean,
): ProbePrefill {
  return {
    path: result.normalized_path,
    writable,
    mountPoint: result.mount_point,
    mountKind: result.mount_kind,
    uuid: result.uuid,
    nfsExport: result.nfs_export,
    acknowledgeLocalDir,
    probeResult: result,
  };
}

function ProbeChecklist({ result }: { readonly result: StorageProbeResult | null }): ReactElement {
  const checkByKey = new Map<ProbeCheckItem["key"], ProbeCheckItem>(
    (result?.checks ?? []).map((item) => [item.key, item]),
  );
  return (
    <ol className="storage-probe-list" aria-label="挂载路径 5 项检查清单">
      {PROBE_RULES.map((rule) => {
        const check = checkByKey.get(rule.key);
        const status = check?.status ?? "idle";
        const meta = STATUS_META[status];
        return (
          <li key={rule.key} className={`storage-probe-item ${meta.className}`}>
            <div className="storage-probe-item-head">
              <span className="storage-probe-dot" aria-hidden="true" />
              <Typography.Text strong>{rule.title}</Typography.Text>
              <Tag color={meta.color}>{meta.label}</Tag>
            </div>
            <Typography.Text className="storage-probe-item-msg">
              {check ? check.message : rule.description}
            </Typography.Text>
            {check?.hint && (
              <Typography.Text type="secondary" className="storage-probe-item-hint">
                排查建议：{check.hint}
              </Typography.Text>
            )}
          </li>
        );
      })}
    </ol>
  );
}

function ProbeResultSummary({ result }: { readonly result: StorageProbeResult }): ReactElement {
  return (
    <div className="storage-probe-summary">
      <Space wrap size="small">
        <Tag>挂载方式：{STORAGE_MOUNT_KIND_LABELS[result.mount_kind]}</Tag>
        {result.mount_point && <Tag>祖先挂载点：{result.mount_point}</Tag>}
        {result.is_subdirectory && <Tag>子目录登记</Tag>}
        {result.uuid && <Tag className="storage-mono-tag">UUID：{result.uuid}</Tag>}
        {result.nfs_export && <Tag className="storage-mono-tag">NFS：{result.nfs_export}</Tag>}
      </Space>
    </div>
  );
}

function LocalDirRiskAckAlert({
  result,
  ackValue,
  onAckChange,
}: {
  readonly result: StorageProbeResult;
  readonly ackValue: boolean;
  readonly onAckChange: (checked: boolean) => void;
}): ReactElement | null {
  if (!result.requires_local_dir_ack || !result.can_submit) return null;
  return (
    <Alert
      type="warning"
      showIcon
      title="系统盘本地目录风险提醒"
      description={
        <Space orientation="vertical" size="small">
          <Typography.Text>
            当前路径位于系统盘本地目录，未绑定外挂盘或 NFS，缺少“未挂载即拦截”防写爆保护。
          </Typography.Text>
          <Checkbox
            checked={ackValue}
            onChange={(event) => {
              onAckChange(event.target.checked);
            }}
          >
            我已知晓系统盘本地目录风险，确认继续登记
          </Checkbox>
        </Space>
      }
    />
  );
}

function validateProbePath(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return "请输入要检测的绝对路径，或先从宿主机已挂载盘中选择。";
  if (!trimmed.startsWith("/")) return "挂载路径必须是绝对路径（以 / 开头）。";
  return null;
}

function resolveInitialProbeResult(props: StorageProbePanelProps): StorageProbeResult | null {
  return props.mode === "embedded" ? (props.initialResult ?? null) : null;
}

function StandaloneApplyActions({
  result,
  writableValue,
  ackValue,
  onApply,
}: {
  readonly result: StorageProbeResult;
  readonly writableValue: boolean;
  readonly ackValue: boolean;
  readonly onApply: (prefill: ProbePrefill) => void;
}): ReactElement {
  const canApply = result.can_submit && (!result.requires_local_dir_ack || ackValue);
  return (
    <>
      <Button
        type="primary"
        disabled={!canApply}
        onClick={() => {
          onApply(buildPrefill(result, writableValue, ackValue));
        }}
      >
        一键带入添加存储根
      </Button>
      {result.can_submit && result.requires_local_dir_ack && !ackValue && (
        <Typography.Text type="warning">请先勾选紧接下方的本地目录风险确认</Typography.Text>
      )}
    </>
  );
}

/** 渲染 5 项可视化挂载路径检测面板；支持独立卡片模式与弹窗内嵌模式。 */
export function StorageProbePanel(props: StorageProbePanelProps): ReactElement {
  const [standalonePath, setStandalonePath] = useState("");
  const [standaloneWritable, setStandaloneWritable] = useState(false);
  const [standaloneAck, setStandaloneAck] = useState(false);
  const [mountsRequested, setMountsRequested] = useState(false);
  const [result, setResult] = useState<StorageProbeResult | null>(() =>
    resolveInitialProbeResult(props),
  );
  const [inputError, setInputError] = useState<string | null>(null);

  const probe = useProbeStoragePath();
  const hostMounts = useHostMounts(mountsRequested);

  const isEmbedded = props.mode === "embedded";
  const pathValue = isEmbedded ? props.path : standalonePath;
  const writableValue = isEmbedded ? props.writable : standaloneWritable;
  const ackValue = isEmbedded ? props.localDirAck : standaloneAck;
  const mountItems = Array.isArray(hostMounts.data?.items) ? hostMounts.data.items : [];

  function updatePath(next: string): void {
    setInputError(null);
    setResult(null);
    if (props.mode === "embedded") {
      props.onPathChange(next);
    } else {
      setStandalonePath(next);
      setStandaloneAck(false);
    }
  }

  function updateWritable(next: boolean): void {
    setResult(null);
    if (props.mode === "embedded") props.onWritableChange(next);
    else setStandaloneWritable(next);
  }

  function updateAck(checked: boolean): void {
    if (props.mode === "embedded") props.onLocalDirAckChange(checked);
    else setStandaloneAck(checked);
  }

  function handleSelectHostMount(mountPoint: string): void {
    const matched = mountItems.find((item) => item.mount_point === mountPoint);
    updatePath(mountPoint);
    if (matched && props.mode === "embedded") props.onHostMountSelected?.(matched);
  }

  function handleRunProbe(): void {
    const err = validateProbePath(pathValue);
    if (err) {
      setInputError(err);
      return;
    }
    setInputError(null);
    probe.mutate(
      {
        path: pathValue.trim(),
        writable: writableValue,
        exclude_root_name: props.excludeRootName ?? null,
      },
      {
        onSuccess: (data) => {
          setResult(data);
          if (!data.requires_local_dir_ack) updateAck(false);
          if (props.mode === "embedded") props.onProbeComplete(data);
        },
      },
    );
  }

  const body = (
    <div className="storage-probe-body">
      <Typography.Text type="secondary">
        只读检测（服务端 5 秒超时保护），绝不修改或删除磁盘上的任何业务数据。
      </Typography.Text>

      <div className="storage-probe-controls">
        <Flex gap="small" wrap="wrap" align="center" className="storage-probe-row">
          <Select
            aria-label="从宿主机已挂载盘选择"
            className="storage-mount-select"
            virtual={false}
            placeholder="从宿主机已挂载盘选择（ext4 / NFS）"
            allowClear
            value={mountItems.some((m) => m.mount_point === pathValue) ? pathValue : undefined}
            loading={hostMounts.isFetching}
            onOpenChange={(open) => {
              if (open) setMountsRequested(true);
            }}
            onChange={(value: string | undefined) => {
              if (value) handleSelectHostMount(value);
              else updatePath("");
            }}
            options={mountItems.map((mount) => ({
              value: mount.mount_point,
              label: formatHostMountOption(mount),
            }))}
            notFoundContent={
              hostMounts.isFetching ? "正在读取宿主机挂载点…" : "未检测到外部 ext4 或 NFS 挂载点"
            }
          />
          <Button
            onClick={() => {
              if (!mountsRequested) setMountsRequested(true);
              else void hostMounts.refetch();
            }}
            loading={hostMounts.isFetching}
          >
            刷新已挂载盘
          </Button>
        </Flex>

        {!isEmbedded && (
          <Flex gap="small" wrap="wrap" align="center" className="storage-probe-row">
            <Input
              aria-label="待检测挂载路径"
              className="storage-probe-path-input"
              placeholder="输入绝对路径，例如 /mnt/nas_platform 或 /mnt/nas/rdp_datasets"
              value={pathValue}
              onChange={(event) => {
                updatePath(event.target.value);
              }}
            />
            <Checkbox
              checked={writableValue}
              onChange={(event) => {
                updateWritable(event.target.checked);
              }}
            >
              计划登记为可写
            </Checkbox>
          </Flex>
        )}

        <Flex gap="small" wrap="wrap" align="center">
          <Button
            type={isEmbedded ? "default" : "primary"}
            loading={probe.isPending}
            onClick={handleRunProbe}
          >
            检测挂载路径
          </Button>
          {props.mode === "standalone" && result !== null && (
            <StandaloneApplyActions
              result={result}
              writableValue={writableValue}
              ackValue={ackValue}
              onApply={props.onApplyToCreate}
            />
          )}
        </Flex>
      </div>

      {inputError && <Alert type="warning" showIcon title={inputError} />}
      {hostMounts.error && <DiagnosticCard failure={toFailureView(hostMounts.error)} />}
      {probe.error && <DiagnosticCard failure={toFailureView(probe.error)} />}

      {/* 将本地目录风险确认紧贴操作按钮下方渲染，避免 600px 上下折返滚动解锁按钮。 */}
      {result && (
        <LocalDirRiskAckAlert result={result} ackValue={ackValue} onAckChange={updateAck} />
      )}
      <ProbeChecklist result={result} />
      {result && <ProbeResultSummary result={result} />}
    </div>
  );

  if (props.mode === "standalone") {
    return (
      <Card
        className="storage-probe-card"
        title="检测挂载路径"
        extra={<Typography.Text type="secondary">5 项可视化预检</Typography.Text>}
      >
        {body}
      </Card>
    );
  }
  return <div className="storage-probe-embedded">{body}</div>;
}
