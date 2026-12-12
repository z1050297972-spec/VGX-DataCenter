// 存储盘同步审阅抽屉内部子面板（Platform v2 F1）：承载 6 组差异面板与内联忽略路径管理，控制主抽屉复杂度。
import { useMemo, useState, type ReactElement } from "react";
import {
  Alert,
  Button,
  Checkbox,
  Flex,
  Input,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  type TablePaginationConfig,
} from "antd";
import { toFailureView } from "../api/problems";
import type { ScanIgnoreEntry } from "../api/storage";
import {
  DATA_ORIGINS,
  type ContainerMode,
  type ExistingUpdateCandidate,
  type NewDatasetCandidate,
  type PathMigrationCandidate,
  type RenameCandidate,
  type RenameMode,
  type ScanDiagnosticItem,
  type SuspectedRemovalCandidate,
  type SyncDataOrigin,
  type UnregisteredNavCandidate,
} from "../api/storageSync";
import { DiagnosticCard } from "../DiagnosticCard";
import {
  useAddStorageScanIgnore,
  useRemoveStorageScanIgnore,
  useStorageScanIgnores,
} from "../storage/queries";
import { formatDateTime } from "../time";
import {
  DIAGNOSTIC_CATEGORY_COLORS,
  DIAGNOSTIC_CATEGORY_LABELS,
  diagnosticItemKey,
  EXISTING_UPDATE_KIND_COLORS,
  EXISTING_UPDATE_KIND_LABELS,
  formatDetectedFormat,
  validateDatasetEntryName,
  type SyncReviewDraft,
} from "./storageSyncState";

/** 疑似整库移除顶部强制展示的安全声明原文。 */
export const SUSPECTED_REMOVAL_SAFETY_STATEMENT =
  "勾选确认后仅将导航入口安全移入 已移除/<dataset_id>_<名称>/，绝对不会删除磁盘上的任何真实文件，且原数据集编号永不复用";

const CONTAINER_MODE_OPTIONS: { readonly value: ContainerMode; readonly label: string }[] = [
  { value: "merged", label: "合并为单库" },
  { value: "split", label: "拆分为独立库" },
];

const RENAME_MODE_OPTIONS: { readonly value: RenameMode; readonly label: string }[] = [
  { value: "rename", label: "原地改名替换（锁定编号）" },
  { value: "split_new_and_remove", label: "拆为独立新建+移除" },
];

const DATA_ORIGIN_OPTIONS = DATA_ORIGINS.map((origin) => ({ value: origin, label: origin }));

// 同步审阅各表统一启用有界分页，单页不超过 50 行时隐藏分页器，500+ 候选行时杜绝全量 DOM 挂载卡顿。
const SYNC_TABLE_PAGINATION: TablePaginationConfig = {
  defaultPageSize: 50,
  showSizeChanger: true,
  pageSizeOptions: [20, 50, 100],
  hideOnSinglePage: true,
};

function validateIgnoreRelPath(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return "请输入要忽略的相对路径。";
  if (trimmed.startsWith("/") || trimmed.includes("\\")) {
    return "请填写不以 / 开头的相对 POSIX 路径，且不能包含反斜杠。";
  }
  const parts = trimmed.split("/").filter((part) => part.length > 0);
  if (parts.some((part) => part === "." || part === "..")) {
    return "相对路径不能包含 . 或 .. 段。";
  }
  return null;
}

