// 模型架构 CheckSpec（LeRobot 兼容档位、L1/L2 阈值与 L3 人工清单项）可视化编辑器。
import type { ReactElement } from "react";
import { Button, Input, InputNumber, Select, Space, Switch, Typography } from "antd";
import {
  LEROBOT_PROFILE_LABELS,
  type CheckSpec,
  type LeRobotProfile,
  type ManualChecklistItemDef,
} from "../api/models";

const PROFILE_OPTIONS = (Object.keys(LEROBOT_PROFILE_LABELS) as LeRobotProfile[]).map((value) => ({
  value,
  label: LEROBOT_PROFILE_LABELS[value],
}));

const COMMON_VERSION_OPTIONS = ["2.0", "2.1", "3.0", "3.1"].map((version) => ({
  value: version,
  label: `v${version}`,
}));

const PROFILE_DEFAULT_VERSIONS: Record<LeRobotProfile, string[]> = {
  lerobot_0_3: ["2.0"],
  lerobot_0_4: ["2.1"],
  lerobot_0_5: ["3.0"],
  lerobot_0_6_plus: ["3.0", "3.1"],
  custom: ["2.0", "2.1", "3.0"],
};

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

/** 可视化编辑模型架构的 LeRobot 档位、L1 硬门槛、L2 软探测阈值及 L3 人工复核清单。 */
export function CheckSpecEditor({
  value,
  onChange,
  disabled = false,
}: CheckSpecEditorProps): ReactElement {
  function patch(partial: Partial<CheckSpec>): void {
    onChange({ ...value, ...partial });
  }

  function handleProfileChange(profile: LeRobotProfile): void {
    patch({
      lerobot_profile: profile,
      allowed_versions: PROFILE_DEFAULT_VERSIONS[profile],
    });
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
      <div className="models-soft-panel">
        <div className="models-panel-title-block">
          <Typography.Text strong>LeRobot 版本兼容档位</Typography.Text>
          <span className="models-sub-caption">决定该架构允许接入的数据集版本号范围</span>
        </div>
        <div className="models-form-grid">
          <div className="models-field">
            <label htmlFor="spec-lerobot-profile" className="models-field-label">
              LeRobot 兼容档位
            </label>
            <Select<LeRobotProfile>
              id="spec-lerobot-profile"
              aria-label="LeRobot 兼容档位"
              value={value.lerobot_profile}
              options={PROFILE_OPTIONS}
              disabled={disabled}
              onChange={handleProfileChange}
            />
          </div>
          <div className="models-field">
            <label htmlFor="spec-allowed-versions" className="models-field-label">
              允许的 LeRobot 版本号
            </label>
            <Select<string[]>
              id="spec-allowed-versions"
              aria-label="允许的 LeRobot 版本号"
              mode="tags"
              value={value.allowed_versions}
              options={COMMON_VERSION_OPTIONS}
              disabled={disabled}
              placeholder="如 2.1, 3.0"
              onChange={(versions) => {
                patch({ allowed_versions: versions });
              }}
            />
          </div>
        </div>
      </div>

      <div className="models-soft-panel">
        <div className="models-panel-head">
          <div className="models-panel-title-block">
            <Typography.Text strong>L1 硬门槛（不通过即阻断准入）</Typography.Text>
            <span className="models-sub-caption">
              任一项未满足将直接判为不通过，避免训练阶段报错
            </span>
          </div>
          <span className="models-step-pill-note">阻断项</span>
        </div>
        {/* 统一 2×2 开关卡片：覆盖基础路径/视频编码与纯 pyarrow 静态结构硬门槛。 */}
        <div className="models-toggle-grid">
          <div className="models-toggle-card">
            <div className="models-toggle-head">
              <Typography.Text strong>禁止路径含空格</Typography.Text>
              <Switch
                size="small"
                aria-label="禁止路径含空格"
                checked={value.forbid_path_whitespace}
                disabled={disabled}
                onChange={(checked) => {
                  patch({ forbid_path_whitespace: checked });
                }}
              />
            </div>
            <div className="models-sub-caption">避免路径空格导致训练脚本或命令行参数拆分异常</div>
          </div>
          <div className="models-toggle-card">
            <div className="models-toggle-head">
              <Typography.Text strong>要求视频零 B 帧</Typography.Text>
              <Switch
                size="small"
                aria-label="要求视频零 B 帧"
                checked={value.require_zero_b_frames}
                disabled={disabled}
                onChange={(checked) => {
                  patch({ require_zero_b_frames: checked });
                }}
              />
            </div>
            <div className="models-sub-caption">确保随机帧定位准确，避免解码抖动或时间轴偏移</div>
          </div>
          <div className="models-toggle-card">
            <div className="models-toggle-head">
              <Typography.Text strong>校验标量列未包裹为 list</Typography.Text>
              <Switch
                size="small"
                aria-label="校验标量列未包裹为 list"
                checked={value.require_scalar_columns_unwrapped}
                disabled={disabled}
                onChange={(checked) => {
                  patch({ require_scalar_columns_unwrapped: checked });
                }}
              />
            </div>
            <div className="models-sub-caption">
              拦截 shape:[1] 标量列在 Parquet 中存为 list/fixed_size_list，防止 lerobot==0.4.2 报
              TypeError
            </div>
          </div>
          <div className="models-toggle-card">
            <div className="models-toggle-head">
              <Typography.Text strong>校验 v3.0 tasks.parquet 字符串索引</Typography.Text>
              <Switch
                size="small"
                aria-label="校验 v3.0 tasks.parquet 字符串索引"
                checked={value.require_v3_tasks_string_index}
                disabled={disabled}
                onChange={(checked) => {
                  patch({ require_v3_tasks_string_index: checked });
                }}
              />
            </div>
            <div className="models-sub-caption">
              拦截 v3.0 meta/tasks.parquet 缺少字符串索引，防止 LingBot 读出整数而非任务指令
            </div>
          </div>
        </div>
        <div className="models-form-grid-three">
          <div className="models-field">
            <label htmlFor="spec-min-fps" className="models-field-label">
              最低 FPS
            </label>
            <InputNumber
              id="spec-min-fps"
              aria-label="最低 FPS"
              className="models-full-width"
              min={0.1}
              step={1}
              value={value.min_fps}
              disabled={disabled}
              onChange={(next) => {
                if (typeof next === "number") patch({ min_fps: next });
              }}
            />
          </div>
          <div className="models-field">
            <label htmlFor="spec-sample-episodes" className="models-field-label">
              快速抽样集数
            </label>
            <InputNumber
              id="spec-sample-episodes"
              aria-label="快速抽样集数"
              className="models-full-width"
              min={1}
              max={500}
              precision={0}
              value={value.sample_episodes}
              disabled={disabled}
              onChange={(next) => {
                if (typeof next === "number") patch({ sample_episodes: next });
              }}
            />
          </div>
          <div className="models-field">
            <label htmlFor="spec-ffprobe-timeout" className="models-field-label">
              ffprobe 超时（秒）
            </label>
            <InputNumber
              id="spec-ffprobe-timeout"
              aria-label="ffprobe 超时（秒）"
              className="models-full-width"
              min={1}
              max={300}
              value={value.ffprobe_timeout_s}
              disabled={disabled}
              onChange={(next) => {
                if (typeof next === "number") patch({ ffprobe_timeout_s: next });
              }}
            />
          </div>
        </div>
      </div>

      <div className="models-soft-panel">
        <div className="models-panel-head">
          <div className="models-panel-title-block">
            <Typography.Text strong>L2 软探测阈值（命中触发告警提示）</Typography.Text>
            <span className="models-sub-caption">超出阈值仅标黄提醒，不会阻断数据通过</span>
          </div>
          <span className="models-step-pill-note">告警提示</span>
        </div>
        <div className="models-form-grid-three">
          <div className="models-field">
            <label htmlFor="spec-max-fps-warn" className="models-field-label">
              最高 FPS 告警上限（留空不限）
            </label>
            <InputNumber
              id="spec-max-fps-warn"
              aria-label="最高 FPS 告警上限"
              className="models-full-width"
              min={1}
              value={value.max_fps_warn}
              disabled={disabled}
              onChange={(next) => {
                patch({ max_fps_warn: typeof next === "number" ? next : null });
              }}
            />
          </div>
          <div className="models-field">
            <label htmlFor="spec-max-state-dim" className="models-field-label">
              最大状态维度告警（留空不限）
            </label>
            <InputNumber
              id="spec-max-state-dim"
              aria-label="最大状态维度告警"
              className="models-full-width"
              min={1}
              precision={0}
              value={value.max_state_dim_warn}
              disabled={disabled}
              onChange={(next) => {
                patch({ max_state_dim_warn: typeof next === "number" ? next : null });
              }}
            />
          </div>
          <div className="models-field">
            <label htmlFor="spec-min-cameras" className="models-field-label">
              最少相机路数告警
            </label>
            <InputNumber
              id="spec-min-cameras"
              aria-label="最少相机路数告警"
              className="models-full-width"
              min={0}
              precision={0}
              value={value.min_cameras_warn}
              disabled={disabled}
              onChange={(next) => {
                if (typeof next === "number") patch({ min_cameras_warn: next });
              }}
            />
          </div>
          <div className="models-field">
            <label htmlFor="spec-min-frames" className="models-field-label">
              单集最少帧数告警
            </label>
            <InputNumber
              id="spec-min-frames"
              aria-label="单集最少帧数告警"
              className="models-full-width"
              min={1}
              precision={0}
              value={value.min_episode_frames_warn}
              disabled={disabled}
              onChange={(next) => {
                if (typeof next === "number") patch({ min_episode_frames_warn: next });
              }}
            />
          </div>
          <div className="models-field">
            <label htmlFor="spec-wide-aspect" className="models-field-label">
              超宽画幅比告警
            </label>
            <InputNumber
              id="spec-wide-aspect"
              aria-label="超宽画幅比告警"
              className="models-full-width"
              min={0.5}
              step={0.1}
              value={value.wide_aspect_ratio_warn}
              disabled={disabled}
              onChange={(next) => {
                if (typeof next === "number") patch({ wide_aspect_ratio_warn: next });
              }}
            />
          </div>
          <div className="models-field">
            <label htmlFor="spec-same-frame" className="models-field-label">
              action==state 整体同帧阈值
            </label>
            <InputNumber
              id="spec-same-frame"
              aria-label="action==state 整体同帧阈值"
              className="models-full-width"
              min={0}
              max={1}
              step={0.05}
              value={value.same_frame_overall_threshold}
              disabled={disabled}
              onChange={(next) => {
                if (typeof next === "number") patch({ same_frame_overall_threshold: next });
              }}
            />
          </div>
        </div>
      </div>

      <div className="models-soft-panel">
        <div className="models-panel-head">
          <div className="models-panel-title-block">
            <Typography.Text strong>
              L3 人工复核清单（共 {value.manual_checklist.length} 项）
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
            暂无 L3 人工清单项，可点击“新增清单项”自定义。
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
