// AgiBot（Alpha 与 G2）共用的存储根扫描与目标路径选择器；只传存储根名和规范相对路径。
import { useState, type ReactElement } from "react";
import { Alert, Button, Input, Select, Space, Typography } from "antd";
import { useStorageRoots } from "../storage/queries";
import { DiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import "./cleaning.css";

type StorageRootItem = NonNullable<ReturnType<typeof useStorageRoots>["data"]>["items"][number];

export interface WorkflowDestinationState {
  /** 存储根实时扫描查询。 */ readonly roots: ReturnType<typeof useStorageRoots>;
  /** 当前选中的可写存储根名称；尚无在线可写根时为空。 */ readonly outputRoot: string | undefined;
  /** 切换输出存储根。 */ readonly setOutputRoot: (value: string) => void;
  /** 当前输入的目标相对路径（所选存储根下的根目录）。 */ readonly targetDir: string;
  /** 修改目标相对路径。 */ readonly setTargetDir: (value: string) => void;
  /** 选中存储根的完整快照。 */ readonly selectedRoot: StorageRootItem | undefined;
  /** 目标路径格式错误说明；合法时为 null。 */ readonly pathError: string | null;
  /** 存储根不可用原因；就绪时为 null。 */ readonly storageError: string | null;
  /** 是否允许以此落点提交确认。 */ readonly ready: boolean;
}

/**
 * 校验同根相对目标路径，禁止绝对路径、反斜杠与上级目录引用。
 * @param value - 用户输入的相对目录文本。
 * @returns 错误提示文案；格式合法时返回 null。
 * @throws 无。
 * @sideEffects 无。
 * @timeSemantics 纯同步校验。
 */
export function validateTargetDir(value: string): string | null {
  if (!value || value.trim() !== value) return "目标路径不能为空，且首尾不能有空格。";
  if (value.startsWith("/") || value.endsWith("/"))
    return "目标路径请填写相对路径，不要以 / 开头或结尾。";
  if (value.includes("\\") || value.includes("\0")) return "目标路径不能包含反斜杠或非法字符。";
  const parts = value.split("/");
  if (parts.some((part) => !part || part === "." || part === ".."))
    return "目标路径不能包含空段、. 或 ..。";
  return null;
}

/**
 * 扫描可用存储根并管理输出存储根与目标相对路径状态。
 * @param defaultDir - 默认目标根目录（如 agibot_world_2026 或 agibot_world_alpha）。
 * @returns 可用于预览与确认两阶段的共享落点状态。
 * @throws Error 缺少账号上下文时由 useStorageRoots 抛出。
 * @sideEffects 进入抽屉时自动触发一次 GET /api/storage-roots 扫描，不修改存储。
 * @timeSemantics 每次打开抽屉或点击重新扫描时现场核对挂载状态。
 */
export function useWorkflowDestination(defaultDir: string): WorkflowDestinationState {
  const roots = useStorageRoots();
  const [chosenRoot, setChosenRoot] = useState<string | undefined>();
  const [targetDir, setTargetDir] = useState<string>(defaultDir);
  const items = roots.data?.items ?? [];
  const defaultWritable = items.find((item) => item.online && item.writable)?.name;
  const outputRoot = chosenRoot ?? defaultWritable;
  const selectedRoot = items.find((item) => item.name === outputRoot);
  const pathError = validateTargetDir(targetDir);
  const storageError = resolveStorageError(roots, selectedRoot);
  return {
    roots,
    outputRoot,
    setOutputRoot: setChosenRoot,
    targetDir,
    setTargetDir,
    selectedRoot,
    pathError,
    storageError,
    ready: !pathError && !storageError && !!outputRoot,
  };
}

function resolveStorageError(
  roots: ReturnType<typeof useStorageRoots>,
  selected: StorageRootItem | undefined,
): string | null {
  if (roots.isPending || roots.isFetching) return "正在扫描可用存储根…";
  if (roots.error) return "存储根扫描失败，请重新扫描。";
  const items = roots.data.items;
  if (!items.some((item) => item.online && item.writable))
    return "没有在线且可写的存储根，无法输出转换产物。";
  if (!selected?.online || !selected.writable) return "已选存储根不可用，请重新选择。";
  return null;
}

function rootLabel(item: StorageRootItem): string {
  const readonlyText = item.writable ? "" : "（只读）";
  const offlineText = item.online ? "" : `（离线：${item.reason ?? "未知"}）`;
  return `${item.name} · ${item.path}${readonlyText}${offlineText}`;
}

function previewOutputPath(
  selectedRoot: StorageRootItem | undefined,
  targetDir: string,
  pathError: string | null,
  sampleSuffix: string,
): string | null {
  if (!selectedRoot || pathError) return null;
  return `${selectedRoot.path.replace(/\/+$/, "")}/${targetDir}/${sampleSuffix}`;
}

/**
 * 渲染存储根选择器、目标相对路径输入框与最终落盘路径预览。
 * @param props - 组件属性。
 * @param props.destination - 共享落点状态。
 * @param props.disabled - 锁定态（如已确认或提交中）。
 * @param props.sampleSuffix - 示例任务路径后缀，用于向用户直观展示最终目录结构。
 * @returns 统一的存储落点表单区。
 * @throws 无。
 * @sideEffects 点击重新扫描时触发 GET /api/storage-roots。
 * @timeSemantics 仅反映当前扫描快照与用户输入。
 */
export function WorkflowDestinationFields(props: {
  readonly destination: WorkflowDestinationState;
  readonly disabled?: boolean;
  readonly sampleSuffix: string;
}): ReactElement {
  const { destination, disabled = false, sampleSuffix } = props;
  const {
    roots,
    outputRoot,
    setOutputRoot,
    targetDir,
    setTargetDir,
    selectedRoot,
    pathError,
    storageError,
  } = destination;
  const items = roots.data?.items ?? [];
  const previewPath = previewOutputPath(selectedRoot, targetDir, pathError, sampleSuffix);
  return (
    <Space orientation="vertical" className="workflow-destination">
      <Space wrap align="center">
        <Typography.Text strong>输出存储根：</Typography.Text>
        <Select
          aria-label="输出存储根"
          className="workflow-destination-select"
          placeholder="选择可用可写存储根"
          disabled={disabled || roots.isFetching}
          value={outputRoot}
          onChange={setOutputRoot}
          options={items.map((item) => ({
            value: item.name,
            label: rootLabel(item),
            disabled: !item.online || !item.writable,
          }))}
        />
        <Button
          disabled={disabled}
          loading={roots.isFetching}
          onClick={() => {
            void roots.refetch();
          }}
        >
          重新扫描存储根
        </Button>
      </Space>
      <Space wrap align="center">
        <Typography.Text strong>目标路径（相对存储根）：</Typography.Text>
        <Input
          aria-label="目标路径"
          className="workflow-destination-input"
          disabled={disabled}
          value={targetDir}
          placeholder="例如 agibot_world_2026"
          onChange={(event) => {
            setTargetDir(event.target.value);
          }}
        />
      </Space>
      {previewPath && (
        <Typography.Text type="secondary">
          最终输出位置：{previewPath}（入库成功后自动清理暂存中间产物）
        </Typography.Text>
      )}
      {pathError && <Alert type="warning" title={pathError} />}
      {storageError && !roots.error && <Alert type="info" title={storageError} />}
      {roots.error && <DiagnosticCard failure={toFailureView(roots.error)} />}
    </Space>
  );
}
