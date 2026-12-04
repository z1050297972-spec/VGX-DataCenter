// 原帧坐标仅用于编辑草稿；是否能生效由 worker 用冻结源、标注和规则核验。
import {
  Button,
  Card,
  Collapse,
  Flex,
  Image,
  InputNumber,
  Space,
  Switch,
  Tag,
  Typography,
} from "antd";
import { useState } from "react";
import type { components } from "../api/schema";

type Report = components["schemas"]["FrozenReport"];
type Episode = Report["tasks"][number]["subsets"][number]["episodes"][number];
type Edit = components["schemas"]["G2EpisodeIntervalEdit"];
type Range = components["schemas"]["DeleteRange"];
type Props = {
  report: Report;
  editable: boolean;
  drafts: Record<string, Edit>;
  change: (key: string, draft?: Edit) => void;
};

function compact(kept: Episode["kept"]) {
  if (!kept) return "未知";
  const ranges: Range[] = [];
  for (const frame of kept) {
    const last = ranges.at(-1);
    if (last && last[1] + 1 === frame) last[1] = frame;
    else ranges.push([frame, frame]);
  }
  return (
    ranges.map(([a, b]) => (a === b ? String(a) : `${String(a)}–${String(b)}`)).join("、") +
    `（共 ${String(kept.length)} 帧）`
  );
}

function original(ep: Episode): Range[] {
  return ep.intervals.filter((i) => i.action === "cut").map((i) => [i.first, i.last]);
}

function RangeEditor({
  ranges,
  change,
  before,
}: {
  ranges: Range[];
  change: (v: Range[]) => void;
  before: number;
}) {
  function update(index: number, endpoint: 0 | 1, value: number | null) {
    if (value === null) return;
    change(
      ranges.map((r, i) =>
        i !== index ? r : [endpoint === 0 ? value : r[0], endpoint === 1 ? value : r[1]],
      ),
    );
  }
  return (
    <Space orientation="vertical">
      {ranges.map(([a, b], i) => (
        <Space key={i}>
          <InputNumber
            aria-label={`区间 ${String(i + 1)} 起点`}
            min={0}
            max={before - 1}
            precision={0}
            value={a}
            onChange={(v) => {
              update(i, 0, v);
            }}
          />
          至{" "}
          <InputNumber
            aria-label={`区间 ${String(i + 1)} 终点`}
            min={0}
            max={before - 1}
            precision={0}
            value={b}
            onChange={(v) => {
              update(i, 1, v);
            }}
          />
          <Button
            onClick={() => {
              change(ranges.filter((_, j) => j !== i));
            }}
          >
            移除区间
          </Button>
        </Space>
      ))}
      <Button
        onClick={() => {
          const next = Math.min(before - 1, (ranges.at(-1)?.[1] ?? -1) + 1);
          change([...ranges, [next, next]]);
        }}
      >
        + 新增裁剪区间
      </Button>
    </Space>
  );
}

