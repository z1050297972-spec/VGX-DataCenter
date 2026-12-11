// 布局 A：视图树、列表或连续详情与说明行（M1-04）；状态与部件和 B、C 共用。
import { useState, type ReactElement, type ReactNode } from "react";
import { Button, Card, Tabs } from "antd";
import { DiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { DatasetDetails } from "./Details";
import { DatasetTree, DatasetListTable } from "./BrowserParts";
import { BrowserPanel, useBrowserActions, type BrowserQuery } from "./browserState";

/**
 * 布局 A 的双栏排布。
 * @param props - 共用查询结果及工作区工具栏控件。
 * @param props.query - 页面外层持有的共用查询。
 * @param props.layoutSwitcher - 布局切换控件（A/B）。
 * @param props.refreshButton - 刷新按钮。
 * @returns 一致性面板打开时替换内容区，否则双栏；单个请求失败不遮住其他内容。
 * @throws 无。
 * @sideEffects 点击写 URL，不发额外请求。
 * @timeSemantics 沿用共用查询的快照。
 */
export function LayoutA({
  query,
  layoutSwitcher,
  refreshButton,
}: {
  query: BrowserQuery;
  layoutSwitcher?: ReactNode;
  refreshButton?: ReactNode;
}): ReactElement {
  const actions = useBrowserActions();
  const { search } = actions;
  const [treeCollapsed, setTreeCollapsed] = useState(false);
  // 在入口按钮直接提示待关注的一致性问题条数；保持 aria-label 稳定供无障碍与契约查询。
  const findingCount = (query.panel.data?.findings ?? []).reduce(
    (sum, item) => sum + item.diagnostics.total,
    0,
  );
  return (
    <>
      <div className="browser-workspace-bar">
        <div className="browser-workspace-left">
          {layoutSwitcher}
          {!search.panel && (
            <span className="browser-workspace-hint">
              按任务入口代表完整数据集，按格式入口代表对应格式下可使用的部分。
            </span>
          )}
        </div>
        <div className="browser-workspace-right">
          {!search.panel && (
            <Button
              aria-expanded={!treeCollapsed}
              onClick={() => {
                setTreeCollapsed((prev) => !prev);
              }}
            >
              {treeCollapsed ? "展开目录树" : "收起目录树"}
            </Button>
          )}
          {refreshButton}
          <Button
            aria-label={search.panel ? "返回数据集" : "一致性面板"}
            onClick={actions.togglePanel}
          >
            {search.panel
              ? "返回数据集"
              : findingCount > 0
                ? `一致性面板（${String(findingCount)}）`
                : "一致性面板"}
          </Button>
        </div>
      </div>
      {query.panel.error && <DiagnosticCard failure={toFailureView(query.panel.error)} />}
      {search.panel ? (
        <BrowserPanel query={query} />
      ) : (
        <div
          className={
            treeCollapsed ? "dataset-layout-a dataset-layout-a-expanded" : "dataset-layout-a"
          }
        >
          {!treeCollapsed && (
            <div className="dataset-tree-aside">
              <Card className="dataset-tree-card">
                <TreeColumn query={query} />
              </Card>
            </div>
          )}
          <div className="dataset-main-column">
            <Card>
              <main>
                <MainColumn query={query} />
              </main>
            </Card>
          </div>
        </div>
      )}
    </>
  );
}

// 节点路径是导航标识；目录选择只筛列表，叶节点选择打开现场详情。
function TreeColumn({ query }: { query: BrowserQuery }): ReactElement {
  const actions = useBrowserActions();
  const { search } = actions;
  return (
    <aside aria-label="视图树">
      <Tabs
        className="dataset-tree-tabs"
        size="small"
        aria-label="浏览视图"
        activeKey={search.tree_view ?? "format"}
        onChange={(value) => {
          actions.setView(value === "scene" ? "scene" : value === "task" ? "task" : "format");
        }}
        items={[
          { key: "format", label: "按格式" },
          { key: "task", label: "按任务" },
          { key: "scene", label: "按场景" },
        ]}
      />
      {query.trees.error && <DiagnosticCard failure={toFailureView(query.trees.error)} />}
      {query.trees.data && (
        <div className="dataset-tree-scroll">
          <DatasetTree
            data={query.trees.data}
            view={search.tree_view ?? "format"}
            selected={search.selected ?? search.entry_path ?? undefined}
            onSelect={(path) => {
              const node = query.trees.data?.nodes.find((item) => item.path === path);
              if (node?.entry_path) actions.select(node.entry_path);
              else actions.openDirectory(path);
            }}
          />
        </div>
      )}
    </aside>
  );
}

// 连续详情替换列表，与确认原型 A 一致；返回和跨视图不丢失筛选。
function MainColumn({ query }: { query: BrowserQuery }): ReactElement {
  const actions = useBrowserActions();
  const { search } = actions;
  if (search.selected)
    return (
      <DatasetDetails
        key={search.selected}
        entryPath={search.selected}
        onClose={actions.close}
        onJump={actions.jump}
      />
    );
  return (
    <>
      {query.list.error && <DiagnosticCard failure={toFailureView(query.list.error)} />}
      {query.list.isPending && <p role="status">正在加载数据集</p>}
      {query.list.data && (
        <DatasetListTable
          data={query.list.data}
          onOpen={actions.select}
          onPage={(offset) => {
            actions.setPage(offset);
          }}
        />
      )}
    </>
  );
}