/** 抽屉顶栏展开的内联扫描忽略路径管理面板（复用 storage_scan_ignores 接口）。 */
export function StorageSyncIgnoreManager(props: {
  readonly rootNames: readonly string[];
  readonly onClose: () => void;
  readonly onRuleAdded?: (rootName: string, relPath: string) => void;
}): ReactElement {
  const [chosenRoot, setChosenRoot] = useState<string | null>(null);
  const activeRoot =
    chosenRoot && props.rootNames.includes(chosenRoot) ? chosenRoot : (props.rootNames[0] ?? null);
  const [relPath, setRelPath] = useState("");
  const [validationError, setValidationError] = useState<string | null>(null);

  const ignoresQuery = useStorageScanIgnores(activeRoot);
  const addIgnore = useAddStorageScanIgnore();
  const removeIgnore = useRemoveStorageScanIgnore();

  function handleAdd(): void {
    if (!activeRoot) return;
    const error = validateIgnoreRelPath(relPath);
    if (error) {
      setValidationError(error);
      return;
    }
    const normalizedRelPath = relPath.trim();
    setValidationError(null);
    addIgnore.mutate(
      { name: activeRoot, payload: { rel_path: normalizedRelPath } },
      {
        onSuccess: () => {
          setRelPath("");
          props.onRuleAdded?.(activeRoot, normalizedRelPath);
        },
      },
    );
  }

  const actionError = addIgnore.error ?? removeIgnore.error;

  return (
    <section className="storage-sync-ignore-panel" aria-label="管理忽略路径">
      <Flex justify="space-between" align="center" wrap gap="small">
        <Typography.Text strong>管理忽略路径（按存储盘查看、新增与移除）</Typography.Text>
        <Button size="small" onClick={props.onClose}>
          收起忽略管理
        </Button>
      </Flex>
      {props.rootNames.length === 0 ? (
        <Alert type="info" showIcon title="当前暂无可管理的存储盘" />
      ) : (
        <>
          <Flex gap="small" wrap align="center">
            <Select<string>
              virtual={false}
              aria-label="选择要管理忽略路径的存储盘"
              style={{ minWidth: 180 }}
              value={activeRoot ?? undefined}
              options={props.rootNames.map((name) => ({ value: name, label: name }))}
              onChange={(next) => {
                setChosenRoot(next);
                setValidationError(null);
              }}
            />
            <Input
              aria-label="新增忽略相对路径"
              className="storage-sync-ignore-input"
              placeholder="输入相对路径，例如 tmp_backup 或 raw/broken"
              value={relPath}
              onChange={(event) => {
                setRelPath(event.target.value);
                setValidationError(null);
              }}
            />
            <Button type="primary" size="small" loading={addIgnore.isPending} onClick={handleAdd}>
              新增忽略
            </Button>
          </Flex>
          {validationError && <Alert type="warning" showIcon title={validationError} />}
          {ignoresQuery.error && <DiagnosticCard failure={toFailureView(ignoresQuery.error)} />}
          {actionError && <DiagnosticCard failure={toFailureView(actionError)} />}
          <Table<ScanIgnoreEntry>
            size="small"
            scroll={{ x: "max-content" }}
            rowKey="ignore_id"
            pagination={SYNC_TABLE_PAGINATION}
            loading={ignoresQuery.isFetching}
            dataSource={ignoresQuery.data?.items}
            locale={{ emptyText: "该存储盘暂无扫描忽略路径" }}
            columns={[
              { title: "相对路径", dataIndex: "rel_path", className: "storage-sync-path" },
              {
                title: "创建时间",
                render: (_, row) => formatDateTime(row.created_at),
              },
              {
                title: "操作",
                render: (_, row) => (
                  <Button
                    danger
                    size="small"
                    aria-label={`移除忽略 ${row.rel_path}`}
                    loading={
                      removeIgnore.isPending && removeIgnore.variables.ignoreId === row.ignore_id
                    }
                    onClick={() => {
                      if (!activeRoot) return;
                      removeIgnore.mutate({ name: activeRoot, ignoreId: row.ignore_id });
                    }}
                  >
                    移除
                  </Button>
                ),
              },
            ]}
          />
        </>
      )}
    </section>
  );
}

