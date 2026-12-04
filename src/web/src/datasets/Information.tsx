// 规范副本的顶部结构化信息与可折叠的 14 项原始整理说明（第4项显示平台统计快照）。
import { useMemo, useState, type ReactElement } from "react";
import { Alert, Collapse, Flex, Table, Typography } from "antd";
import type { DatasetDetail } from "../api/datasets";
import type { EditablePage } from "../api/fieldEditing";
import type { FieldEditingState } from "./fieldEditingState";
import { InlineField } from "./InlineField";
import { DatasetFieldSummary } from "./FieldSummary";
import { MarkdownValue } from "./Markdown";
import { exactBytes, formatBytes } from "./formatBytes";
import { formatDateTime } from "../time";

// 原始 JSON 是文本接口，这个局部投影用于渲染，不另定义 HTTP 响应模型。
interface Field {
  number: number;
  name: string;
  value_markdown: string;
  editable?: EditablePage["fields"][number];
}
interface Props {
  /** 已打开的整页编辑会话；未提供时只读。 */ editing?: FieldEditingState;
  /** 按任务入口统计字节和UTC统计时刻；未统计为null。 */ size: DatasetDetail["dataset_size"];
  /** 按任务入口规范副本；null 不可用，不能用格式副本替代。 */ document: DatasetDetail["canonical_information"];
  /** 受控折叠状态，进入或退出整页编辑态时保持用户展开选择。 */
  rawOpen?: boolean;
  /** 更新 14 项面板展开状态。 */
  onRawOpenChange?: (open: boolean) => void;
}

/**
 * 顶部常驻展示/编辑结构化元数据，下方将 14 项原始整理说明收进默认折叠面板。
 */
export function DatasetInformation(props: Props): ReactElement {
  const [localOpen, setLocalOpen] = useState(false);
  const open = props.rawOpen ?? localOpen;
  const setOpen = props.onRawOpenChange ?? setLocalOpen;
  const originalFields = useMemo(() => readFields(props.document), [props.document]);
  const page = props.editing?.information.data;
  const fields = props.editing ? (page ? editableRows(page) : null) : originalFields;
  return (
    <Flex vertical gap="middle">
      <DatasetFieldSummary document={props.document} editing={props.editing} />
      <Collapse
        size="small"
        activeKey={open ? ["raw-14"] : []}
        onChange={(keys) => {
          const active = Array.isArray(keys) ? keys : [keys];
          setOpen(active.includes("raw-14"));
        }}
        items={[
          {
            key: "raw-14",
            label: "14 项数据集信息（原始整理说明）",
            children: (
              <section aria-label="14 项数据集信息">
                {fields ? (
                  <>
                    <Typography.Paragraph>
                      来自按任务入口规范副本；数据大小由平台统计，并自动写进第 4 项
                    </Typography.Paragraph>
                    <Table
                      scroll={{ x: "max-content" }}
                      size="small"
                      rowKey="number"
                      pagination={false}
                      dataSource={fields}
                      columns={[
                        { title: "编号", dataIndex: "number" },
                        { title: "名称", dataIndex: "name" },
                        {
                          title: "内容",
                          dataIndex: "value_markdown",
                          render: (value: string, field: Field) =>
                            field.number === 4 && field.name === "数据大小" ? (
                              <Typography.Text title={exactBytes(props.size.size_bytes)}>
                                {props.size.size_bytes === null
                                  ? "未统计"
                                  : formatBytes(props.size.size_bytes)}
                                {props.size.size_checked_at &&
                                  ` · 统计时间：${formatDateTime(props.size.size_checked_at)}`}
                              </Typography.Text>
                            ) : props.editing && page && field.editable ? (
                              <InlineField
                                state={props.editing}
                                data={page}
                                field={field.editable}
                              />
                            ) : (
                              <MarkdownValue text={value} />
                            ),
                        },
                      ]}
                    />
                  </>
                ) : props.editing?.information.isPending ? (
                  <p role="status">正在读取编辑项…</p>
                ) : (
                  <Alert type="warning" title="规范副本不可用，无法展示14项数据集信息" />
                )}
              </section>
            ),
          },
        ]}
      />
    </Flex>
  );
}

// 不跳过坏字段伪装成完整14项；原始文件仍能在下方 JSON 查看器打开。
function readFields(document: Props["document"]): Field[] | null {
  if (!document?.usable || document.content === null) return null;
  try {
    const value: unknown = JSON.parse(document.content);
    if (!isRecord(value) || !Array.isArray(value.fields)) return null;
    const fields: unknown[] = value.fields;
    return fields.every(isField) ? fields : null;
  } catch {
    return null;
  }
}
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
function isField(value: unknown): value is Field {
  return (
    isRecord(value) &&
    typeof value.number === "number" &&
    Number.isSafeInteger(value.number) &&
    typeof value.name === "string" &&
    typeof value.value_markdown === "string"
  );
}

// 标签由服务端以 number+name 生成；正文和提交下标全部取编辑页，避免混用详情快照。
function editableRows(page: EditablePage): Field[] {
  const rows = page.fields.flatMap((field) => {
    if (field.path[0] !== "fields") return [];
    const match = /^第 (\d+) 项：(.*)$/.exec(field.label);
    if (!match) return [];
    return [
      { number: Number(match[1]), name: match[2] ?? "", value_markdown: "", editable: field },
    ];
  });
  // 自动计算项不在编辑白名单中；始终保留只读统计位置。
  const size: Field = { number: 4, name: "数据大小", value_markdown: "" };
  const index = rows.findIndex((field) => field.number > 4);
  return [
    ...rows.slice(0, index < 0 ? rows.length : index),
    size,
    ...rows.slice(index < 0 ? rows.length : index),
  ];
}
