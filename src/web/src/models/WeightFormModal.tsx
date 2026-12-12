// 模型权重手动登记/占位与元数据编辑弹窗（严格遵守精简 5 核心字段 + weight_kind + dataset_ids 契约，绝无 weight_format/source_note/物理删盘）。
import { useEffect, useRef, useState, type ReactElement } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Flex, Input, Modal, Select, Space, Tag, Typography } from "antd";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { listDatasets } from "../api/datasets";
import {
  WEIGHT_KIND_LABELS,
  WEIGHT_STATUS_LABELS,
  type ModelArchitecture,
  type ModelSettings,
  type ModelWeight,
  type WeightKind,
  type WeightStatus,
} from "../api/models";
import type { StorageRoot } from "../api/storage";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { formatBytes } from "../datasets/formatBytes";
import { useCreateModelWeight, useUpdateModelWeight } from "./queries";
import { copyTextToClipboard, isWritableWeightRoot, WeightDiskStatusTag } from "./badges";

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

const STANDALONE_ARCH_VALUE = "standalone" as const;
type ArchSelectValue = number | typeof STANDALONE_ARCH_VALUE;

export interface WeightCreatePrefill {
  readonly archId?: number;
  readonly standalone?: boolean;
  readonly storageRootName?: string;
  readonly baseRelDir?: string;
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
  readonly storageRoots?: readonly StorageRoot[];
  readonly settings?: ModelSettings;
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
  readonly storageRootName: string | null;
  readonly baseRelDir: string;
  readonly name: string;
  readonly storageRelPath: string;
  readonly weightKind: WeightKind;
  readonly datasetIds: string[];
  readonly description: string;
  readonly status: WeightStatus;
}

function resolveDefaultCreateArchId(
  prefill: WeightCreatePrefill | null,
  architectures: readonly ModelArchitecture[],
): number | null {
  if (prefill?.standalone) return null;
  if (prefill?.archId !== undefined) return prefill.archId;
  const eligible = architectures.find(
    (arch) => arch.status === "active" && Boolean(arch.storage_root_name && arch.base_rel_dir),
  );
  return eligible?.arch_id ?? architectures[0]?.arch_id ?? null;
}

function resolveDefaultStandaloneRoot(
  prefill: WeightCreatePrefill | null,
  settings: ModelSettings | undefined,
  writableRoots: readonly StorageRoot[],
): string | null {
  if (prefill?.storageRootName) return prefill.storageRootName;
  if (settings?.default_storage_root_name) return settings.default_storage_root_name;
  return writableRoots[0]?.name ?? null;
}

function buildEditWeightDraft(weight: ModelWeight): InitialWeightDraft {
  return {
    archId: weight.arch_id ?? null,
    storageRootName: weight.storage_root_name,
    baseRelDir: weight.base_rel_dir,
    name: weight.name,
    storageRelPath: weight.storage_rel_path,
    weightKind: weight.weight_kind,
    datasetIds: [...weight.dataset_ids],
    description: weight.description ?? "",
    status: weight.status,
  };
}

function buildInitialWeightDraft(
  mode: "create" | "edit",
  weight: ModelWeight | null,
  prefill: WeightCreatePrefill | null,
  architectures: readonly ModelArchitecture[],
  writableRoots: readonly StorageRoot[],
  settings: ModelSettings | undefined,
): InitialWeightDraft {
  if (mode === "edit" && weight) {
    return buildEditWeightDraft(weight);
  }
  const relPath = prefill?.storageRelPath ?? "";
  return {
    archId: resolveDefaultCreateArchId(prefill, architectures),
    storageRootName: resolveDefaultStandaloneRoot(prefill, settings, writableRoots),
    baseRelDir: prefill?.baseRelDir ?? settings?.default_base_rel_dir ?? "",
    name: prefill?.name ?? relPath,
    storageRelPath: relPath,
    weightKind: "other",
    datasetIds: [],
    description: "",
    status: "active",
  };
}

