// 检索与技术条件来自同一份 URL。延迟提交关键词时保留期间变动的分类条件。
import { useEffect, useState, type ReactElement } from "react";
import { Button, Input, Select } from "antd";
import type { DatasetFilters } from "../api/datasets";
import type { DatasetSearch } from "./search";

interface FilterProps {
  options: DatasetFilters;
  search: DatasetSearch;
  onChange: (search: DatasetSearch) => void;
}
const primary = [
  ["format", "formats", "数据格式"],
  ["robot_model", "robot_models", "机器人机型"],
  ["data_origin", "data_origins", "数据来源"],
  ["storage_root", "storage_roots", "存储位置"],
] as const;
const extra = [
  ["fps", "fps", "帧率"],
  ["collection_status", "collection_statuses", "采集状态"],
  ["collection_method", "collection_methods", "采集方式"],
  ["collection_purpose", "collection_purposes", "采集用途"],
  ["collection_robot", "collection_robots", "采集机器人"],
] as const;

export function DatasetFilterBar({ options, search, onChange }: FilterProps): ReactElement {
  const count = extra.filter(([key]) => search[key] != null).length;
  const [open, setOpen] = useState(count > 0);
  const [draft, setDraft] = useState(search.q ?? "");
  const [lastQuery, setLastQuery] = useState(search.q);
  if (lastQuery !== search.q) {
    setDraft(search.q ?? "");
    setLastQuery(search.q);
  }
  const active = !!(
    count ||
    draft ||
    search.q ||
    search.scene ||
    search.tasks?.length ||
    primary.some(([key]) => search[key])
  );
  useEffect(() => {
    const q = draft.trim() || undefined;
    if (q === search.q) return;
    const timer = window.setTimeout(() => {
      onChange({ ...search, q, offset: undefined });
    }, 300);
    return () => {
      window.clearTimeout(timer);
    };
  }, [draft, search, onChange]);
  function select([key, source, label]:
    (typeof primary)[number] | (typeof extra)[number]): ReactElement {
    const value = search[key];
    return (
      <Select<string>
        key={key}
        allowClear
        virtual={false}
        aria-label={label}
        placeholder={label}
        value={value == null ? undefined : String(value)}
        options={options[source].map((item) => ({
          value: item.value,
          label: item.label + "（" + String(item.count) + "）",
        }))}
        onChange={(next: string | undefined) => {
          onChange({
            ...search,
            [key]: key === "fps" && next && next !== "unknown" ? Number(next) : next,
            offset: undefined,
          });
        }}
      />
    );
  }
  return (
    <section className="catalog-filters" aria-label="检索与筛选">
      <div className="catalog-search">
        <Input
          allowClear
          aria-label="关键词搜索"
          placeholder="搜索名称、编号、路径、机型、场景或任务"
          value={draft}
          maxLength={200}
          onChange={(event) => {
            setDraft(event.target.value);
          }}
        />
        {primary.map(select)}
        <Button
          aria-expanded={open}
          onClick={() => {
            setOpen(!open);
          }}
        >
          {count ? "更多条件（" + String(count) + "）" : "更多条件"}
        </Button>
        {active && (
          <Button
            type="link"
            onClick={() => {
              setDraft("");
              onChange({ view_mode: search.view_mode, selected: search.selected });
            }}
          >
            清空筛选
          </Button>
        )}
      </div>
      {open && <div className="catalog-search">{extra.map(select)}</div>}
    </section>
  );
}
