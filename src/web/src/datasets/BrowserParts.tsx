// 布局无关的树、列表和大小展示（M1-04、16）；树汇总值由服务端提供，不叠加跨视图副本。
import { useMemo, useState, type ReactElement } from "react";
import { useRouter } from "@tanstack/react-router";
import { Button, Space, Table, Tree } from "antd";
import type { TreeDataNode } from "antd";
import type { components } from "../api/schema";
import type { DatasetList, DatasetTrees } from "../api/datasets";
import { exactBytes, formatBytes } from "./formatBytes";
import { formatDateTime } from "../time";

import { useDatasetFilterOptions } from "./queries";
import { classificationScenes, classificationTasks } from "./classificationLabels";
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

type TreeNode = DatasetTrees["nodes"][number];
/**
 * 显示树节点的数据集数量和大小；三种布局的目录、入口行都用它，数字口径一致。
 * @param props - 服务端树节点，汇总值由服务端给出，不在前端叠加。
 * @param props.node - 树节点。
 * @returns 数量、人读大小；悬停给精确字节。
 * @throws 无。
 * @sideEffects 无。
 * @timeSemantics 沿用索引快照，不实时统计。
 */
export function TreeNodeMeta(props: { node: TreeNode }): ReactElement {
  const { node } = props;
  return (
    <span className="dataset-tree-meta" title={exactBytes(node.size.total_bytes)}>
      {node.dataset_count} 个 ·{" "}
      {node.size.total_bytes === null ? "大小部分未知" : formatBytes(node.size.total_bytes)}
    </span>
  );
}

// 节点数超过阈值时启用有界虚拟滚动高度，兼顾 500+ 节点流畅渲染与 JSDOM 无高度容器中的常规树测试。
const TREE_VIRTUAL_NODE_THRESHOLD = 80;
const TREE_VIRTUAL_HEIGHT_PX = 560;

interface TreeProps {
  /** 接口返回的全部树节点。 */ data: DatasetTrees;
  /** 当前显示的视图。 */ view: components["schemas"]["DatasetTreeNode"]["view"];
  /** 用户选择节点路径的回调。 */ onSelect: (path: string) => void;
  /** 当前选中的入口或目录路径。 */ selected?: string;
}
/**
 * 展示指定视图的树及每节点数量、大小来源。
 * @param props - 平铺索引与选中回调，字段见 TreeProps。
 * @returns Ant Design 树；空视图仍保留根。
 * @throws 无。
 * @sideEffects 用户选择时调用 onSelect；不发送请求。
 * @timeSemantics 展示索引快照，不实时统计数据盘。
 */
export function DatasetTree(props: TreeProps): ReactElement {
  const { treeData, viewNodes } = useMemo(() => {
    const filtered: TreeNode[] = [];
    const byParent = new Map<string | null, TreeNode[]>();
    for (const node of props.data.nodes) {
      if (node.view !== props.view) continue;
      filtered.push(node);
      const siblings = byParent.get(node.parent_path);
      if (siblings) siblings.push(node);
      else byParent.set(node.parent_path, [node]);
    }
    function buildChildren(parent: string | null): TreeDataNode[] {
      const level = byParent.get(parent);
      if (!level) return [];
      return level.map((node) => ({
        key: node.path,
        title: (
          <span className="dataset-tree-node">
            <span className="dataset-tree-name" title={node.name}>
              {node.name}
            </span>
            <TreeNodeMeta node={node} />
          </span>
        ),
        children: buildChildren(node.path),
      }));
    }
    return { treeData: buildChildren(null), viewNodes: filtered };
  }, [props.data.nodes, props.view]);

  const selectedKeys = useMemo(
    () =>
      props.selected
        ? viewNodes
            .filter((node) => node.path === props.selected || node.entry_path === props.selected)
            .map((node) => node.path)
        : [],
    [viewNodes, props.selected],
  );

  return (
    <Tree
      key={props.view}
      defaultExpandAll
      blockNode
      height={viewNodes.length > TREE_VIRTUAL_NODE_THRESHOLD ? TREE_VIRTUAL_HEIGHT_PX : undefined}
      treeData={treeData}
      selectedKeys={selectedKeys}
      onSelect={(keys) => {
        const path = keys[0];
        if (typeof path === "string") props.onSelect(path);
      }}
    />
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
        <p className="dataset-list-count">共 {props.data.total} 个数据集</p>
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
            {batchMode ? "退出批量标注" : "批量分类标注"}
          </Button>
        </Space>
      </div>
      <Table
        scroll={{ x: "max-content" }}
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
            title: "数据集",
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
                <div className="dataset-classification">
                  <span>
                    场景：
                    {classificationScenes(
                      item.scene,
                      vocabulary?.scene_vocabulary,
                      vocabulary?.scenes,
                    )}
                  </span>
                  <span>
                    任务：
                    {classificationTasks(
                      item.tasks,
                      vocabulary?.task_vocabulary,
                      vocabulary?.tasks,
                    )}
                  </span>
                  <span>机器人型号：{item.robot_model || "未填写"}</span>
                  {item.storage_roots.length > 0 && (
                    <span>存储根：{item.storage_roots.join("、")}</span>
                  )}
                </div>
              </div>
            ),
          },
          {
            title: "数据来源",
            key: "origin",
            width: 112,
            render: (_, item) =>
              vocabulary?.data_origins.find((opt) => opt.value === item.data_origin)?.label ??
              (item.data_origin === "unknown" ? "未知" : item.data_origin),
          },
          {
            title: "大小",
            key: "size",
            width: 112,
            align: "right",
            render: (_, item) => (
              <span className="dataset-table-metric">
                <DatasetSizeLabel size={item.size} />
              </span>
            ),
          },
          {
            title: "FPS",
            key: "fps",
            width: 92,
            align: "right",
            render: (_, item) => (
              <span className="dataset-table-metric">
                {item.fps.map((value) => value ?? "未知").join("、")}
              </span>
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
