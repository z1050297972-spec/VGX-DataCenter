// M1.5-09 新建信息表单；结构化检索规格置顶、14 项说明默认可折叠，只组装工单约定的请求。
import { useState, type ReactElement } from "react";
import { Button, Card, Flex, InputNumber, Select, Typography } from "antd";
import type { DatasetInformationInput } from "../api/datasetCreation";
import { DiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { useStorageRoots } from "../storage/queries";
import { FieldInput } from "./FieldInputs";
import { useDatasetFilterOptions } from "./queries";

// 名称和编号来自导航层手册第3节；第4项没有输入，避免覆盖平台统计值。
const ITEMS = [
  [1, "数据集标识"],
  [2, "地址"],
  [3, "类型与组成"],
  [5, "采集机器人型号"],
  [6, "任务与场景"],
  [7, "数据格式"],
  [8, "FPS"],
  [9, "相机配置"],
  [10, "状态维度"],
  [11, "动作维度"],
  [12, "动作控制方式及单位"],
  [13, "轨迹／帧数"],
  [14, "信息来源与核验日期"],
] as const;

const EMPTY: DatasetInformationInput = { fields: [], robot_model: "", scene: [], tasks: [] };

interface Props {
  /** 采集模式要求第2项地址非空，其余项仍可选。 */
  addressRequired?: boolean;
  /** 未填写时为 undefined 或 null；编号只包含可编辑项。 */
  value?: DatasetInformationInput | null;
  /** 请求在途或写入被挡住时禁用。 */
  disabled: boolean;
  /** 交回整份信息并使旧预览失效；清空后省略 information。 */
  onChange: (value: DatasetInformationInput | undefined) => void;
}

function setMarkdownField(
  fields: DatasetInformationInput["fields"],
  number: number,
  markdown: string,
): DatasetInformationInput["fields"] {
  const rest = fields.filter((field) => field.number !== number);
  return markdown !== "" ? [...rest, { number, value_markdown: markdown }] : rest;
}

function PlannedAddressBlock({
  addressValue,
  disabled,
  onAddressChange,
}: {
  readonly addressValue: string;
  readonly disabled: boolean;
  readonly onAddressChange: (next: string) => void;
}): ReactElement {
  const rootsQuery = useStorageRoots();
  const datasetRoots = (rootsQuery.data?.items ?? []).filter(
    (item) => (item as Partial<{ usage_kind: string }>).usage_kind !== "model_weights",
  );
  return (
    <div className="creation-subcard creation-fields" role="group" aria-label="计划存放地址">
      <Typography.Text strong>计划存放地址（必填）</Typography.Text>
      {datasetRoots.length > 0 && (
        <label>
          从已登记存储根填入计划地址前缀（可选快捷填充）
          <Select<string>
            virtual={false}
            allowClear
            aria-label="选择计划地址存储根前缀"
            disabled={disabled}
            className="creation-select-full"
            placeholder="选择存储根自动带出绝对路径前缀…"
            options={datasetRoots.map((root) => ({
              value: root.path,
              label: `${root.name}（${root.path}）`,
            }))}
            onChange={(prefix: string | undefined) => {
              if (!prefix) return;
              const normalized = prefix.endsWith("/") ? prefix : `${prefix}/`;
              onAddressChange(normalized);
            }}
          />
        </label>
      )}
      <FieldInput
        required
        field={{
          path: ["fields", 2, "value_markdown"],
          label: "第 2 项：地址",
          value: "",
          multiple: false,
        }}
        value={addressValue}
        disabled={disabled}
        onChange={(next) => {
          if (typeof next === "string") onAddressChange(next);
        }}
      />
    </div>
  );
}

/**
 * 展示核心结构化分类规格（机器人型号、场景、任务、整数 FPS）与可折叠的 14 项原始整理说明。
 */
export function InformationFields(props: Props): ReactElement {
  const vocabulary = useDatasetFilterOptions();
  const [notesExpanded, setNotesExpanded] = useState(false);
  const value = props.value ?? EMPTY;

  function change(next: DatasetInformationInput): void {
    const hasFps = typeof next.fps === "number" && Number.isInteger(next.fps) && next.fps > 0;
    const normalized: DatasetInformationInput = {
      fields: next.fields,
      robot_model: next.robot_model,
      scene: next.scene,
      tasks: next.tasks,
      ...(hasFps ? { fps: next.fps } : {}),
    };
    props.onChange(
      normalized.fields.length ||
        normalized.robot_model ||
        normalized.scene.length ||
        normalized.tasks.length ||
        hasFps
        ? normalized
        : undefined,
    );
  }

  function handleMarkdownChange(number: number, next: string): void {
    const fields = setMarkdownField(value.fields, number, next);
    const trimmed = next.trim();
    // 当用户在第 8 项说明里直接填写纯正整数（如 "30"）且尚未单独填写顶层整数 FPS 时，自动同步顶层 fps，消除列表显示“未知”的落差。
    const syncedFps =
      number === 8 && value.fps == null && /^[1-9]\d{0,5}$/u.test(trimmed)
        ? Number(trimmed)
        : value.fps;
    change({ ...value, fields, fps: syncedFps });
  }

  const noteItems = ITEMS.filter(([number]) => !(props.addressRequired && number === 2));

  return (
    <Card
      title={props.addressRequired ? "分类规格与数据集信息（地址必填）" : "14 项数据集信息（可选）"}
      role="region"
      aria-label="14 项数据集信息（可选）"
    >
      <div className="creation-fields">
        {vocabulary.error && <DiagnosticCard failure={toFailureView(vocabulary.error)} />}

        {props.addressRequired && (
          <PlannedAddressBlock
            addressValue={value.fields.find((field) => field.number === 2)?.value_markdown ?? ""}
            disabled={props.disabled}
            onAddressChange={(next) => {
              handleMarkdownChange(2, next);
            }}
          />
        )}

        <div className="creation-subcard creation-fields">
          <Typography.Text strong>核心分类与规格（用于列表筛选、检索与展示，可选）</Typography.Text>
          {(["robot_model", "scene", "tasks"] as const).map((key) => (
            <FieldInput
              key={key}
              field={{
                path: [key],
                label: { robot_model: "机器人型号", scene: "场景", tasks: "任务" }[key],
                value: value[key],
                multiple: key !== "robot_model",
              }}
              value={value[key]}
              vocabulary={vocabulary.data}
              disabled={props.disabled}
              onChange={(next) => {
                if (key !== "robot_model" && Array.isArray(next)) change({ ...value, [key]: next });
                else if (key === "robot_model" && typeof next === "string")
                  change({ ...value, [key]: next });
              }}
            />
          ))}
          <label className="field-input">
            <span>帧率（FPS，正整数）</span>
            <InputNumber
              aria-label="帧率（FPS）"
              min={1}
              step={1}
              precision={0}
              disabled={props.disabled}
              style={{ width: "100%" }}
              placeholder="例如 30（填写后直接用于数据集列表展示与 FPS 筛选）"
              value={typeof value.fps === "number" ? value.fps : null}
              onChange={(next) => {
                change({ ...value, fps: typeof next === "number" && next > 0 ? next : undefined });
              }}
            />
          </label>
        </div>

        <Flex justify="space-between" align="center" wrap="wrap" gap="small">
          <Typography.Text type="secondary">
            14 项原始整理说明（可选 Markdown 备注，留空可后续在详情页补充）
          </Typography.Text>
          <Button
            size="small"
            type="link"
            onClick={() => {
              setNotesExpanded((prev) => !prev);
            }}
          >
            {notesExpanded ? "收起 14 项说明备注" : "展开填写 14 项说明备注"}
          </Button>
        </Flex>

        <div
          className={notesExpanded ? "creation-fields" : "creation-fields creation-notes-collapsed"}
        >
          {noteItems.map(([number, name]) => {
            const label = `第 ${String(number)} 项：${name}`;
            return (
              <div key={number} role="group" aria-label={label} className="creation-fields">
                {number === 5 && <p>第 4 项：数据大小（自动计算）</p>}
                <FieldInput
                  field={{
                    path: ["fields", number, "value_markdown"],
                    label,
                    value: "",
                    multiple: false,
                  }}
                  value={
                    value.fields.find((field) => field.number === number)?.value_markdown ?? ""
                  }
                  disabled={props.disabled}
                  onChange={(next) => {
                    if (typeof next === "string") handleMarkdownChange(number, next);
                  }}
                />
              </div>
            );
          })}
        </div>
      </div>
    </Card>
  );
}
