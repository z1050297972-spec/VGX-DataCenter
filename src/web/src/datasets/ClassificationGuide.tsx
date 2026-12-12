// 场景卡、任务胶囊与交叉表共用服务端的全库计数。多标签数据集可同时属于多个格子。
import type { ReactElement } from "react";
import type { DatasetFilters } from "../api/datasets";
import { useBrowserActions } from "./browserState";
import { formatBytes } from "./formatBytes";
import { UNLABELED_FILTER as unlabeled } from "./classificationLabels";

type Props = { options: DatasetFilters };
const sceneLabel = (item: { value: string; label: string }) =>
  item.value === unlabeled ? "待补场景分类" : item.label;
const taskLabel = (item: { value: string; label: string }) =>
  item.value === unlabeled ? "未标任务" : item.label;

export function ClassificationGuide({ options }: Props): ReactElement {
  const { search, filter } = useBrowserActions();
  const scenes = options.scenes.filter((item) => item.count > 0 || item.value === search.scene);
  const tasks = options.tasks.filter(
    (item) => item.count > 0 || search.tasks?.includes(item.value),
  );
  const count = (scene: string, task: string) => options.scene_task_counts[scene]?.[task] ?? 0;
  const current = scenes.find((item) => item.value === search.scene);
  const selected = search.tasks ?? [];
  if (!options.total_datasets) return <p>还没有数据集。可以新建数据集，或请管理员扫描存储盘。</p>;
  if (search.view_mode === "matrix") {
    const peak = Math.max(
      1,
      ...scenes.map((scene) =>
        Math.max(0, ...Object.values(options.scene_task_counts[scene.value] ?? {})),
      ),
    );
    return (
      <div className="distribution-scroll">
        <table className="distribution-table">
          <caption>场景 × 任务分布表 · 点击数字筛选数据集，同一套数据集可归入多个分类。</caption>
          <thead>
            <tr>
              <th scope="col">场景 / 任务</th>
              {tasks.map((task) => (
                <th scope="col" key={task.value}>
                  {taskLabel(task)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {scenes.map((scene) => (
              <tr key={scene.value}>
                <th scope="row">{sceneLabel(scene)}</th>
                {tasks.map((task) => {
                  const n = count(scene.value, task.value);
                  const active = search.scene === scene.value && selected.includes(task.value);
                  return (
                    <td key={task.value}>
                      <button
                        type="button"
                        disabled={!n}
                        aria-label={[
                          sceneLabel(scene),
                          taskLabel(task),
                          "共" + String(n) + "套",
                        ].join(" ")}
                        aria-pressed={active}
                        data-heat={n ? Math.ceil((n * 4) / peak) : 0}
                        onClick={() => {
                          filter({ scene: scene.value, tasks: [task.value] });
                        }}
                      >
                        {n}
                      </button>
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  }
  function toggleTask(code: string): void {
    const next = selected.includes(code)
      ? selected.filter((item) => item !== code)
      : code === unlabeled
        ? [code]
        : [...selected.filter((item) => item !== unlabeled), code];
    filter({ tasks: next.length ? next : undefined });
  }
  const cards = [
    {
      value: "",
      label: "全部场景",
      count: options.total_datasets,
      known_bytes: options.total_known_bytes,
    },
    ...scenes,
  ];
  return (
    <section aria-label="分类导览" className="classification-guide">
      <div className="scene-grid">
        {cards.map((scene) => {
          const active = (search.scene ?? "") === scene.value;
          const types = tasks.filter(
            (task) =>
              task.value !== unlabeled &&
              (scene.value ? count(scene.value, task.value) : task.count) > 0,
          ).length;
          return (
            <button
              type="button"
              key={scene.value}
              className="scene-card"
              aria-label={[
                sceneLabel(scene),
                String(scene.count),
                "套",
                String(types),
                "类任务",
                formatBytes(scene.known_bytes),
              ].join(" ")}
              aria-pressed={active}
              onClick={() => {
                filter({ scene: active ? undefined : scene.value || undefined });
              }}
            >
              <span>{sceneLabel(scene)}</span>
              <strong>
                {scene.count} <small>套</small>
              </strong>
              <small>
                {types} 类任务 · {formatBytes(scene.known_bytes)}
              </small>
            </button>
          );
        })}
      </div>
      <div className="task-pills" role="group" aria-label="细分任务">
        <button
          type="button"
          aria-pressed={!selected.length}
          onClick={() => {
            filter({ tasks: undefined });
          }}
        >
          全部任务 <b>{current?.count ?? (search.scene ? 0 : options.total_datasets)}</b>
        </button>
        {tasks.map((task) => {
          const n = search.scene ? count(search.scene, task.value) : task.count;
          const active = selected.includes(task.value);
          return (
            <button
              type="button"
              key={task.value}
              aria-pressed={active}
              disabled={!n && !active}
              onClick={() => {
                toggleTask(task.value);
              }}
            >
              {taskLabel(task)} <b>{n}</b>
            </button>
          );
        })}
      </div>
    </section>
  );
}
