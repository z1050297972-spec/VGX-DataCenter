// 模型权重手动登记/占位与元数据编辑弹窗（严格遵守精简 5 核心字段 + weight_kind + dataset_ids 契约，绝无 weight_format/source_note/物理删盘）。
import { useState, type ReactElement } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Flex, Input, Modal, Select, Space, Tag, Typography } from "antd";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { listDatasets } from "../api/datasets";
import {
  WEIGHT_KIND_LABELS,
  WEIGHT_STATUS_LABELS,
  type ModelArchitecture,
  type ModelWeight,
  type WeightKind,
  type WeightStatus,
} from "../api/models";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { formatBytes } from "../datasets/formatBytes";
import { useCreateModelWeight, useUpdateModelWeight } from "./queries";
import { copyTextToClipboard, WeightDiskStatusTag } from "./badges";

const WEIGHT_KIND_OPTIONS = (Object.keys(WEIGHT_KIND_LABELS) as WeightKind[]).map((value) => ({
  value,
  label: WEIGHT_KIND_LABELS[value],
}));

const WEIGHT_STATUS_OPTIONS = (Object.keys(WEIGHT_STATUS_LABELS) as WeightStatus[]).map(
  (value) => ({
    value,
    label: WEIGHT_STATUS_LABELS[value],
  }),
);

export interface WeightCreatePrefill {
  readonly archId?: number;
  readonly storageRelPath?: string;
  readonly name?: string;
}

export interface WeightFormModalProps {
  readonly open: boolean;
  readonly sessionId: number;
  readonly mode: "create" | "edit";
  readonly weight: ModelWeight | null;
  readonly prefill: WeightCreatePrefill | null;
  readonly architectures: readonly ModelArchitecture[];
  readonly onClose: () => void;
  readonly onSaved: (weight: ModelWeight, action: "create" | "edit") => void;
}

/** 权重登记/占位或编辑弹窗；创建成功后保留在弹窗展示完整 full_disk_path 与一键复制按钮供 rsync 使用。 */
export function WeightFormModal(props: WeightFormModalProps): ReactElement {
  return (
    <Modal
      open={props.open}
      title={
        props.mode === "create"
          ? "手动登记 / 占位模型权重"
          : `编辑权重：${props.weight?.name ?? ""}`
      }
      width={680}
      footer={null}
      destroyOnHidden
      onCancel={props.onClose}
    >
      {props.open && (
        <WeightFormBody
          key={`${props.mode}-${String(props.sessionId)}-${String(props.weight?.weight_id ?? 0)}`}
          {...props}
        />
      )}
    </Modal>
  );
}

interface InitialWeightDraft {
  readonly archId: number | null;
  readonly name: string;
  readonly storageRelPath: string;
  readonly weightKind: WeightKind;
  readonly datasetIds: string[];
  readonly description: string;
  readonly status: WeightStatus;
}

function buildInitialWeightDraft(
  mode: "create" | "edit",
  weight: ModelWeight | null,
  prefill: WeightCreatePrefill | null,
  architectures: readonly ModelArchitecture[],
): InitialWeightDraft {
  if (mode === "edit" && weight) {
    return {
      archId: weight.arch_id,
      name: weight.name,
      storageRelPath: weight.storage_rel_path,
      weightKind: weight.weight_kind,
      datasetIds: [...weight.dataset_ids],
      description: weight.description ?? "",
      status: weight.status,
    };
  }
  const eligible = architectures.filter(
    (arch) => arch.status === "active" && Boolean(arch.storage_root_name && arch.base_rel_dir),
  );
  return {
    archId: prefill?.archId ?? eligible[0]?.arch_id ?? architectures[0]?.arch_id ?? null,
    name: prefill?.name ?? prefill?.storageRelPath ?? "",
    storageRelPath: prefill?.storageRelPath ?? "",
    weightKind: "other",
    datasetIds: [],
    description: "",
    status: "active",
  };
}