function EpisodeRow({
  ep,
  task,
  subset,
  ...props
}: Props & { ep: Episode; task: string; subset: string }) {
  const key = JSON.stringify([task, subset, ep.source_episode]);
  const cuts = original(ep);
  const ranges = props.drafts[key]?.delete_ranges ?? cuts;
  function change(next: Range[]) {
    props.change(
      key,
      JSON.stringify(next) === JSON.stringify(cuts)
        ? undefined
        : {
            task_key: task,
            subset_dir: subset,
            source_episode: ep.source_episode,
            delete_ranges: next,
          },
    );
  }
  return (
    <Collapse
      size="small"
      items={[
        {
          key: String(ep.source_episode),
          label: `原集 ${String(ep.source_episode)} · ${ep.status} · ${String(ep.before ?? "未知")} → ${String(ep.after ?? "未知")} 帧`,
          children: (
            <Flex vertical gap="small">
              <Typography.Text type="secondary">保留原帧：{compact(ep.kept)}</Typography.Text>
              {ep.diagnostics.map((d, i) => (
                <Typography.Text key={i}>{d.actual}</Typography.Text>
              ))}
              {ep.intervals.map((v, i) => (
                <Card key={i} size="small" type="inner">
                  <Flex vertical gap="small">
                    <Typography.Text>
                      {v.action === "cut" ? "会裁" : v.action === "blocked" ? "阻断" : "仅报告"}：
                      {v.reason} [{v.first}, {v.last}] · {v.source_seconds.join(" – ")} 秒
                    </Typography.Text>
                    {v.sheet_id && (
                      <Image
                        width={200}
                        loading="lazy"
                        alt="六路复核图"
                        src={`/api/agibot-workflows/previews/${props.report.preview_id}/${props.report.digest}/sheets/${encodeURIComponent(v.sheet_id)}`}
                      />
                    )}
                    {v.diagnostics.map((d, n) => (
                      <Typography.Text key={n}>{d.actual}</Typography.Text>
                    ))}
                    {props.editable && v.action === "report_only" && (
                      <div>
                        <Button
                          disabled={ranges.some(([a, b]) => a === v.first && b === v.last)}
                          onClick={() => {
                            change(
                              [...ranges, [v.first, v.last] as Range].sort((a, b) => a[0] - b[0]),
                            );
                          }}
                        >
                          加入裁剪
                        </Button>
                      </div>
                    )}
                  </Flex>
                </Card>
              ))}
              {props.editable && ep.before && (
                <RangeEditor ranges={ranges} before={ep.before} change={change} />
              )}
            </Flex>
          ),
        },
      ]}
    />
  );
}

function hasIssue(e: Episode) {
  return (
    e.before !== e.after ||
    e.diagnostics.length > 0 ||
    e.intervals.length > 0 ||
    e.status.startsWith("quarantined")
  );
}

/**
 * 展示原任务、原子集与默认折叠的原集，按报告摘要绑定图片与裁剪草稿。
 * @param props - 当前报告、编辑权限、按原集身份索引的草稿及替换回调。
 * @returns 可筛选的报告和原集区间编辑器。
 * @throws 无。
 * @sideEffects 修改页面草稿，加载受控的六路复核图。
 * @timeSemantics 使用冻结时的原帧坐标；编辑只在显式保存后生效。
 */
export function G2Episodes(props: Props) {
  const [filter, setFilter] = useState(false);
  return (
    <Flex vertical gap="small">
      <Space wrap>
        <label>
          <Switch checked={filter} onChange={setFilter} /> 仅看有裁剪/有问题
        </label>
        <Typography.Text type="secondary">输出 {props.report.version}</Typography.Text>
      </Space>
      {props.report.diagnostics.map((d, i) => (
        <Typography.Text key={i}>{d.actual}</Typography.Text>
      ))}
      {props.report.tasks.map((t) => (
        <Card
          key={t.task_key}
          size="small"
          title={`${t.task_key} → ${t.proposed_dir ?? "无法命名"}`}
          extra={
            <Space size="small">
              <Tag>{t.executable ? "可执行" : "预览阻断"}</Tag>
              <Typography.Text type="secondary">{t.depth_action}</Typography.Text>
            </Space>
          }
        >
          <Flex vertical gap="small">
            {t.diagnostics.map((d, i) => (
              <Typography.Text key={i}>{d.actual}</Typography.Text>
            ))}
            {t.subsets.map((s) => (
              <Flex key={s.relative_dir} vertical gap="small">
                <Typography.Text strong>{s.relative_dir}</Typography.Text>
                {s.diagnostics.map((d, i) => (
                  <Typography.Text key={i}>{d.actual}</Typography.Text>
                ))}
                {s.episodes
                  .filter(
                    (e) => !filter || !t.executable || s.diagnostics.length > 0 || hasIssue(e),
                  )
                  .map((e) => (
                    <EpisodeRow
                      key={e.source_episode}
                      {...props}
                      editable={props.editable && t.executable}
                      ep={e}
                      task={t.task_key}
                      subset={s.relative_dir}
                    />
                  ))}
              </Flex>
            ))}
          </Flex>
        </Card>
      ))}
    </Flex>
  );
}