/** 组 1：待新建数据集（支持编辑名称、批量/单条来源覆盖、同构多子集容器拆合与行内加入忽略）。 */
export function NewDatasetsPanel(props: {
  readonly items: readonly NewDatasetCandidate[];
  readonly draft: SyncReviewDraft;
  readonly disabled: boolean;
  readonly ignoringItemId: string | null;
  readonly onToggle: (itemId: string, checked: boolean) => void;
  readonly onChangeName: (itemId: string, name: string) => void;
  readonly onChangeOrigin: (itemId: string, origin: SyncDataOrigin) => void;
  readonly onChangeContainerMode: (itemId: string, mode: ContainerMode) => void;
  readonly onIgnoreItem: (item: NewDatasetCandidate) => void;
}): ReactElement {
  return (
    <div className="storage-sync-group-wrap">
      <Table<NewDatasetCandidate>
        size="small"
        scroll={{ x: "max-content" }}
        rowKey="item_id"
        pagination={SYNC_TABLE_PAGINATION}
        dataSource={props.items}
        locale={{ emptyText: "本次扫描未发现待新建数据集" }}
        columns={[
          {
            title: "勾选",
            width: 56,
            render: (_, row) => {
              const isIgnored = props.draft.ignoredNewIds.has(row.item_id);
              return (
                <Checkbox
                  aria-label={`选择新增 ${row.suggested_name}`}
                  checked={props.draft.selectedIds.has(row.item_id)}
                  disabled={props.disabled || isIgnored}
                  onChange={(event) => {
                    props.onToggle(row.item_id, event.target.checked);
                  }}
                />
              );
            },
          },
          {
            title: "存储盘与相对路径",
            render: (_, row) => (
              <div className="storage-sync-cell-stack">
                <Space size="small" wrap>
                  <Tag>{row.storage_root_name}</Tag>
                  <span className="storage-sync-path">{row.rel_path}</span>
                </Space>
                {row.reason.length > 0 && (
                  <Typography.Text type="secondary" className="storage-sync-meta-text">
                    {row.reason}
                  </Typography.Text>
                )}
              </div>
            ),
          },
          {
            title: "格式与统计",
            render: (_, row) => {
              const info = row.detected_format;
              const stats: string[] = [];
              if (info.total_episodes != null) stats.push(`${String(info.total_episodes)} 集`);
              if (info.total_frames != null) stats.push(`${String(info.total_frames)} 帧`);
              if (info.fps != null) stats.push(`${String(info.fps)} FPS`);
              if (info.robot_type != null && info.robot_type.length > 0) {
                stats.push(info.robot_type);
              }
              return (
                <div className="storage-sync-cell-stack">
                  <Space size="small" wrap>
                    <Tag>{formatDetectedFormat(info)}</Tag>
                    {info.has_lerobot_06_features && <Tag color="blue">LeRobot 0.6 特征</Tag>}
                  </Space>
                  {stats.length > 0 && (
                    <span className="storage-sync-meta-text">{stats.join(" · ")}</span>
                  )}
                </div>
              );
            },
          },
          {
            title: "入库名称与容器模式",
            render: (_, row) => {
              const mode = props.draft.containerModes[row.item_id] ?? row.default_container_mode;
              const nameValue = props.draft.itemNames[row.item_id] ?? row.suggested_name;
              const isSplit = row.is_container && mode === "split";
              const nameError =
                props.draft.selectedIds.has(row.item_id) && !isSplit
                  ? validateDatasetEntryName(nameValue)
                  : null;
              return (
                <div className="storage-sync-cell-stack">
                  <Input
                    size="small"
                    className="storage-sync-name-input"
                    aria-label={`数据集名称 ${row.suggested_name}`}
                    value={nameValue}
                    disabled={
                      props.disabled || isSplit || props.draft.ignoredNewIds.has(row.item_id)
                    }
                    status={nameError ? "error" : undefined}
                    onChange={(event) => {
                      props.onChangeName(row.item_id, event.target.value);
                    }}
                  />
                  {nameError && <Typography.Text type="danger">{nameError}</Typography.Text>}
                  {row.is_container && (
                    <Space size="small" wrap>
                      <Tag color="geekblue">多子集容器 · {row.sub_entries.length} 个子集</Tag>
                      <Select<ContainerMode>
                        size="small"
                        virtual={false}
                        aria-label={`容器模式 ${row.suggested_name}`}
                        style={{ minWidth: 132 }}
                        value={mode}
                        disabled={props.disabled || props.draft.ignoredNewIds.has(row.item_id)}
                        options={CONTAINER_MODE_OPTIONS}
                        onChange={(next) => {
                          props.onChangeContainerMode(row.item_id, next);
                        }}
                      />
                    </Space>
                  )}
                  {row.is_container && row.sub_entries.length > 0 && (
                    <span className="storage-sync-meta-text">
                      子集：{row.sub_entries.map((sub) => sub.name).join("、")}
                    </span>
                  )}
                </div>
              );
            },
          },
          {
            title: "数据来源",
            render: (_, row) => {
              const override = props.draft.itemOrigins[row.item_id];
              const effective = override ?? props.draft.batchDataOrigin;
              return (
                <div className="storage-sync-cell-stack">
                  <Select<SyncDataOrigin>
                    size="small"
                    virtual={false}
                    className="storage-sync-origin-select"
                    aria-label={`数据来源 ${row.suggested_name}`}
                    value={effective}
                    disabled={props.disabled || props.draft.ignoredNewIds.has(row.item_id)}
                    options={DATA_ORIGIN_OPTIONS}
                    onChange={(next) => {
                      props.onChangeOrigin(row.item_id, next);
                    }}
                  />
                  {override !== undefined && (
                    <Typography.Text type="secondary" className="storage-sync-meta-text">
                      单条已覆盖
                    </Typography.Text>
                  )}
                </div>
              );
            },
          },
          {
            title: "忽略操作",
            render: (_, row) => {
              const isIgnored = props.draft.ignoredNewIds.has(row.item_id);
              if (isIgnored) {
                return <Tag color="cyan">已加入忽略</Tag>;
              }
              return (
                <Button
                  size="small"
                  aria-label={`加入忽略 ${row.rel_path}`}
                  disabled={props.disabled}
                  loading={props.ignoringItemId === row.item_id}
                  onClick={() => {
                    props.onIgnoreItem(row);
                  }}
                >
                  加入忽略
                </Button>
              );
            },
          },
        ]}
      />
    </div>
  );
}