function WeightFormBody({
  mode,
  weight,
  prefill,
  architectures,
  onClose,
  onSaved,
}: WeightFormModalProps): ReactElement {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const createMutation = useCreateModelWeight();
  const updateMutation = useUpdateModelWeight();
  const busy = createMutation.isPending || updateMutation.isPending;
  const activeError = mode === "create" ? createMutation.error : updateMutation.error;

  // 拉取一页可见数据集供下拉快捷勾选，同时也允许直接输入 dataset_id 标签。
  const datasetsQuery = useQuery({
    queryKey: ["models", identity.data?.account_id, "dataset-options"],
    enabled: !!identity.data,
    queryFn: ({ signal }) => listDatasets({ client, payload: { limit: 100, offset: 0 }, signal }),
    staleTime: 60_000,
    retry: false,
    refetchOnWindowFocus: false,
  });

  const initial = buildInitialWeightDraft(mode, weight, prefill, architectures);
  const [archId, setArchId] = useState<number | null>(initial.archId);
  const [name, setName] = useState<string>(initial.name);
  const [storageRelPath, setStorageRelPath] = useState<string>(initial.storageRelPath);
  const [weightKind, setWeightKind] = useState<WeightKind>(initial.weightKind);
  const [datasetIds, setDatasetIds] = useState<string[]>(initial.datasetIds);
  const [description, setDescription] = useState<string>(initial.description);
  const [status, setStatus] = useState<WeightStatus>(initial.status);

  const [validationError, setValidationError] = useState<string | null>(null);
  const [createdWeight, setCreatedWeight] = useState<ModelWeight | null>(null);
  const [copiedPath, setCopiedPath] = useState(false);

  const datasetOptions = (datasetsQuery.data?.items ?? [])
    .filter((item): item is typeof item & { dataset_id: string } => Boolean(item.dataset_id))
    .map((item) => ({
      value: item.dataset_id,
      label: `${item.name} (${item.dataset_id})`,
    }));

  const selectedArch = architectures.find((item) => item.arch_id === archId) ?? null;

  async function handleCopyPath(pathText: string): Promise<void> {
    await copyTextToClipboard(pathText);
    setCopiedPath(true);
  }

  function handleSubmit(): void {
    if (!name.trim()) {
      setValidationError("请填写权重名称。");
      return;
    }
    if (mode === "create") {
      if (archId === null) {
        setValidationError("请选择已绑定权重存储根的模型架构。");
        return;
      }
      if (!storageRelPath.trim()) {
        setValidationError("请填写一级权重相对目录名（例如 ckpt_v2_20261205）。");
        return;
      }
      setValidationError(null);
      createMutation.mutate(
        {
          arch_id: archId,
          name: name.trim(),
          storage_rel_path: storageRelPath.trim(),
          weight_kind: weightKind,
          dataset_ids: datasetIds,
          description: description.trim() || null,
        },
        {
          onSuccess: (created) => {
            setCreatedWeight(created);
            onSaved(created, "create");
          },
        },
      );
      return;
    }
    if (!weight) return;
    setValidationError(null);
    updateMutation.mutate(
      {
        weightId: weight.weight_id,
        payload: {
          name: name.trim(),
          weight_kind: weightKind,
          dataset_ids: datasetIds,
          description: description.trim() || null,
          status,
        },
      },
      {
        onSuccess: (updated) => {
          onSaved(updated, "edit");
          onClose();
        },
      },
    );
  }

  if (createdWeight) {
    return (
      <WeightCreatedCallout
        createdWeight={createdWeight}
        copiedPath={copiedPath}
        onCopy={(pathText) => {
          void handleCopyPath(pathText);
        }}
        onClose={onClose}
      />
    );
  }

  return (
    <div className="models-stack">
      {activeError && <DiagnosticCard failure={toFailureView(activeError)} />}
      {validationError && <Alert type="error" showIcon title={validationError} />}

      <WeightLocationSection
        mode={mode}
        weight={weight}
        prefill={prefill}
        architectures={architectures}
        archId={archId}
        storageRelPath={storageRelPath}
        selectedArch={selectedArch}
        busy={busy}
        copiedPath={copiedPath}
        onArchChange={setArchId}
        onRelPathChange={setStorageRelPath}
        onCopy={(pathText) => {
          void handleCopyPath(pathText);
        }}
      />

      <div className="models-form-grid">
        <div className="models-field">
          <label htmlFor="weight-name-input" className="models-field-label">
            权重名称
          </label>
          <Input
            id="weight-name-input"
            aria-label="权重名称"
            value={name}
            disabled={busy}
            maxLength={64}
            placeholder="例如 LingBot-VLA v2 桌面抓取微调"
            onChange={(event) => {
              setName(event.target.value);
            }}
          />
        </div>
        <div className="models-field">
          <label htmlFor="weight-kind-select" className="models-field-label">
            权重类型
          </label>
          <Select<WeightKind>
            id="weight-kind-select"
            aria-label="权重类型"
            value={weightKind}
            disabled={busy}
            options={WEIGHT_KIND_OPTIONS}
            onChange={setWeightKind}
          />
        </div>
      </div>

      <div className="models-field">
        <label htmlFor="weight-datasets-select" className="models-field-label">
          关联训练数据集
        </label>
        <Select<string[]>
          id="weight-datasets-select"
          aria-label="关联训练数据集"
          mode="tags"
          value={datasetIds}
          disabled={busy}
          options={datasetOptions}
          placeholder="选择或输入关联数据集 ID"
          onChange={setDatasetIds}
        />
      </div>

      {mode === "edit" && (
        <div className="models-field">
          <label htmlFor="weight-status-select" className="models-field-label">
            台账状态（仅更改登记状态，绝不删除磁盘文件）
          </label>
          <Select<WeightStatus>
            id="weight-status-select"
            aria-label="台账状态"
            value={status}
            disabled={busy}
            options={WEIGHT_STATUS_OPTIONS}
            onChange={setStatus}
          />
        </div>
      )}

      <div className="models-field">
        <label htmlFor="weight-desc-input" className="models-field-label">
          权重说明
        </label>
        <Input.TextArea
          id="weight-desc-input"
          aria-label="权重说明"
          rows={3}
          value={description}
          disabled={busy}
          maxLength={2000}
          placeholder="简要记录训练配置、步数或适用场景…"
          onChange={(event) => {
            setDescription(event.target.value);
          }}
        />
      </div>

      <Flex justify="end" gap="small">
        <Button disabled={busy} onClick={onClose}>
          取消
        </Button>
        <Button type="primary" loading={busy} onClick={handleSubmit}>
          {mode === "create" ? "提交登记 / 占位" : "保存权重信息"}
        </Button>
      </Flex>
    </div>
  );
}