function validateCreateWeightDraft(params: {
  readonly name: string;
  readonly archId: number | null;
  readonly storageRootName: string | null;
  readonly storageRelPath: string;
}): string | null {
  if (!params.name.trim()) return "请填写权重名称。";
  if (params.archId === null && !params.storageRootName) {
    return "请选择独立模型的权重存储根。";
  }
  if (!params.storageRelPath.trim()) {
    return "请填写一级权重相对目录名（例如 Qwen3-VL-4B-Instruct 或 ckpt_v2_20261205）。";
  }
  return null;
}

const DATASET_SEARCH_LIMIT = 50;
const DATASET_SEARCH_DEBOUNCE_MS = 200;

interface RemoteDatasetSelectResult {
  readonly options: { value: string; label: string }[];
  readonly loading: boolean;
  readonly onSearch: (raw: string) => void;
  readonly recordSelection: (nextIds: readonly string[]) => void;
}

function useRemoteDatasetSelectOptions(
  selectedIds: readonly string[],
  initialDatasetNames?: Readonly<Record<string, string>>,
): RemoteDatasetSelectResult {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const [keyword, setKeyword] = useState("");
  const [knownLabels, setKnownLabels] = useState<Record<string, string>>(() => {
    const initial: Record<string, string> = {};
    for (const [id, name] of Object.entries(initialDatasetNames ?? {})) {
      if (id && name) initial[id] = `${name} (${id})`;
    }
    return initial;
  });
  const timerRef = useRef<number | undefined>(undefined);
  useEffect(
    () => () => {
      window.clearTimeout(timerRef.current);
    },
    [],
  );

  const datasetsQuery = useQuery({
    queryKey: ["models", identity.data?.account_id, "dataset-options", keyword],
    enabled: !!identity.data,
    queryFn: ({ signal }) =>
      listDatasets({
        client,
        payload: { q: keyword || undefined, limit: DATASET_SEARCH_LIMIT, offset: 0 },
        signal,
      }),
    placeholderData: (previous) => previous,
    staleTime: 60_000,
    retry: false,
    refetchOnWindowFocus: false,
  });

  const currentItems = datasetsQuery.data?.items;
  const [syncedItems, setSyncedItems] = useState<typeof currentItems>(undefined);
  if (currentItems && currentItems !== syncedItems) {
    setSyncedItems(currentItems);
    const additions: Record<string, string> = {};
    for (const item of currentItems) {
      if (item.dataset_id) {
        const label = `${item.name} (${item.dataset_id})`;
        if (knownLabels[item.dataset_id] !== label) additions[item.dataset_id] = label;
      }
    }
    if (Object.keys(additions).length > 0) {
      setKnownLabels((prev) => ({ ...prev, ...additions }));
    }
  }

  const currentIds = new Set(
    (currentItems ?? []).flatMap((item) => (item.dataset_id ? [item.dataset_id] : [])),
  );
  const unresolvedIds = selectedIds.filter(
    (id) => Boolean(id) && !currentIds.has(id) && !knownLabels[id],
  );
  const resolvedMissingQuery = useQuery({
    queryKey: ["models", identity.data?.account_id, "dataset-resolve", unresolvedIds],
    enabled: !!identity.data && !datasetsQuery.isPending && unresolvedIds.length > 0,
    queryFn: async ({ signal }) => {
      const pages = await Promise.all(
        unresolvedIds.slice(0, 20).map((id) =>
          listDatasets({
            client,
            payload: { q: id, limit: DATASET_SEARCH_LIMIT, offset: 0 },
            signal,
          }),
        ),
      );
      const found: Record<string, string> = {};
      for (const page of pages) {
        for (const item of page.items) {
          if (item.dataset_id) found[item.dataset_id] = `${item.name} (${item.dataset_id})`;
        }
      }
      return found;
    },
    staleTime: 60_000,
    retry: false,
    refetchOnWindowFocus: false,
  });

  const remoteOptions = (currentItems ?? [])
    .filter((item): item is typeof item & { dataset_id: string } => Boolean(item.dataset_id))
    .map((item) => ({
      value: item.dataset_id,
      label: `${item.name} (${item.dataset_id})`,
    }));

  const preservedSelectedOptions = selectedIds
    .filter((id) => !remoteOptions.some((opt) => opt.value === id))
    .map((id) => ({
      value: id,
      label: knownLabels[id] ?? resolvedMissingQuery.data?.[id] ?? id,
    }));

  function handleSearch(raw: string): void {
    window.clearTimeout(timerRef.current);
    const trimmed = raw.trim();
    if (!trimmed) {
      setKeyword("");
      return;
    }
    timerRef.current = window.setTimeout(() => {
      setKeyword(trimmed);
    }, DATASET_SEARCH_DEBOUNCE_MS);
  }

  function recordSelection(nextIds: readonly string[]): void {
    const updates: Record<string, string> = {};
    for (const opt of remoteOptions) {
      if (nextIds.includes(opt.value)) updates[opt.value] = opt.label;
    }
    if (Object.keys(updates).length > 0) {
      setKnownLabels((prev) => ({ ...prev, ...updates }));
    }
  }

  return {
    options: [...preservedSelectedOptions, ...remoteOptions],
    loading: datasetsQuery.isFetching || resolvedMissingQuery.isFetching,
    onSearch: handleSearch,
    recordSelection,
  };
}