/** 组 2：同根改名 / 替换（默认锁定原 dataset_id 并原样保留全部人工标注）。 */
export function RenamesPanel(props: {
  readonly items: readonly RenameCandidate[];
  readonly draft: SyncReviewDraft;
  readonly disabled: boolean;
  readonly onToggle: (itemId: string, checked: boolean) => void;
  readonly onChangeMode: (itemId: string, mode: RenameMode) => void;
}): ReactElement {
  return (
    <div className="storage-sync-group-wrap">
      <Alert
        type="info"
        showIcon
        title="同根原地改名替换将锁定保留原 dataset_id，人工标注（数据集信息.json、来源.json 与分类标签）原样保留。"
      />
      <Table<RenameCandidate>
        size="small"
        scroll={{ x: "max-content" }}
        rowKey="item_id"
        pagination={SYNC_TABLE_PAGINATION}
        dataSource={props.items}
        locale={{ emptyText: "本次扫描未发现同根改名或替换项" }}
        columns={[
          {
            title: "勾选",
            width: 56,
            render: (_, row) => (
              <Checkbox
                aria-label={`选择改名替换 ${row.dataset_id}`}
                checked={props.draft.selectedIds.has(row.item_id)}
                disabled={props.disabled}
                onChange={(event) => {
                  props.onToggle(row.item_id, event.target.checked);
                }}
              />
            ),
          },
          {
            title: "锁定保留数据集",
            render: (_, row) => (
              <div className="storage-sync-cell-stack">
                <Space size="small" wrap>
                  <Tag color="blue">{row.dataset_id}</Tag>
                  <Typography.Text strong>{row.existing_dataset_name}</Typography.Text>
                  <Tag>{row.storage_root_name}</Tag>
                </Space>
                <span className="storage-sync-meta-text">
                  人工标注原样保留 · 相似度 {Math.round(row.similarity_score * 100)}%
                </span>
              </div>
            ),
          },
          {
            title: "原路径 → 新路径",
            render: (_, row) => (
              <div className="storage-sync-cell-stack">
                <div className="storage-sync-arrow-line">
                  <span>{row.old_paths.join("、")}</span>
                  <span>→</span>
                  <strong>{row.new_abs_path}</strong>
                </div>
                <span className="storage-sync-meta-text">
                  新相对路径：{row.new_rel_path} · {formatDetectedFormat(row.detected_format)}
                  {row.match_reason.length > 0 ? ` · ${row.match_reason}` : ""}
                </span>
              </div>
            ),
          },
          {
            title: "处理方式",
            render: (_, row) => {
              const mode = props.draft.renameModes[row.item_id] ?? row.default_rename_mode;
              return (
                <Select<RenameMode>
                  size="small"
                  virtual={false}
                  aria-label={`改名模式 ${row.dataset_id}`}
                  style={{ minWidth: 200 }}
                  value={mode}
                  disabled={props.disabled}
                  options={RENAME_MODE_OPTIONS}
                  onChange={(next) => {
                    props.onChangeMode(row.item_id, next);
                  }}
                />
              );
            },
          },
        ]}
      />
    </div>
  );
}

