import "./browser.css";
// 共用筛选栏（16、M1-04）；筛选实际含义由后端决定，页面不从 Markdown 提取值。
import { useEffect, useRef, useState, type ReactElement } from "react";
import { Button, Col, Flex, Input, Row, Select } from "antd";
import { UNLABELED_FILTER } from "./classificationLabels";
import type { DatasetFilters } from "../api/datasets";
import type { DatasetSearch } from "./search";

interface FilterProps {
  /** 导航层全局候选。 */ options: DatasetFilters;
  /** 当前 URL 条件。 */ search: DatasetSearch;
  /** 修改条件时由布局更新 URL。 */ onChange: (search: DatasetSearch) => void;
}

const SEARCH_DEBOUNCE_MS = 300;

export function DatasetFilterBar(props: FilterProps): ReactElement {
  const { search, onChange } = props;
  const externalQ = search.q ?? "";
  const [syncedQ, setSyncedQ] = useState(externalQ);
  const [draftQ, setDraftQ] = useState(externalQ);
  if (syncedQ !== externalQ) {
    setSyncedQ(externalQ);
    setDraftQ(externalQ);
  }
  const timerRef = useRef<number | undefined>(undefined);
  useEffect(
    () => () => {
      window.clearTimeout(timerRef.current);
    },
    [],
  );

  const activeCollectionCount = [
    search.collection_status,
    search.collection_method,
    search.collection_purpose,
    search.collection_robot,
  ].filter(Boolean).length;
  const hasCollectionFilter = activeCollectionCount > 0;
  const [moreOpen, setMoreOpen] = useState(hasCollectionFilter);
  const [prevHasCollection, setPrevHasCollection] = useState(hasCollectionFilter);
  if (hasCollectionFilter && !prevHasCollection) {
    setPrevHasCollection(true);
    setMoreOpen(true);
  } else if (!hasCollectionFilter && prevHasCollection) {
    setPrevHasCollection(false);
  }

  const hasActiveFilters = Boolean(
    search.q ||
    search.robot_model ||
    search.storage_root ||
    search.data_origin ||
    search.scene ||
    search.tasks?.length ||
    search.fps != null ||
    hasCollectionFilter,
  );

  function commitKeyword(raw: string): void {
    window.clearTimeout(timerRef.current);
    const normalized = raw.trim() || undefined;
    if (normalized !== (search.q ?? undefined)) {
      onChange({ ...search, q: normalized, offset: undefined });
    }
  }

  function handleReset(): void {
    window.clearTimeout(timerRef.current);
    setDraftQ("");
    onChange({
      panel: search.panel,
      selected: search.selected,
      tree_view: search.tree_view,
      entry_path: search.entry_path,
      q: undefined,
      robot_model: undefined,
      storage_root: undefined,
      data_origin: undefined,
      scene: undefined,
      tasks: undefined,
      fps: undefined,
      collection_status: undefined,
      collection_method: undefined,
      collection_purpose: undefined,
      collection_robot: undefined,
      offset: undefined,
    });
  }

  return (
    <div className="dataset-filters">
      <Flex gap="small" align="center" wrap className="browser-filter-topbar">
        <div className="browser-filter-search">
          <Input.Search
            aria-label="关键词搜索"
            placeholder="搜索名称、编号、路径、型号或任务…"
            allowClear
            value={draftQ}
            onChange={(event) => {
              const nextValue = event.target.value;
              setDraftQ(nextValue);
              window.clearTimeout(timerRef.current);
              const normalized = nextValue.trim() || undefined;
              if (!normalized) {
                if (search.q !== undefined) {
                  onChange({ ...search, q: undefined, offset: undefined });
                }
                return;
              }
              timerRef.current = window.setTimeout(() => {
                onChange({ ...search, q: normalized, offset: undefined });
              }, SEARCH_DEBOUNCE_MS);
            }}
            onSearch={(value) => {
              setDraftQ(value);
              commitKeyword(value);
            }}
          />
        </div>
        <Button
          aria-expanded={moreOpen}
          onClick={() => {
            setMoreOpen((open) => !open);
          }}
        >
          {activeCollectionCount > 0 ? `更多筛选（${String(activeCollectionCount)}）` : "更多筛选"}
        </Button>
        {hasActiveFilters && (
          <Button type="link" onClick={handleReset}>
            重置筛选
          </Button>
        )}
      </Flex>
      <PrimaryFilters {...props} />
      {moreOpen && (
        <Row gutter={[12, 12]} className="browser-filter-more">
          {collectionFilters.map(([key, options, label]) => (
            <Col key={key} xs={24} sm={12} md={6} className="browser-filter-column">
              <label>
                {label}
                <Select<string>
                  aria-label={`筛选${label}`}
                  allowClear
                  virtual={false}
                  className="browser-filter-medium"
                  value={search[key] ?? undefined}
                  options={props.options[options].map((item) => ({
                    value: item.value,
                    label: `${item.label}（${String(item.count)}）`,
                  }))}
                  onChange={(value: string | undefined) => {
                    onChange({ ...search, [key]: value, offset: undefined });
                  }}
                />
              </label>
            </Col>
          ))}
        </Row>
      )}
    </div>
  );
}