function WeightFormBody({
  mode,
  weight,
  prefill,
  architectures,
  storageRoots = [],
  settings,
  onClose,
  onSaved,
}: WeightFormModalProps): ReactElement {
  const createMutation = useCreateModelWeight();
  const updateMutation = useUpdateModelWeight();
  const busy = createMutation.isPending || updateMutation.isPending;
  const activeError = mode === "create" ? createMutation.error : updateMutation.error;
  const writableRoots = storageRoots.filter(isWritableWeightRoot);

  const initial = buildInitialWeightDraft(
    mode,
    weight,
    prefill,
    architectures,
    writableRoots,
    settings,
  );
  const [archId, setArchId] = useState<number | null>(initial.archId);
  const [storageRootName, setStorageRootName] = useState<string | null>(initial.storageRootName);
  const [baseRelDir, setBaseRelDir] = useState<string>(initial.baseRelDir);
  const [name, setName] = useState<string>(initial.name);
  const [storageRelPath, setStorageRelPath] = useState<string>(initial.storageRelPath);
  const [weightKind, setWeightKind] = useState<WeightKind>(initial.weightKind);
  const [datasetIds, setDatasetIds] = useState<string[]>(initial.datasetIds);
  const [description, setDescription] = useState<string>(initial.description);
  const [status, setStatus] = useState<WeightStatus>(initial.status);

  const [validationError, setValidationError] = useState<string | null>(null);
  const [createdWeight, setCreatedWeight] = useState<ModelWeight | null>(null);
  const [copiedPath, setCopiedPath] = useState(false);

  const datasetSelect = useRemoteDatasetSelectOptions(datasetIds, weight?.dataset_names);

  const selectedArch = architectures.find((item) => item.arch_id === archId) ?? null;

  async function handleCopyPath(pathText: string): Promise<void> {
    await copyTextToClipboard(pathText);
    setCopiedPath(true);
  }

  function handleSubmit(): void {
    if (mode === "create") {
      const err = validateCreateWeightDraft({ name, archId, storageRootName, storageRelPath });
      setValidationError(err);
      if (err) return;
      const payload =
        archId === null
          ? {
              arch_id: null,
              storage_root_name: storageRootName,
              base_rel_dir: baseRelDir.trim() || null,
              name: name.trim(),
              storage_rel_path: storageRelPath.trim(),
              weight_kind: weightKind,
              dataset_ids: datasetIds,
              description: description.trim() || null,
            }
          : {
              arch_id: archId,
              name: name.trim(),
              storage_rel_path: storageRelPath.trim(),
              weight_kind: weightKind,
              dataset_ids: datasetIds,
              description: description.trim() || null,
            };
      createMutation.mutate(payload, {
        onSuccess: (created) => {
          setCreatedWeight(created);
          onSaved(created, "create");
        },
      });
      return;
    }
    if (!name.trim()) {
      setValidationError("请填写权重名称。");
      return;
    }
    if (!weight) return;
    setValidationError(null);
    updateMutation.mutate(
      {
        weightId: weight.weight_id,
        payload: {
          arch_id: archId,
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
        writableRoots={writableRoots}
        archId={archId}
        storageRootName={storageRootName}
        baseRelDir={baseRelDir}
        storageRelPath={storageRelPath}
        selectedArch={selectedArch}
        busy={busy}
        copiedPath={copiedPath}
        onArchChange={setArchId}
        onStorageRootChange={setStorageRootName}
        onBaseRelDirChange={setBaseRelDir}
        onRelPathChange={setStorageRelPath}
        onCopy={(pathText) => {
          void handleCopyPath(pathText);
        }}
      />

      <div className="models-soft-panel">
        <div className="models-panel-title-block">
          <Typography.Text strong>权重信息与关联数据集</Typography.Text>
          <span className="models-sub-caption">
            记录名称、用途类型、关联训练数据集及说明，便于后续追溯
          </span>
        </div>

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
            mode="multiple"
            virtual={false}
            showSearch={{
              filterOption: false,
              optionFilterProp: "label",
              onSearch: datasetSelect.onSearch,
            }}
            value={datasetIds}
            disabled={busy}
            loading={datasetSelect.loading}
            options={datasetSelect.options}
            notFoundContent={datasetSelect.loading ? "正在搜索数据集…" : "未找到匹配的数据集"}
            placeholder="搜索数据集名称或 ID 并选择"
            onChange={(next) => {
              datasetSelect.recordSelection(next);
              setDatasetIds(next);
            }}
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
      </div>

      <div className="models-modal-footer">
        <Button disabled={busy} onClick={onClose}>
          取消
        </Button>
        <Button type="primary" loading={busy} onClick={handleSubmit}>
          {mode === "create" ? "提交登记 / 占位" : "保存权重信息"}
        </Button>
      </div>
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
  const relPath = createdWeight.base_rel_dir
    ? `${createdWeight.base_rel_dir}/${createdWeight.storage_rel_path}`
    : createdWeight.storage_rel_path;
  const fullPath = createdWeight.full_disk_path ?? `${createdWeight.storage_root_name}:${relPath}`;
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
      <div className="models-modal-footer">
        <Button type="primary" onClick={onClose}>
          完成
        </Button>
      </div>
    </div>
  );
}

function WeightLocationSection(props: {
  readonly mode: "create" | "edit";
  readonly weight: ModelWeight | null;
  readonly prefill: WeightCreatePrefill | null;
  readonly architectures: readonly ModelArchitecture[];
  readonly writableRoots: readonly StorageRoot[];
  readonly archId: number | null;
  readonly storageRootName: string | null;
  readonly baseRelDir: string;
  readonly storageRelPath: string;
  readonly selectedArch: ModelArchitecture | null;
  readonly busy: boolean;
  readonly copiedPath: boolean;
  readonly onArchChange: (id: number | null) => void;
  readonly onStorageRootChange: (rootName: string | null) => void;
  readonly onBaseRelDirChange: (baseDir: string) => void;
  readonly onRelPathChange: (relPath: string) => void;
  readonly onCopy: (pathText: string) => void;
}): ReactElement {
  if (props.mode === "edit" && props.weight) {
    return (
      <WeightEditLocationSection
        weight={props.weight}
        architectures={props.architectures}
        archId={props.archId}
        busy={props.busy}
        copiedPath={props.copiedPath}
        onArchChange={props.onArchChange}
        onCopy={props.onCopy}
      />
    );
  }
  return <WeightCreateLocationSection {...props} />;
}

function WeightEditLocationSection({
  weight,
  architectures,
  archId,
  busy,
  copiedPath,
  onArchChange,
  onCopy,
}: {
  readonly weight: ModelWeight;
  readonly architectures: readonly ModelArchitecture[];
  readonly archId: number | null;
  readonly busy: boolean;
  readonly copiedPath: boolean;
  readonly onArchChange: (id: number | null) => void;
  readonly onCopy: (pathText: string) => void;
}): ReactElement {
  return (
    <div className="models-soft-panel">
      <div className="models-panel-head">
        <Typography.Text strong>位置、归属与磁盘状态</Typography.Text>
        <Space wrap size="small">
          <Tag className="models-mono">{weight.arch_name ?? "独立模型（不绑定架构）"}</Tag>
          <WeightDiskStatusTag status={weight.disk_status} />
          <Tag className="models-mono">大小：{formatBytes(weight.size_bytes)}</Tag>
        </Space>
      </div>
      {weight.full_disk_path && (
        <div className="models-sub-card">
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
        </div>
      )}
      <div className="models-field">
        <label htmlFor="weight-arch-select" className="models-field-label">
          归属模型架构（仅修改台账归属分类，绝不移动磁盘实际目录）
        </label>
        <Select<ArchSelectValue>
          id="weight-arch-select"
          aria-label="所属模型架构"
          virtual={false}
          value={archId === null ? STANDALONE_ARCH_VALUE : archId}
          disabled={busy}
          options={[
            {
              value: STANDALONE_ARCH_VALUE,
              label: "独立模型（不绑定架构，如 Qwen / FLUX / SAM）",
            },
            ...architectures.map((arch) => ({
              value: arch.arch_id,
              label: `${arch.name} (${arch.slug})`,
              disabled: arch.status !== "active" && arch.arch_id !== weight.arch_id,
            })),
          ]}
          onChange={(next) => {
            onArchChange(next === STANDALONE_ARCH_VALUE ? null : next);
          }}
        />
      </div>
    </div>
  );
}

function computeCreateParentPath(params: {
  readonly archId: number | null;
  readonly writableRoots: readonly StorageRoot[];
  readonly storageRootName: string | null;
  readonly baseRelDir: string;
  readonly selectedArch: ModelArchitecture | null;
}): string | null {
  if (params.archId !== null) {
    return params.selectedArch?.full_weights_path ?? null;
  }
  const selectedRoot = params.writableRoots.find((root) => root.name === params.storageRootName);
  if (!selectedRoot) return null;
  const trimmedBase = params.baseRelDir.trim();
  return trimmedBase ? `${selectedRoot.path}/${trimmedBase}` : selectedRoot.path;
}

function StandaloneCreateFields({
  prefill,
  writableRoots,
  storageRootName,
  baseRelDir,
  busy,
  onStorageRootChange,
  onBaseRelDirChange,
}: {
  readonly prefill: WeightCreatePrefill | null;
  readonly writableRoots: readonly StorageRoot[];
  readonly storageRootName: string | null;
  readonly baseRelDir: string;
  readonly busy: boolean;
  readonly onStorageRootChange: (rootName: string | null) => void;
  readonly onBaseRelDirChange: (baseDir: string) => void;
}): ReactElement {
  return (
    <div className="models-form-grid">
      <div className="models-field">
        <label htmlFor="weight-standalone-root" className="models-field-label">
          权重存储根
        </label>
        <Select<string>
          id="weight-standalone-root"
          aria-label="独立模型权重存储根"
          virtual={false}
          value={storageRootName ?? undefined}
          disabled={busy || Boolean(prefill?.storageRootName)}
          placeholder="选择可写权重存储根"
          options={writableRoots.map((root) => ({
            value: root.name,
            label: `${root.name} (${root.path})`,
          }))}
          onChange={(next) => {
            onStorageRootChange(next);
          }}
        />
      </div>
      <div className="models-field">
        <label htmlFor="weight-standalone-basedir" className="models-field-label">
          分类子目录（可选）
        </label>
        <Input
          id="weight-standalone-basedir"
          aria-label="分类子目录"
          value={baseRelDir}
          disabled={busy || prefill?.baseRelDir !== undefined}
          maxLength={512}
          placeholder="例如 qwen、flux、sam（留空表示存放在存储根顶层）"
          onChange={(event) => {
            onBaseRelDirChange(event.target.value);
          }}
        />
      </div>
    </div>
  );
}

function WeightCreateLocationSection({
  prefill,
  architectures,
  writableRoots,
  archId,
  storageRootName,
  baseRelDir,
  storageRelPath,
  selectedArch,
  busy,
  onArchChange,
  onStorageRootChange,
  onBaseRelDirChange,
  onRelPathChange,
}: {
  readonly prefill: WeightCreatePrefill | null;
  readonly architectures: readonly ModelArchitecture[];
  readonly writableRoots: readonly StorageRoot[];
  readonly archId: number | null;
  readonly storageRootName: string | null;
  readonly baseRelDir: string;
  readonly storageRelPath: string;
  readonly selectedArch: ModelArchitecture | null;
  readonly busy: boolean;
  readonly onArchChange: (id: number | null) => void;
  readonly onStorageRootChange: (rootName: string | null) => void;
  readonly onBaseRelDirChange: (baseDir: string) => void;
  readonly onRelPathChange: (relPath: string) => void;
}): ReactElement {
  const parentPath = computeCreateParentPath({
    archId,
    writableRoots,
    storageRootName,
    baseRelDir,
    selectedArch,
  });
  const archDisabled = busy || Boolean(prefill?.archId) || Boolean(prefill?.standalone);

  return (
    <div className="models-soft-panel">
      <div className="models-panel-title-block">
        <Typography.Text strong>位置与架构归属</Typography.Text>
        <span className="models-sub-caption">
          机器人训练权重请选择对应架构；Qwen、FLUX、SAM
          等通用或工具模型请选择「独立模型（不绑定架构）」
        </span>
      </div>
      <div className="models-form-grid">
        <div className="models-field">
          <label htmlFor="weight-arch-select" className="models-field-label">
            所属模型架构 / 归属方式
          </label>
          <Select<ArchSelectValue>
            id="weight-arch-select"
            aria-label="所属模型架构"
            virtual={false}
            value={archId === null ? STANDALONE_ARCH_VALUE : archId}
            disabled={archDisabled}
            options={[
              {
                value: STANDALONE_ARCH_VALUE,
                label: "独立模型（不绑定架构，如 Qwen / FLUX / SAM）",
              },
              ...architectures.map((arch) => ({
                value: arch.arch_id,
                label: `${arch.name} (${arch.slug})`,
                disabled: !arch.storage_root_name || !arch.base_rel_dir,
              })),
            ]}
            onChange={(next) => {
              onArchChange(next === STANDALONE_ARCH_VALUE ? null : next);
            }}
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
            placeholder={
              archId === null ? "例如 Qwen3-VL-4B-Instruct" : "例如 lingbot_v2_pretrain_001"
            }
            onChange={(event) => {
              onRelPathChange(event.target.value);
            }}
          />
        </div>
      </div>

      {archId === null && (
        <StandaloneCreateFields
          prefill={prefill}
          writableRoots={writableRoots}
          storageRootName={storageRootName}
          baseRelDir={baseRelDir}
          busy={busy}
          onStorageRootChange={onStorageRootChange}
          onBaseRelDirChange={onBaseRelDirChange}
        />
      )}

      {parentPath && (
        <div className="models-sub-card">
          <span className="models-kv-label">目标父目录</span>
          <span className="models-mono">{parentPath}</span>
        </div>
      )}
    </div>
  );
}