/** 组 3：既有数据集变更（新增子集、元信息变化或部分链接丢失；人工标注不受影响）。 */
export function ExistingUpdatesPanel(props: {
  readonly items: readonly ExistingUpdateCandidate[];
  readonly draft: SyncReviewDraft;
  readonly disabled: boolean;
  readonly onToggle: (itemId: string, checked: boolean) => void;
}): ReactElement {
  return (
    <div className="storage-sync-group-wrap">
      <Alert
        type="info"
        showIcon
        title="仅增量刷新客观链接与嗅探元信息，既有数据集的人工标注（数据集信息.json 与来源.json）完全不受影响。"
      />
      <Table<ExistingUpdateCandidate>
        size="small"
        scroll={{ x: "max-content" }}
        rowKey="item_id"
        pagination={SYNC_TABLE_PAGINATION}
        dataSource={props.items}
        locale={{ emptyText: "本次扫描未发现既有数据集变更" }}
        columns={[
          {
            title: "勾选",
            width: 56,
            render: (_, row) => (
              <Checkbox
                aria-label={`选择既有变更 ${row.dataset_id}`}
                checked={props.draft.selectedIds.has(row.item_id)}
                disabled={props.disabled}
                onChange={(event) => {
                  props.onToggle(row.item_id, event.target.checked);
                }}
              />
            ),
          },
          {
            title: "数据集",
            render: (_, row) => (
              <div className="storage-sync-cell-stack">
                <Space size="small" wrap>
                  <Tag color="blue">{row.dataset_id}</Tag>
                  <Typography.Text strong>{row.dataset_name}</Typography.Text>
                  <Tag>{row.storage_root_name}</Tag>
                </Space>
                <span className="storage-sync-meta-text">{row.canonical_entry_path}</span>
              </div>
            ),
          },
          {
            title: "变更类型与明细",
            render: (_, row) => (
              <div className="storage-sync-cell-stack">
                <Space size="small" wrap>
                  {row.update_kinds.map((kind) => (
                    <Tag key={kind} color={EXISTING_UPDATE_KIND_COLORS[kind]}>
                      {EXISTING_UPDATE_KIND_LABELS[kind]}
                    </Tag>
                  ))}
                  <Tag>人工标注不受影响</Tag>
                </Space>
                {row.summary.length > 0 && <span>{row.summary}</span>}
                {row.added_subsets.length > 0 && (
                  <ul className="storage-sync-sublist">
                    {row.added_subsets.map((sub) => (
                      <li key={sub.sub_id}>
                        新增子集：{sub.name}（{sub.rel_path}）
                      </li>
                    ))}
                  </ul>
                )}
                {row.meta_changes.length > 0 && (
                  <ul className="storage-sync-sublist">
                    {row.meta_changes.map((change, index) => (
                      <li key={index}>元信息变化：{change}</li>
                    ))}
                  </ul>
                )}
                {row.missing_links.length > 0 && (
                  <ul className="storage-sync-sublist">
                    {row.missing_links.map((link, index) => (
                      <li key={index}>丢失链接：{link}</li>
                    ))}
                  </ul>
                )}
              </div>
            ),
          },
        ]}
      />
    </div>
  );
}

/** 组 4：F3 路径迁移折叠（批量修改存放路径 old_path → new_path）。 */
export function PathMigrationsPanel(props: {
  readonly items: readonly PathMigrationCandidate[];
  readonly draft: SyncReviewDraft;
  readonly disabled: boolean;
  readonly onToggle: (itemId: string, checked: boolean) => void;
}): ReactElement {
  return (
    <div className="storage-sync-group-wrap">
      <Table<PathMigrationCandidate>
        size="small"
        scroll={{ x: "max-content" }}
        rowKey="item_id"
        pagination={SYNC_TABLE_PAGINATION}
        dataSource={props.items}
        locale={{ emptyText: "本次扫描无待折叠的路径迁移项" }}
        columns={[
          {
            title: "勾选",
            width: 56,
            render: (_, row) => (
              <Checkbox
                aria-label={`选择路径迁移 ${row.dataset_id}`}
                checked={props.draft.selectedIds.has(row.item_id)}
                disabled={props.disabled}
                onChange={(event) => {
                  props.onToggle(row.item_id, event.target.checked);
                }}
              />
            ),
          },
          {
            title: "数据集与迁移单",
            render: (_, row) => (
              <div className="storage-sync-cell-stack">
                <Space size="small" wrap>
                  <Tag color="blue">{row.dataset_id}</Tag>
                  <Typography.Text strong>{row.dataset_name}</Typography.Text>
                  <Tag>{row.storage_root_name}</Tag>
                  <Tag color="purple">迁移单 #{row.migration_id}</Tag>
                </Space>
                {row.summary.length > 0 && (
                  <span className="storage-sync-meta-text">{row.summary}</span>
                )}
              </div>
            ),
          },
          {
            title: "批量修改存放路径（old_path → new_path）",
            render: (_, row) => (
              <div className="storage-sync-cell-stack">
                {row.old_paths.map((oldPath, index) => (
                  <div key={index} className="storage-sync-arrow-line">
                    <span>{oldPath}</span>
                    <span>→</span>
                    <strong>{row.new_paths[index] ?? row.new_root_path}</strong>
                  </div>
                ))}
              </div>
            ),
          },
        ]}
      />
    </div>
  );
}

