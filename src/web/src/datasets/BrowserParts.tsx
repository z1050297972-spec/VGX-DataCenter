import { useMemo, useState, type ReactElement } from "react";
import { useRouter } from "@tanstack/react-router";
import { Button, Space, Table, Tag } from "antd";
import type { components } from "../api/schema";
import type { DatasetList } from "../api/datasets";
import { exactBytes, formatBytes } from "./formatBytes";
import { formatDateTime } from "../time";

import { useDatasetFilterOptions } from "./queries";
import { classificationName, classificationTasks } from "./classificationLabels";
import { useBrowserActions } from "./browserState";
import { BatchClassificationModal } from "./BatchClassificationModal";

type Size = components["schemas"]["DatasetSize"];

/**
 * 显示统计值和统计时间，未知值不当成零。
 * @param props - size 为服务端字节数及其来源，不自行重算。
 * @param props.size - 服务端字节值、来源与统计时刻。
 * @returns 可见大小和来源。
 * @throws 无。
 * @sideEffects 无。
 * @timeSemantics 统计值显示原统计时刻，转换为浏览器本地时间。
 */
export function DatasetSizeLabel(props: {
  /** 服务端单入口或数据集大小。 */ size: Size;
}): ReactElement {
  return (
    <span
      title={
        [
          exactBytes(props.size.display_bytes),
          props.size.size_checked_at ? formatDateTime(props.size.size_checked_at) : undefined,
        ]
          .filter((part) => part !== undefined)
          .join(" · ") || undefined
      }
    >
      {props.size.display_bytes === null ? "未统计" : formatBytes(props.size.display_bytes)}
    </span>
  );
}

function reconcilePageSelection(
  prevSelected: ReadonlyMap<string, string>,
  pageItems: DatasetList["items"],
  nextPageKeys: readonly string[],
): Map<string, string> {
  const nextKeySet = new Set(nextPageKeys);
  const nextMap = new Map(prevSelected);
  for (const item of pageItems) {
    if (!item.dataset_id || !item.canonical_entry_path) continue;
    if (nextKeySet.has(item.dataset_id)) {
      nextMap.set(item.dataset_id, item.name);
    } else {
      nextMap.delete(item.dataset_id);
    }
  }
  return nextMap;
}

interface ListProps {
  /** 服务端当前页，total 是去重数据集数量。 */ data: DatasetList;
  /** 用户打开一个入口时调用。 */ onOpen: (path: string) => void;
  /** 用户翻页时给出从零开始的偏移。 */ onPage: (offset: number) => void;
}
/**
 * 显示去重数据集列表及有界分页。
 * @param props - 列表、打开入口和翻页回调。
 * @returns 名称、中文场景与任务、导航型号、大小、原文件型号标签和 FPS 表格。
 * @throws 无。
 * @sideEffects 点击通过回调改变路由，不自动预加载详情。
 * @timeSemantics 仅展示服务端索引快照。
 */
interface BatchSelectionMemory {
  readonly batchMode: boolean;
  readonly selectedNamesById: ReadonlyMap<string, string>;
}

// 按路由实例保留批量模式与跨页已选映射，防止翻页期间 query.list.data 过渡重挂载冲掉前序页选择。
const batchSelectionByRouter = new WeakMap<object, BatchSelectionMemory>();