function WeightCreatedCallout({
  createdWeight,
  copiedPath,
  onCopy,
  onClose,
}: {
  readonly createdWeight: ModelWeight;
  readonly copiedPath: boolean;
  readonly onCopy: (pathText: string) => void;
  readonly onClose: () => void;
}): ReactElement {
  const fullPath =
    createdWeight.full_disk_path ??
    `${createdWeight.storage_root_name}:${createdWeight.base_rel_dir}/${createdWeight.storage_rel_path}`;
  const isAlreadyPresent = createdWeight.disk_status === "present";
  return (
    <div className="models-stack">
      <Alert
        type="success"
        showIcon
        title={
          isAlreadyPresent
            ? `权重「${createdWeight.name}」已完成入账（磁盘文件已就绪）`
            : `权重「${createdWeight.name}」已登记占位`
        }
        description={
          isAlreadyPresent
            ? "已在磁盘上检测到该权重目录并同步回填文件大小与数量，无需额外 rsync 传输。"
            : "请将权重文件通过 rsync 同步到下方完整磁盘目录，传输结束后点击“扫描新权重并入账”或“刷新大小与磁盘状态”即可自动回填体积与就绪态。"
        }
      />
      <div className="models-path-callout">
        <Flex justify="space-between" align="center" gap="small" wrap>
          <Typography.Text strong>目标完整路径（供 rsync 使用）</Typography.Text>
          <Button
            size="small"
            type="primary"
            onClick={() => {
              onCopy(fullPath);
            }}
          >
            {copiedPath ? "已复制路径" : "一键复制路径"}
          </Button>
        </Flex>
        <pre className="models-path-code">{fullPath}</pre>
        <span className="models-sub-caption models-mono">
          示例：rsync -avP ./local_ckpt/ {fullPath}/
        </span>
      </div>
      <Flex justify="end">
        <Button type="primary" onClick={onClose}>
          完成
        </Button>
      </Flex>
    </div>
  );
}