/** 组 5：疑似整库移除（严格默认不勾选，必须由管理员在安全声明下手动逐项勾选）。 */
export function SuspectedRemovalsPanel(props: {
  readonly items: readonly SuspectedRemovalCandidate[];
  readonly draft: SyncReviewDraft;
  readonly disabled: boolean;
  readonly onToggle: (itemId: string, checked: boolean) => void;
}): ReactElement {
  return (
    <div className="storage-sync-group-wrap">
      <Alert
        type="warning"
        showIcon
        title="安全移入已移除声明（绝不删除磁盘真实文件）"
        description={SUSPECTED_REMOVAL_SAFETY_STATEMENT}
      />
      <Table<SuspectedRemovalCandidate>
        size="small"
        scroll={{ x: "max-content" }}
        rowKey="item_id"
        pagination={SYNC_TABLE_PAGINATION}
        dataSource={props.items}
        locale={{ emptyText: "本次扫描未发现疑似整库移除项" }}
        columns={[
          {
            title: "手动勾选",
            width: 84,
            render: (_, row) => (
              <Checkbox
                aria-label={`确认移入已移除 ${row.dataset_id}`}
                checked={props.draft.selectedIds.has(row.item_id)}
                disabled={props.disabled}
                onChange={(event) => {
                  props.onToggle(row.item_id, event.target.checked);
                }}
              />
            ),
          },
          {
            title: "数据集与涉及存储盘",
            render: (_, row) => (
              <div className="storage-sync-cell-stack">
                <Space size="small" wrap>
                  <Tag color="warning">{row.dataset_id}</Tag>
                  <Typography.Text strong>{row.dataset_name}</Typography.Text>
                  {row.storage_root_names.map((root) => (
                    <Tag key={root}>{root}</Tag>
                  ))}
                </Space>
                <span className="storage-sync-meta-text">
                  安全移入目标：{row.removed_target_dir}
                </span>
              </div>
            ),
          },
          {
            title: "确认消失的磁盘路径与说明",
            render: (_, row) => (
              <div className="storage-sync-cell-stack">
                {row.missing_paths.map((missing, index) => (
                  <span key={index} className="storage-sync-path">
                    {missing}
                  </span>
                ))}
                {row.reason.length > 0 && (
                  <span className="storage-sync-meta-text">{row.reason}</span>
                )}
              </div>
            ),
          },
        ]}
      />
    </div>
  );
}

interface DiagnosticRow {
  readonly key: string;
  readonly item: ScanDiagnosticItem;
}

const UNREGISTERED_ENTRY_KIND_LABELS: Record<UnregisteredNavCandidate["entry_kind"], string> = {
  directory: "目录",
  symlink: "软链接",
  file: "普通文件",
};