export function DatasetListTable(props: ListProps): ReactElement {
  const router = useRouter();
  const { search, filter } = useBrowserActions();
  const vocabulary = useDatasetFilterOptions().data;
  const [batchMode, setBatchModeState] = useState(
    () => batchSelectionByRouter.get(router)?.batchMode ?? false,
  );
  // 维护跨分页 dataset_id -> display_name 映射，翻页不丢前序页已勾选的数据集。
  const [selectedNamesById, setSelectedNamesByIdState] = useState<ReadonlyMap<string, string>>(
    () => batchSelectionByRouter.get(router)?.selectedNamesById ?? new Map(),
  );
  const [modalOpen, setModalOpen] = useState(false);

  function updateSelectionState(
    nextBatchMode: boolean,
    nextMap: ReadonlyMap<string, string>,
  ): void {
    setBatchModeState(nextBatchMode);
    setSelectedNamesByIdState(nextMap);
    if (!nextBatchMode && nextMap.size === 0) {
      batchSelectionByRouter.delete(router);
    } else {
      batchSelectionByRouter.set(router, {
        batchMode: nextBatchMode,
        selectedNamesById: nextMap,
      });
    }
  }

  const selectedIds = useMemo(() => Array.from(selectedNamesById.keys()), [selectedNamesById]);
  const selectedTargets = useMemo(
    () => Array.from(selectedNamesById, ([datasetId, name]) => ({ datasetId, name })),
    [selectedNamesById],
  );

  return (
    <section aria-label="数据集列表">
      <div className="dataset-list-toolbar">
        <Space wrap>
          <strong className="dataset-list-count">匹配 {props.data.total} 套数据集</strong>
          {search.scene && (
            <Tag
              closable
              onClose={() => {
                filter({ scene: undefined });
              }}
            >
              {search.scene === "unlabeled"
                ? "待补场景分类"
                : classificationName(
                    search.scene,
                    vocabulary?.scene_vocabulary,
                    vocabulary?.scenes,
                  )}
            </Tag>
          )}
          {search.tasks?.map((task) => (
            <Tag
              key={task}
              closable
              onClose={() => {
                filter({ tasks: search.tasks?.filter((code) => code !== task) });
              }}
            >
              {task === "unlabeled"
                ? "未标任务"
                : classificationName(task, vocabulary?.task_vocabulary, vocabulary?.tasks)}
            </Tag>
          ))}
        </Space>
        <Space size="small" wrap>
          {batchMode && selectedTargets.length > 0 && (
            <Button
              type="primary"
              size="small"
              onClick={() => {
                setModalOpen(true);
              }}
            >
              编辑所选分类（{String(selectedTargets.length)}）
            </Button>
          )}
          <Button
            size="small"
            onClick={() => {
              if (batchMode) {
                updateSelectionState(false, new Map());
              } else {
                updateSelectionState(true, selectedNamesById);
              }
            }}
          >
            {batchMode ? "退出多选" : "批量修改分类"}
          </Button>
        </Space>
      </div>
      <Table
        scroll={{ x: 920 }}
        size="middle"
        rowKey={(item) => item.dataset_id ?? item.entries[0]?.entry_path ?? item.name}
        dataSource={props.data.items}
        rowSelection={
          batchMode
            ? {
                preserveSelectedRowKeys: true,
                selectedRowKeys: selectedIds,
                onChange: (keys) => {
                  const keyStrings = keys.map(String);
                  const nextMap = reconcilePageSelection(
                    selectedNamesById,
                    props.data.items,
                    keyStrings,
                  );
                  updateSelectionState(batchMode, nextMap);
                },
                getCheckboxProps: (record) => ({
                  disabled: !record.dataset_id || !record.canonical_entry_path,
                }),
              }
            : undefined
        }
        columns={[
          {
            title: "数据集名称 / 格式版本",
            width: "28%",
            key: "name",
            render: (_, item) => (
              <div className="dataset-list-cell">
                <Button
                  type="link"
                  className="dataset-table-name"
                  title={item.name}
                  aria-label={`打开 ${item.name}`}
                  onClick={() => {
                    const path = item.canonical_entry_path ?? item.entries[0]?.entry_path;
                    if (path) props.onOpen(path);
                  }}
                >
                  {item.name}
                </Button>
                {!item.dataset_id && <Tag>记录损坏，缺少编号</Tag>}
                {item.dataset_id && !item.canonical_entry_path && <Tag>编号重复</Tag>}
                {item.formats.map((term) => (
                  <Tag key={term.code}>{term.name}</Tag>
                ))}
              </div>
            ),
          },
          {
            title: "适用场景",
            key: "scene",
            width: "16%",
            render: (_, item) => (
              <div className="catalog-tags">
                {item.scene.length ? (
                  item.scene.map((code) => (
                    <button
                      type="button"
                      className="scene-pill"
                      key={code}
                      onClick={() => {
                        filter({ scene: code });
                      }}
                    >
                      {classificationName(code, vocabulary?.scene_vocabulary, vocabulary?.scenes)}
                    </button>
                  ))
                ) : (
                  <span className="catalog-note">未标场景</span>
                )}
              </div>
            ),
          },
          {
            title: "包含任务",
            key: "tasks",
            width: "19%",
            render: (_, item) => (
              <div
                className="catalog-tags"
                title={classificationTasks(
                  item.tasks,
                  vocabulary?.task_vocabulary,
                  vocabulary?.tasks,
                )}
              >
                {item.tasks.slice(0, 3).map((code) => (
                  <span key={code}>
                    {classificationName(code, vocabulary?.task_vocabulary, vocabulary?.tasks)}
                  </span>
                ))}
                {item.tasks.length > 3 && <span>+{item.tasks.length - 3}</span>}
                {!item.tasks.length && <span className="catalog-note">未标任务</span>}
              </div>
            ),
          },
          {
            title: "机型 / 来源与位置",
            key: "robot",
            render: (_, item) => (
              <div>
                {item.robot_model || "未填机型"}
                <div className="catalog-note">
                  {vocabulary?.data_origins.find((opt) => opt.value === item.data_origin)?.label ??
                    "未知"}{" "}
                  · {item.storage_roots.join("、") || "未登记位置"}
                </div>
              </div>
            ),
          },
          {
            title: "实测体积 / 帧率",
            key: "size",
            align: "right",
            width: "16%",
            render: (_, item) => (
              <div className="dataset-table-metric">
                <DatasetSizeLabel size={item.size} />
                <div className="catalog-note">
                  {item.fps[0] ? String(item.fps[0]) + " FPS" : "未填帧率"}
                </div>
              </div>
            ),
          },
        ]}
        pagination={{
          current: Math.floor(props.data.offset / props.data.limit) + 1,
          pageSize: props.data.limit,
          total: props.data.total,
          showSizeChanger: false,
          onChange: (page) => {
            props.onPage((page - 1) * props.data.limit);
          },
        }}
      />
      <BatchClassificationModal
        open={modalOpen}
        targets={selectedTargets}
        vocabulary={vocabulary}
        onClose={() => {
          setModalOpen(false);
        }}
        onCompleted={() => {
          updateSelectionState(batchMode, new Map());
        }}
      />
    </section>
  );
}
