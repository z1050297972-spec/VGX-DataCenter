// 分类导览和分布表共用 URL 中的筛选、详情与分页状态。
import type { ReactElement } from "react";
import { getRouteApi } from "@tanstack/react-router";
import { DiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { DatasetFilterBar } from "./Filters";
import { ConsistencyPanel } from "./Consistency";
import type { useDatasetBrowser } from "./queries";

/** 数据集路由；所有布局读写同一份 search，切换布局不会丢状态。 */
export const datasetRoute = getRouteApi("/datasets");
/** 共用查询的结果，由页面外层持有，切换布局时不重新请求。 */
export type BrowserQuery = ReturnType<typeof useDatasetBrowser>;

/** 分类变动回到第一页。查看详情、切换视角和体检均保留分页。 */
export function useBrowserActions() {
  const search = datasetRoute.useSearch();
  const navigate = datasetRoute.useNavigate();
  return {
    search,
    reset: () => void navigate({ search: {}, replace: true }),
    // 打开某个入口的详情，保留筛选。
    select: (entryPath: string) => void navigate({ search: { ...search, selected: entryPath } }),
    // 关闭详情，只清选中项。
    close: () => void navigate({ search: { ...search, selected: undefined } }),
    filter: (values: Partial<typeof search>) =>
      void navigate({ search: { ...search, ...values, offset: undefined } }),
    setMode: (view_mode: "guide" | "matrix") => void navigate({ search: { ...search, view_mode } }),
    // 列表翻页，条件不变。
    setPage: (offset: number) => void navigate({ search: { ...search, offset } }),
    // 打开或收起目录体检。
    togglePanel: () => void navigate({ search: { ...search, panel: !search.panel } }),
  };
}

/**
 * 筛选栏，候选来自全局，不随当前筛选缩小，否则用户无法解除或更换筛选。
 * @param props - 共用查询结果。
 * @param props.query - 页面外层持有的共用查询。
 * @returns 候选读取失败时的诊断，加载后的筛选栏。
 * @throws 无。
 * @sideEffects 用户更改条件时写 URL。
 * @timeSemantics 候选为索引快照，不轮询。
 */
export function BrowserFilters({ query }: { query: BrowserQuery }): ReactElement {
  const search = datasetRoute.useSearch();
  const navigate = datasetRoute.useNavigate();
  return (
    <>
      {query.filters.error && <DiagnosticCard failure={toFailureView(query.filters.error)} />}
      {query.filters.data && (
        <DatasetFilterBar
          options={query.filters.data}
          search={search}
          onChange={(next) => {
            void navigate({ search: next });
          }}
        />
      )}
    </>
  );
}

/**
 * 目录体检内容；只显示最近索引发现，加载中或失败不伪装成无问题。
 * @param props - 共用查询结果。
 * @param props.query - 页面外层持有的共用查询。
 * @returns 加载提示或面板。
 * @throws 无。
 * @sideEffects 无。
 * @timeSemantics 最近一次索引扫描，不实时探测磁盘。
 */
export function BrowserPanel({ query }: { query: BrowserQuery }): ReactElement {
  return (
    <>
      {query.panel.isPending && <p role="status">正在加载面板</p>}
      {query.panel.data && <ConsistencyPanel data={query.panel.data} />}
    </>
  );
}
