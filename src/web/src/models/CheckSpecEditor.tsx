// 架构仅编辑人工清单，历史配置字段随表单原样传回，自动校验由独立工具执行。
import type { ReactElement } from "react";
import { Button, Input, Space, Switch, Typography } from "antd";
import type { CheckSpec, ManualChecklistItemDef } from "../api/models";

/** 空白自定义架构的最小默认 CheckSpec（与后端 blank 模板保持一致）。 */
export function createBlankCheckSpec(): CheckSpec {
  return {
    lerobot_profile: "custom",
    allowed_versions: ["2.0", "2.1", "3.0"],
    forbid_path_whitespace: false,
    min_fps: 1,
    max_fps_warn: null,
    max_state_dim_warn: null,
    require_zero_b_frames: false,
    require_scalar_columns_unwrapped: false,
    require_v3_tasks_string_index: false,
    sample_episodes: 3,
    min_episode_frames_warn: 1,
    min_cameras_warn: 0,
    wide_aspect_ratio_warn: 4.0,
    same_frame_overall_threshold: 0.95,
    same_frame_dim_threshold: 0.7,
    range_jump_ratio_warn: 10.0,
    outlier_abs_warn: 10000,
    max_meta_bytes: 4 * 1024 * 1024,
    ffprobe_timeout_s: 15,
    manual_checklist: [],
  };
}

interface CheckSpecEditorProps {
  readonly value: CheckSpec;
  readonly onChange: (next: CheckSpec) => void;
  readonly disabled?: boolean;
}

/** 编辑架构的人工核对清单。 */
export function CheckSpecEditor({
  value,
  onChange,
  disabled = false,
}: CheckSpecEditorProps): ReactElement {
  function patch(partial: Partial<CheckSpec>): void {
    onChange({ ...value, ...partial });
  }

  function addChecklistItem(): void {
    const index = value.manual_checklist.length + 1;
    const nextItem: ManualChecklistItemDef = {
      key: `custom_check_${String(index)}`,
      title: `人工核对项 ${String(index)}`,
      description: "",
      required: true,
    };
    patch({ manual_checklist: [...value.manual_checklist, nextItem] });
  }

  function updateChecklistItem(index: number, partial: Partial<ManualChecklistItemDef>): void {
    const next = value.manual_checklist.map((item, idx) =>
      idx === index ? { ...item, ...partial } : item,
    );
    patch({ manual_checklist: next });
  }

  function removeChecklistItem(index: number): void {
    patch({
      manual_checklist: value.manual_checklist.filter((_, idx) => idx !== index),
    });
  }

  return (
    <div className="models-stack">
      <Typography.Paragraph>
        所有架构统一执行 LeRobot 11 项校验。模板仅提供架构信息和人工核对清单。
      </Typography.Paragraph>

      <div className="models-soft-panel">
        <div className="models-panel-head">
          <div className="models-panel-title-block">
            <Typography.Text strong>
              人工核对清单（共 {value.manual_checklist.length} 项）
            </Typography.Text>
            <div className="models-sub-caption">
              在准入审核抽屉中向审核员展示，用于逐项核对语义、视角、夹爪与任务指令。
            </div>
          </div>
          <Button size="small" disabled={disabled} onClick={addChecklistItem}>
            新增清单项
          </Button>
        </div>
        {value.manual_checklist.length === 0 ? (
          <Typography.Text type="secondary">
            暂无人工清单项，可点击“新增清单项”自定义。
          </Typography.Text>
        ) : (
          <div className="models-stack">
            {value.manual_checklist.map((item, idx) => (
              <div key={`${item.key}-${String(idx)}`} className="models-checklist-item">
                <div className="models-panel-head">
                  <Space size="small">
                    <span className="models-step-num" aria-hidden="true">
                      {String(idx + 1)}
                    </span>
                    <Typography.Text strong>
                      {item.title.trim() || `清单项 ${String(idx + 1)}`}
                    </Typography.Text>
                  </Space>
                  <Space size="small">
                    <Switch
                      size="small"
                      aria-label={`清单项 ${String(idx + 1)} 必核`}
                      checked={item.required}
                      disabled={disabled}
                      onChange={(checked) => {
                        updateChecklistItem(idx, { required: checked });
                      }}
                    />
                    <Typography.Text type="secondary" className="models-sub-caption">
                      必核项
                    </Typography.Text>
                    <Button
                      size="small"
                      danger
                      disabled={disabled}
                      aria-label={`删除清单项 ${item.title || String(idx + 1)}`}
                      onClick={() => {
                        removeChecklistItem(idx);
                      }}
                    >
                      删除
                    </Button>
                  </Space>
                </div>
                <div className="models-form-grid">
                  <div className="models-field">
                    <label htmlFor={`checklist-key-${String(idx)}`} className="models-field-label">
                      标识 key（小写字母/数字/下划线）
                    </label>
                    <Input
                      id={`checklist-key-${String(idx)}`}
                      aria-label={`清单项 ${String(idx + 1)} 标识`}
                      value={item.key}
                      disabled={disabled}
                      onChange={(event) => {
                        updateChecklistItem(idx, { key: event.target.value });
                      }}
                    />
                  </div>
                  <div className="models-field">
                    <label
                      htmlFor={`checklist-title-${String(idx)}`}
                      className="models-field-label"
                    >
                      核对标题
                    </label>
                    <Input
                      id={`checklist-title-${String(idx)}`}
                      aria-label={`清单项 ${String(idx + 1)} 标题`}
                      value={item.title}
                      disabled={disabled}
                      onChange={(event) => {
                        updateChecklistItem(idx, { title: event.target.value });
                      }}
                    />
                  </div>
                </div>
                <div className="models-field">
                  <label htmlFor={`checklist-desc-${String(idx)}`} className="models-field-label">
                    核对说明
                  </label>
                  <Input
                    id={`checklist-desc-${String(idx)}`}
                    aria-label={`清单项 ${String(idx + 1)} 说明`}
                    value={item.description}
                    disabled={disabled}
                    onChange={(event) => {
                      updateChecklistItem(idx, { description: event.target.value });
                    }}
                  />
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
