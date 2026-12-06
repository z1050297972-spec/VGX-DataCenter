// M1.5-10 单个位置的草稿投影；结构化顶层字段与 14 项说明解耦，不再向 14 项行内递归嵌套控件。
import type { ReactElement } from "react";
import { Button, Flex } from "antd";
import type { EditablePage } from "../api/fieldEditing";
import type { FieldEditingState } from "./fieldEditingState";
import { FieldInput, ModelReference } from "./FieldInputs";
import { useDatasetFilterOptions } from "./queries";

interface Props {
  /** 当前编辑会话。 */ state: FieldEditingState;
  /** 字段所属页，用于取得准确的文档与哈希。 */ data: EditablePage;
  /** 原始字段投影，路径不因布局变化而改写。 */ field: EditablePage["fields"][number];
}

/**
 * 在原位置直接编辑单个字段；型号与 FPS 附带原文件索引参考。
 */
export function InlineField(props: Props): ReactElement {
  const { state, data, field } = props;
  const vocabulary = useDatasetFilterOptions().data;
  return (
    <div className="field-inline">
      {field.path[0] === "robot_model" && (
        <ModelReference
          data={data}
          changes={state.changes}
          disabled={state.busy || state.stale}
          onApply={(nextModel) => {
            state.update(data, field, nextModel);
          }}
        />
      )}
      {field.path[0] === "fps" && (
        <Flex align="center" gap="small" wrap>
          <span>原文件 fps（索引参考）：{data.original_fps.join("、") || "未知"}</span>
          {data.original_fps.map((fps) => (
            <Button
              key={fps}
              size="small"
              type="link"
              disabled={state.busy || state.stale}
              onClick={() => {
                state.update(data, field, fps);
              }}
            >
              填入 {String(fps)}
            </Button>
          ))}
        </Flex>
      )}
      <FieldInput
        field={field}
        value={(state.changes[JSON.stringify([data.document, field.path])] ?? field).value}
        vocabulary={vocabulary}
        disabled={state.busy || state.stale}
        onOrigin={(origin) => {
          const originField = data.fields.find(
            (entry) => entry.path.length === 1 && entry.path[0] === "data_origin",
          );
          if (!originField) return;
          const current = (
            state.changes[JSON.stringify([data.document, originField.path])] ?? originField
          ).value;
          // 只补齐当前草稿的未知来源，不能覆盖用户已填或刚刚手动改过的来源。
          if (current === null || current === "" || current === "未知")
            state.update(data, originField, origin);
        }}
        onChange={(value) => {
          state.update(data, field, value);
        }}
      />
    </div>
  );
}