/** 整理未登记的目录和文件面板（默认不勾选，确认后经受控写入移入 已移除/）。 */
export function UnregisteredNavEntriesPanel(props: {
  readonly items: readonly UnregisteredNavCandidate[];
  readonly draft: SyncReviewDraft;
  readonly disabled: boolean;
  readonly onToggle: (itemId: string, checked: boolean) => void;
}): ReactElement {
  return (
    <div className="storage-sync-group-wrap">
      <Alert
        type="warning"
        showIcon
        title="如何整理未登记的目录和文件"
        description="勾选确认后将把导航层根目录下未登记的杂项目录或文件安全移入 已移除/，消除 TOP_LEVEL_UNREGISTERED 告警且不丢弃原内容。"
      />
      <Table<UnregisteredNavCandidate>
        size="small"
        scroll={{ x: "max-content" }}
        rowKey="item_id"
        pagination={SYNC_TABLE_PAGINATION}
        dataSource={props.items}
        locale={{ emptyText: "没有未登记的目录或文件" }}
        columns={[
          {
            title: "手动勾选",
            width: 84,
            render: (_, row) => (
              <Checkbox
                aria-label={`确认归档未登记条目 ${row.entry_name}`}
                checked={props.draft.selectedIds.has(row.item_id)}
                disabled={props.disabled}
                onChange={(event) => {
                  props.onToggle(row.item_id, event.target.checked);
                }}
              />
            ),
          },
          {
            title: "顶层条目名与类型",
            render: (_, row) => (
              <Space size="small" wrap>
                <Typography.Text strong className="storage-sync-path">
                  {row.entry_name}
                </Typography.Text>
                <Tag>{UNREGISTERED_ENTRY_KIND_LABELS[row.entry_kind]}</Tag>
              </Space>
            ),
          },
          {
            title: "安全移入目标",
            render: (_, row) => (
              <span className="storage-sync-path">{row.removed_target_path}</span>
            ),
          },
        ]}
      />
    </div>
  );
}

/** 组 6：诊断与跳过项（只读展示全部跳过原因；已忽略命中支持一键取消忽略）。 */
export function DiagnosticsPanel(props: {
  readonly items: readonly ScanDiagnosticItem[];
  readonly unignoredKeys: ReadonlySet<string>;
  readonly unignoringKey: string | null;
  readonly disabled: boolean;
  readonly onUnignore: (rowKey: string, item: ScanDiagnosticItem) => void;
}): ReactElement {
  const rows = useMemo<DiagnosticRow[]>(
    () =>
      props.items.map((item, index) => ({
        key: diagnosticItemKey(item, index),
        item,
      })),
    [props.items],
  );
  return (
    <div className="storage-sync-group-wrap">
      <Table<DiagnosticRow>
        size="small"
        scroll={{ x: "max-content" }}
        rowKey="key"
        pagination={SYNC_TABLE_PAGINATION}
        dataSource={rows}
        locale={{ emptyText: "本次扫描无额外诊断或跳过项" }}
        columns={[
          {
            title: "类别",
            width: 132,
            render: (_, row) => (
              <Tag color={DIAGNOSTIC_CATEGORY_COLORS[row.item.category]}>
                {DIAGNOSTIC_CATEGORY_LABELS[row.item.category]}
              </Tag>
            ),
          },
          {
            title: "存储盘与路径",
            render: (_, row) => (
              <div className="storage-sync-cell-stack">
                <Space size="small" wrap>
                  <Tag>{row.item.storage_root_name}</Tag>
                  {row.item.rel_path != null && row.item.rel_path.length > 0 && (
                    <span className="storage-sync-path">{row.item.rel_path}</span>
                  )}
                </Space>
                {row.item.abs_path != null &&
                  row.item.abs_path.length > 0 &&
                  row.item.abs_path !== row.item.rel_path && (
                    <span className="storage-sync-meta-text">{row.item.abs_path}</span>
                  )}
              </div>
            ),
          },
          {
            title: "原因与缺失项",
            render: (_, row) => (
              <div className="storage-sync-cell-stack">
                <span>{row.item.reason}</span>
                {row.item.detail != null && row.item.detail.length > 0 && (
                  <span className="storage-sync-meta-text">{row.item.detail}</span>
                )}
                {row.item.missing_items.length > 0 &&
                  !(row.item.detail?.includes("缺失") ?? false) && (
                    <span className="storage-sync-meta-text">
                      缺失：{row.item.missing_items.join("、")}
                    </span>
                  )}
              </div>
            ),
          },
          {
            title: "操作",
            width: 128,
            render: (_, row) => {
              if (row.item.category !== "ignored_hit" || !row.item.rel_path) {
                return <Typography.Text type="secondary">只读</Typography.Text>;
              }
              if (props.unignoredKeys.has(row.key)) {
                return <Tag color="green">已取消忽略</Tag>;
              }
              return (
                <Button
                  size="small"
                  aria-label={`取消忽略 ${row.item.rel_path}`}
                  disabled={props.disabled}
                  loading={props.unignoringKey === row.key}
                  onClick={() => {
                    props.onUnignore(row.key, row.item);
                  }}
                >
                  取消忽略
                </Button>
              );
            },
          },
        ]}
      />
    </div>
  );
}
