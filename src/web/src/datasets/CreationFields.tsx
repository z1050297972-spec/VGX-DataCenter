import "./creation.css";
// 创建表单中的单条链接输入；只编辑生成的类型，不复制服务端格式目录映射。
import type { ReactElement } from "react";
import { Card, Input, Select } from "antd";
import type { CreationOptions, LinkPreviewInput } from "../api/datasetCreation";
import { useStorageRoots } from "../storage/queries";

/** 链接字段的受控属性。 */
export interface LinkFieldsProps {
  /** 仅计划中的采集任务可留空；任一链接字段填入后仍需完整链接。 */
  optional?: boolean;
  /** 生成模型的单条链接，不包含操作者或存储配置。 */
  value: LinkPreviewInput["link"];
  /** 服务端格式登记。 */
  options: CreationOptions;
  /** 请求或恢复失败时禁用。 */
  disabled: boolean;
  /** 字段变化时交回整条链接。 */
  onChange: (value: LinkPreviewInput["link"]) => void;
}
/**
 * 编辑链接名、绝对目标及缺元信息时的格式。
 * @param props - 受控字段及登记选项。
 * @returns 无文件系统访问的输入区域。
 * @throws 无。
 * @sideEffects 只触发 onChange。
 * @timeSemantics 同步输入，请求在父表单提交时发生。
 */
export function LinkFields(props: LinkFieldsProps): ReactElement {
  const rootsQuery = useStorageRoots();
  const datasetRoots = (rootsQuery.data?.items ?? []).filter(
    (item) => (item as Partial<{ usage_kind: string }>).usage_kind !== "model_weights",
  );
  return (
    <Card title="02 链接">
      <fieldset disabled={props.disabled} className="creation-fields">
        <label>
          链接名
          <Input
            aria-label="链接名"
            required={
              !props.optional ||
              !!(props.value.name || props.value.target_path || props.value.fallback_format)
            }
            value={props.value.name}
            onChange={(event) => {
              props.onChange({ ...props.value, name: event.target.value });
            }}
          />
        </label>
        {datasetRoots.length > 0 && (
          <label>
            从存储盘选择起始路径（可选）
            <Select<string>
              virtual={false}
              allowClear
              aria-label="选择存储盘前缀"
              disabled={props.disabled}
              className="creation-select-full"
              placeholder="选择存储盘后，继续填写目录名"
              options={datasetRoots.map((root) => ({
                value: root.path.endsWith("/") ? root.path : `${root.path}/`,
                label: `${root.name}（${root.path}）`,
              }))}
              onChange={(prefix: string | undefined) => {
                if (prefix) {
                  props.onChange({ ...props.value, target_path: prefix });
                }
              }}
            />
          </label>
        )}
        <label>
          目标路径
          <Input
            aria-label="目标路径"
            required={
              !props.optional ||
              !!(props.value.name || props.value.target_path || props.value.fallback_format)
            }
            pattern="/.*"
            value={props.value.target_path}
            onChange={(event) => {
              props.onChange({ ...props.value, target_path: event.target.value });
            }}
          />
        </label>
        <label>
          无法自动识别时的数据格式
          <Select<string>
            virtual={false}
            aria-label="无法自动识别时的数据格式"
            disabled={props.disabled}
            className="creation-select-full"
            value={props.value.fallback_format ?? ""}
            options={[
              { value: "", label: "有 meta/info.json 时使用文件内容" },
              ...props.options.formats.map((item) => ({
                value: item.format,
                label:
                  (
                    {
                      lerobot: "LeRobot",
                      mcap: "MCAP",
                      archives: "压缩归档 (tar/tar.gz)",
                      hdf5: "HDF5",
                      agibot_native: "AgiBot 原生",
                      pika_native: "Pika 原生",
                    } as Record<string, string>
                  )[item.format] ?? item.format,
              })),
            ]}
            onChange={(value) => {
              props.onChange({ ...props.value, fallback_format: value || null });
            }}
          />
        </label>
        {props.optional && <p>计划中可不填第一条链接；采集到数据后再通过“新增软链”添加。</p>}
        <p className="creation-note">
          系统优先读取 meta/info.json。没有这个文件时，请手动选择格式。添加软链接不会修改原数据。
        </p>
      </fieldset>
    </Card>
  );
}