function WeightLocationSection({
  mode,
  weight,
  prefill,
  architectures,
  archId,
  storageRelPath,
  selectedArch,
  busy,
  copiedPath,
  onArchChange,
  onRelPathChange,
  onCopy,
}: {
  readonly mode: "create" | "edit";
  readonly weight: ModelWeight | null;
  readonly prefill: WeightCreatePrefill | null;
  readonly architectures: readonly ModelArchitecture[];
  readonly archId: number | null;
  readonly storageRelPath: string;
  readonly selectedArch: ModelArchitecture | null;
  readonly busy: boolean;
  readonly copiedPath: boolean;
  readonly onArchChange: (id: number) => void;
  readonly onRelPathChange: (relPath: string) => void;
  readonly onCopy: (pathText: string) => void;
}): ReactElement {
  if (mode === "edit" && weight) {
    return (
      <div className="models-section-box">
        <Space wrap size="small">
          <Tag className="models-mono">{weight.arch_name}</Tag>
          <WeightDiskStatusTag status={weight.disk_status} />
          <Tag className="models-mono">大小：{formatBytes(weight.size_bytes)}</Tag>
        </Space>
        {weight.full_disk_path && (
          <Flex justify="space-between" align="center" gap="small" wrap>
            <span className="models-mono">{weight.full_disk_path}</span>
            <Button
              size="small"
              onClick={() => {
                onCopy(weight.full_disk_path ?? "");
              }}
            >
              {copiedPath ? "已复制" : "复制路径"}
            </Button>
          </Flex>
        )}
      </div>
    );
  }
  return (
    <div className="models-stack">
      <div className="models-form-grid">
        <div className="models-field">
          <label htmlFor="weight-arch-select" className="models-field-label">
            所属模型架构
          </label>
          <Select<number>
            id="weight-arch-select"
            aria-label="所属模型架构"
            value={archId ?? undefined}
            disabled={busy || Boolean(prefill?.archId)}
            options={architectures.map((arch) => ({
              value: arch.arch_id,
              label: `${arch.name} (${arch.slug})`,
              disabled: !arch.storage_root_name || !arch.base_rel_dir,
            }))}
            onChange={onArchChange}
          />
        </div>
        <div className="models-field">
          <label htmlFor="weight-rel-path" className="models-field-label">
            一级权重目录名
          </label>
          <Input
            id="weight-rel-path"
            aria-label="一级权重目录名"
            value={storageRelPath}
            disabled={busy || Boolean(prefill?.storageRelPath)}
            maxLength={240}
            placeholder="例如 lingbot_v2_pretrain_001"
            onChange={(event) => {
              onRelPathChange(event.target.value);
            }}
          />
        </div>
      </div>
      {selectedArch?.full_weights_path && (
        <div className="models-sub-caption models-mono">
          预计落盘父目录：{selectedArch.full_weights_path}
        </div>
      )}
    </div>
  );
}
