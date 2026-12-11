import "./browser.css";
// 顶部结构化元数据卡片：只读态与编辑态始终保持在同一位置直接展示或编辑，不塞入 14 项历史快照表格。
import type { ReactElement } from "react";
import { Col, Row, Typography } from "antd";
import { useDatasetFilterOptions } from "./queries";
import { classificationScenes, classificationTasks } from "./classificationLabels";
import { InlineField } from "./InlineField";
import type { FieldEditingState } from "./fieldEditingState";
import type { DatasetDetail } from "../api/datasets";

const STRUCTURED_KEYS = ["title", "robot_model", "fps", "data_origin", "scene", "tasks"] as const;

interface Props {
  /** 全局编辑会话；传入时在顶部原地渲染 6 个结构化输入。 */ editing?: FieldEditingState;
  /** 唯一规范副本信息文件，null 或不可用时不显示只读人工值。 */ document: DatasetDetail["canonical_information"];
}

/**
 * 在顶部固定位置展示或直接编辑标题、机器人型号、FPS、数据来源、场景和任务。
 */
export function DatasetFieldSummary(props: Props): ReactElement {
  const vocabulary = useDatasetFilterOptions().data;
  const editing = props.editing;
  const page = editing?.information.data;
  if (editing) {
    const structuredFields = STRUCTURED_KEYS.flatMap((key) => {
      const found = page?.fields.find((field) => field.path.length === 1 && field.path[0] === key);
      return found ? [found] : [];
    });
    return (
      <section aria-label="导航层结构化信息" className="field-summary">
        <Typography.Title level={5}>导航层人工信息</Typography.Title>
        {page ? (
          <Row gutter={[16, 8]}>
            {structuredFields.map((field) => (
              <Col
                key={String(field.path[0])}
                xs={24}
                md={field.path[0] === "scene" || field.path[0] === "tasks" ? 24 : 12}
              >
                <InlineField state={editing} data={page} field={field} />
              </Col>
            ))}
          </Row>
        ) : editing.information.isPending ? (
          <p role="status">正在读取结构化编辑项…</p>
        ) : null}
      </section>
    );
  }
  if (!props.document?.usable || props.document.content === null) return <></>;
  const data = parse(props.document.content);
  if (!data) return <></>;
  return (
    <section aria-label="导航层结构化信息" className="field-summary">
      <Typography.Title level={5}>导航层人工信息</Typography.Title>
      <dl>
        <div className="field-summary-item">
          <dt>标题</dt>
          <dd>{text(data.title)}</dd>
        </div>
        <div className="field-summary-item">
          <dt>机器人型号</dt>
          <dd>{text(data.robot_model)}</dd>
        </div>
        <div className="field-summary-item">
          <dt>FPS</dt>
          <dd>{fpsText(data.fps)}</dd>
        </div>
        <div className="field-summary-item">
          <dt>数据来源</dt>
          <dd>{text(data.data_origin, "未知")}</dd>
        </div>
        <div className="field-summary-item">
          <dt>场景</dt>
          <dd>{classificationScenes(data.scene, vocabulary?.scene_vocabulary)}</dd>
        </div>
        <div className="field-summary-item">
          <dt>任务</dt>
          <dd>{classificationTasks(data.tasks, vocabulary?.task_vocabulary)}</dd>
        </div>
      </dl>
    </section>
  );
}

function parse(content: string): Record<string, unknown> | null {
  try {
    const value: unknown = JSON.parse(content);
    return isRecord(value) ? value : null;
  } catch {
    return null;
  }
}
function text(value: unknown, empty = "未填写"): string {
  return typeof value === "string" && value.trim() ? value.trim() : empty;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

// 顶层 FPS 必须是正整数，缺失和坏值不能冒充可用筛选值。
function fpsText(value: unknown): string {
  return typeof value === "number" && Number.isInteger(value) && value > 0
    ? String(value)
    : "未标注";
}