function PrimaryFilters(props: FilterProps): ReactElement {
  const { search, onChange } = props;
  return (
    <Row gutter={[12, 12]}>
      <Col xs={24} sm={12} md={8} className="browser-filter-column">
        <label>
          机器人型号
          <Select
            aria-label="机器人型号"
            allowClear
            virtual={false}
            className="browser-filter-wide"
            value={search.robot_model ?? undefined}
            options={props.options.robot_models.map((item) => ({
              value: item.value,
              label: `${item.label}（${String(item.count)}）`,
            }))}
            onChange={(value: string | undefined) => {
              onChange({ ...search, robot_model: value, offset: undefined });
            }}
          />
        </label>
      </Col>
      {props.options.storage_roots.length > 0 && (
        <Col xs={24} sm={12} md={8} className="browser-filter-column">
          <label>
            存储根
            <Select
              aria-label="存储根"
              allowClear
              virtual={false}
              className="browser-filter-medium"
              value={search.storage_root ?? undefined}
              options={props.options.storage_roots.map((item) => ({
                value: item.value,
                label: `${item.label}（${String(item.count)}）`,
              }))}
              onChange={(value: string | undefined) => {
                onChange({ ...search, storage_root: value, offset: undefined });
              }}
            />
          </label>
        </Col>
      )}
      <Col xs={24} sm={12} md={8} className="browser-filter-column">
        <label>
          数据来源
          <Select
            aria-label="数据来源"
            allowClear
            virtual={false}
            className="browser-filter-medium"
            value={search.data_origin ?? undefined}
            options={props.options.data_origins.map((item) => ({
              value: item.value,
              label: `${item.label}（${String(item.count)}）`,
            }))}
            onChange={(value: DatasetSearch["data_origin"]) => {
              onChange({ ...search, data_origin: value, offset: undefined });
            }}
          />
        </label>
      </Col>
      <ClassificationFilters {...props} />
      <Col xs={24} sm={12} md={8} className="browser-filter-column">
        <label>
          FPS
          <Select
            aria-label="FPS"
            allowClear
            virtual={false}
            className="browser-filter-medium"
            value={search.fps == null ? undefined : String(search.fps)}
            options={props.options.fps.map((item) => ({
              value: item.value,
              label: `${item.label}（${String(item.count)}）`,
            }))}
            onChange={(value: string | undefined) => {
              onChange({
                ...search,
                fps:
                  value === undefined ? undefined : value === "unknown" ? "unknown" : Number(value),
                offset: undefined,
              });
            }}
          />
        </label>
      </Col>
    </Row>
  );
}

// 两个分类维度共用候选计数，但未标注与具体任务互斥，避免发出不可能满足的交集。
function ClassificationFilters(props: FilterProps): ReactElement {
  return (
    <>
      <Col xs={24} sm={12} md={8} className="browser-filter-column">
        <label>
          场景
          <Select<string>
            aria-label="筛选场景"
            allowClear
            virtual={false}
            className="browser-filter-scene"
            value={props.search.scene ?? undefined}
            options={props.options.scenes.map((item) => ({
              value: item.value,
              label: `${item.label}（${String(item.count)}）`,
            }))}
            onChange={(value: string | undefined) => {
              props.onChange({ ...props.search, scene: value, offset: undefined });
            }}
          />
        </label>
      </Col>
      <Col xs={24} sm={12} md={8} className="browser-filter-column">
        <label>
          任务
          <Select<string[]>
            mode="multiple"
            aria-label="筛选任务"
            allowClear
            virtual={false}
            className="browser-filter-tasks"
            value={props.search.tasks ?? []}
            options={props.options.tasks.map((item) => ({
              value: item.value,
              label: `${item.label}（${String(item.count)}）`,
            }))}
            onChange={(values: string[]) => {
              const last = values.at(-1);
              const tasks =
                last === UNLABELED_FILTER
                  ? [last]
                  : values.filter((value) => value !== UNLABELED_FILTER);
              props.onChange({
                ...props.search,
                tasks: tasks.length ? tasks : undefined,
                offset: undefined,
              });
            }}
          />
        </label>
      </Col>
    </>
  );
}

// A/B/C 使用同一筛选栏，沿用场景的单选及跨维度组合语义。
const collectionFilters = [
  ["collection_status", "collection_statuses", "采集状态"],
  ["collection_method", "collection_methods", "采集方式"],
  ["collection_purpose", "collection_purposes", "用途"],
  ["collection_robot", "collection_robots", "机器人"],
] as const;
