// 共用一致性面板（11 Q14、M1-04）；直接展示后端合并结果，不把样例数当问题总数。
import type { ReactElement } from "react";
import { Alert, Button, Card, Space, Typography } from "antd";
import { rescanAllDatasets, type DatasetPanel } from "../api/datasets";
import { DiagnosticCard, DiagnosticEntries } from "../DiagnosticCard";
import { formatDateTime } from "../time";

import { useAccountClient } from "../accounts/runtime";
import { toFailureView } from "../api/problems";
import { useJobAction } from "../jobs/_actions";
import { ManualCheckHelp } from "./ManualCheckHelp";
import { StorageSyncEntry } from "./StorageSyncDrawer";

const GROUP_LABELS = {
  json: "JSON 本身",
  views: "两个视图之间",
  disk: "JSON 和磁盘之间",
  storage: "存储状况",
} as const;
const SEVERITY_LABELS = { action_required: "需要处理", notice: "提示" } as const;
// 为高频规则码补充直观中文说明，同时保留原始规则码便于对照排障手册。
const RULE_LABELS: Record<string, string> = {
  PROVENANCE_MISSING: "缺少来源记录",
  TOP_LEVEL_UNREGISTERED: "导航层或数据盘顶层存在未登记目录",
  INFO_ROBOT_MODEL_DIFFERS: "导航型号与原文件 robot_type 不一致",
  INFO_FPS_DIFFERS: "导航帧率与原文件 fps 不一致",
  MISSING_FORMAT_VIEW: "缺少按格式入口",
  MISSING_SCENE_VIEW: "缺少按场景入口",
  MISSING_TASK_VIEW: "缺少按任务规范入口",
  FORMAT_UNREGISTERED: "按格式视图目录未登记对应格式",
  BROKEN_LINK: "软链接目标失效",
  LINK_TARGET_MISSING: "链接指向的数据目录缺失",
  SOURCE_MISSING: "来源记录指向的源路径缺失",
  DUPLICATE_DATASET_ID: "多个规范入口使用了重复的数据集编号",
  UNREADABLE_JSON: "元数据 JSON 无法解析",
  STORAGE_OFFLINE: "存储根离线",
  MARKDOWN_REFERENCE_MISSING: "数据集信息 Markdown 引用的本地路径不存在",
  ROOT_CONTENT_UNLINKED: "数据集根目录下存在未建链且未登记排除的条目",
  TASK_REFERENCE_MISSING: "子任务文件引用的本地路径不存在",
  EXCLUDED_PATH_MISSING: "已登记排除的路径在磁盘上已不存在",
  SUMMARY_PATH_MISSING: "摘要路径指向的文件不存在",
  DOWNLOAD_INCOMPLETE: "发现未完成下载残留控制文件（.aria2 / .incomplete）",
};

function ruleLabel(rule: string): string | undefined {
  return RULE_LABELS[rule];
}

/**
 * 展示四组两级的一致性发现和前若干样例。
 * @param props - data 为最近扫描发布的面板响应。
 * @param props.data - 最近扫描的完整聚合响应。
 * @returns 各组总数、统一五段诊断和扫描时间，空组保留。
 * @throws Error 缺少账号或作业卡片 Provider；请求错误显示统一诊断。
 * @sideEffects 排查按钮提交全量扫描，原页作业卡片每秒轮询，终态刷新数据集缓存；不修复数据。
 * @timeSemantics 显示原 indexed_at，UTC 转浏览器本地，不自行取当前时间冒充扫描时间。
 */
export function ConsistencyPanel(props: {
  /** 完整聚合响应，不是样例子集。 */ data: DatasetPanel;
}): ReactElement {
  const client = useAccountClient();
  const rescan = useJobAction<undefined>(
    (_payload, signal) => rescanAllDatasets({ client, payload: undefined, signal }),
    { cardTitle: "排查" },
  );
  const activeFindings = props.data.findings.filter((item) => item.diagnostics.total > 0);
  const groups = Object.entries(GROUP_LABELS)
    .map(([group, label]) => ({
      group,
      label,
      severities: Object.entries(SEVERITY_LABELS)
        .map(([severity, title]) => ({
          severity,
          title,
          items: activeFindings.filter(
            (item) => item.group === group && item.severity === severity,
          ),
        }))
        .filter((entry) => entry.items.length > 0),
    }))
    .filter((entry) => entry.severities.length > 0);
  return (
    <section aria-label="一致性面板" className="browser-consistency-panel">
      <div className="browser-consistency-bar">
        <p className="browser-consistency-time">
          上次排查时间：
          {props.data.indexed_at ? formatDateTime(props.data.indexed_at) : "尚未排查"}
          （最近结果发布时间，含自动刷新）
        </p>
        <Space wrap>
          <StorageSyncEntry />
          <Button
            aria-label="排查"
            type="primary"
            loading={rescan.isPending}
            disabled={rescan.isPending}
            onClick={() => {
              rescan.mutate(undefined);
            }}
          >
            排查
          </Button>
        </Space>
      </div>
      {rescan.error && <DiagnosticCard failure={toFailureView(rescan.error)} />}
      <ManualCheckHelp />
      {groups.length === 0 ? (
        <Alert
          type="success"
          showIcon
          className="browser-consistency-ok"
          title="未发现一致性问题"
          description="最近一次排查未检测到导航层、视图、磁盘或存储异常。"
        />
      ) : (
        groups.map(({ group, label, severities }) => (
          <section key={group}>
            <Typography.Title level={3}>{label}</Typography.Title>
            {severities.map(({ severity, title, items }) => (
              <Card key={severity} title={title}>
                {items.map((item) => {
                  const explanation = ruleLabel(item.diagnostics.rule);
                  return (
                    <section key={`${item.diagnostics.source}:${item.diagnostics.rule}`}>
                      <p>
                        <span>
                          {item.diagnostics.rule} · 共 {item.diagnostics.total} 条（展示{" "}
                          {item.diagnostics.samples.length} 条）
                        </span>
                        {explanation && (
                          <Typography.Text type="secondary">（{explanation}）</Typography.Text>
                        )}
                      </p>
                      <DiagnosticEntries diagnostics={item.diagnostics.samples} />
                    </section>
                  );
                })}
              </Card>
            ))}
          </section>
        ))
      )}
    </section>
  );
}
