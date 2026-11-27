import "./tools.css";
// 极简通用工具库页面（ADR 0013）：动态扫描清单、按声明渲染表单、提交预检或运行并直跳实时流式日志。
import { useEffect, useState, type ReactElement } from "react";
import {
  Alert,
  Breadcrumb,
  Button,
  Card,
  Empty,
  Flex,
  Form,
  Input,
  InputNumber,
  Radio,
  Select,
  Switch,
  Tag,
  Typography,
} from "antd";
import { useMutation, useQuery } from "@tanstack/react-query";
import { getRouteApi, useNavigate } from "@tanstack/react-router";
import { useAccountClient } from "../accounts/runtime";
import { listDatasets } from "../api/datasets";
import { toFailureView } from "../api/problems";
import {
  listTools,
  submitToolPreflight,
  submitToolRun,
  type ToolParam,
  type ToolSummary,
} from "../api/tools";
import { DiagnosticCard } from "../DiagnosticCard";
import { useStorageRoots } from "../storage/queries";

const toolsRoute = getRouteApi("/tools");

/** /tools 页面允许的 URL 搜索参数，用于从数据集详情页预选数据集或工具。 */
export interface ToolsSearch {
  /** 预选的输入数据集永久编号。 */
  datasetId?: string;
  /** 预选的工具标识。 */
  toolId?: string;
}

/**
 * 校验 /tools 路由的 URL 搜索参数。
 * @param raw - 路由解析得到的原始查询对象。
 * @returns 安全的 ToolsSearch 对象，忽略非字符串项。
 * @throws 无。
 * @sideEffects 无。
 * @timeSemantics 同步纯函数。
 */
export function validateToolsSearch(raw: Record<string, unknown>): ToolsSearch {
  const datasetId =
    typeof raw.datasetId === "string" && raw.datasetId.trim() ? raw.datasetId.trim() : undefined;
  const toolId =
    typeof raw.toolId === "string" && raw.toolId.trim() ? raw.toolId.trim() : undefined;
  return { datasetId, toolId };
}

/**
 * 极简通用工具库页面：动态展示所有 rdp-tool.toml 工具并提供统一运行与预检表单。
 * @returns 工具列表与动态表单视图；提交后跳转至 /jobs/$jobId 观看实时流式输出。
 * @throws 无；请求失败由 DiagnosticCard 显示。
 * @sideEffects 查询 /api/tools、/api/datasets 与 /api/storage-roots；提交写作业接口并导航。
 * @timeSemantics 进页与手动点刷新时现场扫描工具库，无轮询、无自动重试。
 */
export function ToolsPage(): ReactElement {
  const search = toolsRoute.useSearch();
  const client = useAccountClient();
  const [selectedId, setSelectedId] = useState<string | undefined>(search.toolId);
  const toolsQuery = useQuery({
    queryKey: ["tools", "list"],
    queryFn: ({ signal }) => listTools({ client, payload: undefined, signal }),
    retry: false,
    staleTime: 0,
    gcTime: 0,
  });
  const items = toolsQuery.data?.items ?? [];
  const activeTool = pickActiveTool(items, selectedId);
  return (
    <section className="tools-page">
      <header className="tools-header">
        <Breadcrumb items={[{ title: "工具库" }]} />
        <Flex align="center" justify="space-between" wrap gap="middle">
          <Typography.Title level={2} className="tools-title">
            工具库
          </Typography.Title>
          <Button
            loading={toolsQuery.isFetching}
            onClick={() => {
              void toolsQuery.refetch();
            }}
          >
            重新扫描工具清单
          </Button>
        </Flex>
        {toolsQuery.data && (
          <Typography.Text type="secondary">
            扫描目录：{toolsQuery.data.tools_dir}（支持 &lt;工具名&gt;/rdp-tool.toml 与
            _manifests/*.toml，无需重启服务）
          </Typography.Text>
        )}
      </header>
      {toolsQuery.isError && <DiagnosticCard failure={toFailureView(toolsQuery.error)} />}
      <ToolsContent
        pending={toolsQuery.isPending}
        hasError={toolsQuery.isError}
        items={items}
        activeTool={activeTool}
        initialDatasetId={search.datasetId}
        onSelect={setSelectedId}
      />
    </section>
  );
}

function pickActiveTool(items: ToolSummary[], selectedId?: string): ToolSummary | undefined {
  return (
    items.find((item) => item.tool_id === selectedId) ??
    items.find((item) => item.status === "ready") ??
    items[0]
  );
}

function ToolsContent(props: {
  pending: boolean;
  hasError: boolean;
  items: ToolSummary[];
  activeTool: ToolSummary | undefined;
  initialDatasetId?: string;
  onSelect: (id: string) => void;
}): ReactElement {
  if (!props.pending && props.items.length === 0 && !props.hasError) {
    return (
      <Card>
        <Empty description="尚未发现工具清单（请在工具目录放置 rdp-tool.toml 或在 _manifests/ 放外置清单）" />
      </Card>
    );
  }
  return (
    <div className="tools-layout">
      <div className="tools-list" role="list" aria-label="工具清单列表">
        {props.items.map((tool) => (
          <ToolListCard
            key={tool.tool_id}
            tool={tool}
            active={props.activeTool?.tool_id === tool.tool_id}
            onSelect={() => {
              props.onSelect(tool.tool_id);
            }}
          />
        ))}
      </div>
      {props.activeTool && (
        <ToolLaunchCard
          key={`${props.activeTool.tool_id}:${props.initialDatasetId ?? ""}`}
          tool={props.activeTool}
          initialDatasetId={props.initialDatasetId}
        />
      )}
    </div>
  );
}

function ToolListCard(props: {
  tool: ToolSummary;
  active: boolean;
  onSelect: () => void;
}): ReactElement {
  const { tool, active, onSelect } = props;
  const className = active ? "tools-item-btn tools-item-active" : "tools-item-btn";
  return (
    <button type="button" className={className} onClick={onSelect}>
      <Flex justify="space-between" align="center" gap="small" wrap>
        <Typography.Text strong>{tool.name}</Typography.Text>
        <ToolStatusTag status={tool.status} />
      </Flex>
      <Typography.Text className="tools-item-meta">
        {tool.tool_id} · v{tool.version}
        {tool.requires_gpu ? " · GPU" : ""}
      </Typography.Text>
      {tool.description && <Typography.Text type="secondary">{tool.description}</Typography.Text>}
    </button>
  );
}

function ToolStatusTag(props: { status: ToolSummary["status"] }): ReactElement {
  if (props.status === "ready") return <Tag color="success">可用</Tag>;
  if (props.status === "missing_executable") return <Tag color="warning">缺少程序</Tag>;
  return <Tag color="error">清单无效</Tag>;
}

interface LaunchFormValues {
  inputMode: "dataset" | "path";
  dataset_id?: string;
  input_path?: string;
  output_root?: string;
  target_dir: string;
  dataset_name?: string;
  auto_ingest: boolean;
  params: Record<string, string | number | boolean | undefined>;
}

function ToolLaunchCard(props: { tool: ToolSummary; initialDatasetId?: string }): ReactElement {
  const { tool, initialDatasetId } = props;
  const client = useAccountClient();
  const navigate = useNavigate();
  const [form] = Form.useForm<LaunchFormValues>();
  const [inputMode, setInputMode] = useState<"dataset" | "path">("dataset");
  const roots = useStorageRoots();
  const datasets = useQuery({
    queryKey: ["tools", "dataset-options"],
    queryFn: ({ signal }) => listDatasets({ client, payload: { limit: 100, offset: 0 }, signal }),
    retry: false,
    staleTime: 0,
  });
  const writableRoots = (roots.data?.items ?? []).filter((item) => item.writable);
  const defaultWritableRoot = pickDefaultWritableRoot(writableRoots);
  useDefaultOutputRoot(form, defaultWritableRoot);
  const runMutation = useMutation({
    mutationFn: (values: LaunchFormValues) =>
      submitToolRun({
        client,
        toolId: tool.tool_id,
        payload: buildRunPayload(values),
        signal: new AbortController().signal,
      }),
    onSuccess: (job) => {
      void navigate({ to: "/jobs/$jobId", params: { jobId: job.job_id } });
    },
  });
  const preflightMutation = useMutation({
    mutationFn: (values: LaunchFormValues) =>
      submitToolPreflight({
        client,
        toolId: tool.tool_id,
        payload: buildPreflightPayload(values),
        signal: new AbortController().signal,
      }),
    onSuccess: (job) => {
      void navigate({ to: "/jobs/$jobId", params: { jobId: job.job_id } });
    },
  });
  if (tool.status !== "ready") {
    return (
      <Card title={`${tool.name}（${tool.tool_id}）`}>
        <Alert
          type="error"
          title="该工具当前不可运行"
          description={tool.error ?? "请检查清单配置"}
        />
      </Card>
    );
  }
  const datasetOptions = (datasets.data?.items ?? [])
    .filter((item) => Boolean(item.dataset_id))
    .map((item) => ({
      value: item.dataset_id ?? "",
      label: `${item.name}（${item.dataset_id ?? ""}）`,
    }));
  return (
    <Card title={`${tool.name}（${tool.tool_id}）`}>
      <Form<LaunchFormValues>
        form={form}
        layout="vertical"
        initialValues={{
          inputMode: "dataset",
          dataset_id: initialDatasetId,
          output_root: defaultWritableRoot,
          target_dir: "转换",
          auto_ingest: true,
          params: defaultParamValues(tool.params),
        }}
        onFinish={(values) => {
          runMutation.mutate(values);
        }}
      >
        <ToolMetaTags tool={tool} />
        <ToolInputFields
          inputMode={inputMode}
          onInputModeChange={setInputMode}
          datasetLoading={datasets.isPending}
          datasetOptions={datasetOptions}
        />
        {tool.params.map((param) => (
          <DynamicParamField key={param.key} param={param} />
        ))}
        <ToolOutputFields
          layout={tool.output_layout}
          rootsLoading={roots.isPending}
          writableRoots={writableRoots}
        />
        <ToolLaunchActions
          hasPreflight={tool.has_preflight}
          runMutation={runMutation}
          preflightMutation={preflightMutation}
          onPreflight={() => {
            preflightMutation.mutate(form.getFieldsValue());
          }}
        />
      </Form>
    </Card>
  );
}

function pickDefaultWritableRoot(
  writableRoots: { name: string; online: boolean }[],
): string | undefined {
  return (writableRoots.find((item) => item.online) ?? writableRoots[0])?.name;
}

function useDefaultOutputRoot(
  form: ReturnType<typeof Form.useForm<LaunchFormValues>>[0],
  defaultRoot: string | undefined,
): void {
  useEffect(() => {
    // 存储根列表异步返回后，AntD Form 不会重新应用 initialValues，需补填首个在线可写根。
    if (defaultRoot && !form.getFieldsValue().output_root) {
      form.setFieldValue("output_root", defaultRoot);
    }
  }, [defaultRoot, form]);
}

function buildRunPayload(values: LaunchFormValues) {
  return {
    dataset_id: values.inputMode === "dataset" ? (values.dataset_id ?? null) : null,
    link_name: null,
    input_path: values.inputMode === "path" ? (values.input_path?.trim() ?? null) : null,
    params: cleanParams(values.params),
    output_root: values.output_root ?? "",
    target_dir: values.target_dir.trim() || "转换",
    dataset_name: values.dataset_name?.trim() || null,
    auto_ingest: values.auto_ingest,
  };
}

function buildPreflightPayload(values: LaunchFormValues) {
  return {
    dataset_id: values.inputMode === "dataset" ? (values.dataset_id ?? null) : null,
    link_name: null,
    input_path: values.inputMode === "path" ? (values.input_path?.trim() ?? null) : null,
    params: cleanParams(values.params),
  };
}

function ToolMetaTags(props: { tool: ToolSummary }): ReactElement {
  return (
    <Flex gap="small" wrap>
      {props.tool.formats.map((fmt) => (
        <Tag key={fmt}>格式：{fmt}</Tag>
      ))}
      {props.tool.robot_models.map((model) => (
        <Tag key={model}>型号：{model}</Tag>
      ))}
      <Tag>{props.tool.output_layout === "multi_subdir" ? "多子目录产物" : "单数据集产物"}</Tag>
    </Flex>
  );
}

function ToolInputFields(props: {
  inputMode: "dataset" | "path";
  onInputModeChange: (mode: "dataset" | "path") => void;
  datasetLoading: boolean;
  datasetOptions: { value: string; label: string }[];
}): ReactElement {
  return (
    <>
      <Form.Item name="inputMode" label="输入来源">
        <Radio.Group
          onChange={(event) => {
            props.onInputModeChange(event.target.value as "dataset" | "path");
          }}
          options={[
            { value: "dataset", label: "选择已登记数据集" },
            { value: "path", label: "输入存储根绝对路径" },
          ]}
        />
      </Form.Item>
      {props.inputMode === "dataset" ? (
        <Form.Item
          name="dataset_id"
          label="源数据集"
          rules={[{ required: true, message: "请选择源数据集" }]}
        >
          <Select
            showSearch
            placeholder="搜索并选择数据集"
            loading={props.datasetLoading}
            options={props.datasetOptions}
          />
        </Form.Item>
      ) : (
        <Form.Item
          name="input_path"
          label="源数据路径"
          rules={[{ required: true, message: "请输入存储根内的绝对路径" }]}
        >
          <Input placeholder="/mnt/dataset1/..." />
        </Form.Item>
      )}
    </>
  );
}

function ToolOutputFields(props: {
  layout: "single" | "multi_subdir";
  rootsLoading: boolean;
  writableRoots: { name: string; path: string; online: boolean }[];
}): ReactElement {
  return (
    <>
      <Form.Item
        name="output_root"
        label="输出可写存储根"
        rules={[{ required: true, message: "请选择可写存储根" }]}
      >
        <Select
          placeholder="选择可写存储根"
          loading={props.rootsLoading}
          options={props.writableRoots.map((root) => ({
            value: root.name,
            label: `${root.name}（${root.path}${root.online ? "" : " · 离线"}）`,
          }))}
        />
      </Form.Item>
      <Form.Item
        name="target_dir"
        label="正式入库相对目录"
        rules={[{ required: true, message: "请输入目标相对目录" }]}
      >
        <Input placeholder="例如：转换 或 agibot_world_alpha" />
      </Form.Item>
      {props.layout === "single" && (
        <Form.Item name="dataset_name" label="入库数据集名称（可选）">
          <Input placeholder="留空则按源名称自动生成" />
        </Form.Item>
      )}
      <Form.Item name="auto_ingest" label="退出码为 0 后自动入库" valuePropName="checked">
        <Switch />
      </Form.Item>
    </>
  );
}

function ToolLaunchActions(props: {
  hasPreflight: boolean;
  runMutation: { isPending: boolean; isError: boolean; error: unknown };
  preflightMutation: { isPending: boolean; isError: boolean; error: unknown };
  onPreflight: () => void;
}): ReactElement {
  return (
    <>
      <Flex gap="small" wrap>
        <Button type="primary" htmlType="submit" loading={props.runMutation.isPending}>
          运行工具
        </Button>
        {props.hasPreflight && (
          <Button loading={props.preflightMutation.isPending} onClick={props.onPreflight}>
            运行只读预检
          </Button>
        )}
      </Flex>
      {props.runMutation.isError && (
        <DiagnosticCard failure={toFailureView(props.runMutation.error)} />
      )}
      {props.preflightMutation.isError && (
        <DiagnosticCard failure={toFailureView(props.preflightMutation.error)} />
      )}
    </>
  );
}

function DynamicParamField(props: { param: ToolParam }): ReactElement {
  const { param } = props;
  const rules = param.required ? [{ required: true, message: `请填写 ${param.label}` }] : [];
  if (param.kind === "bool") {
    return (
      <Form.Item
        name={["params", param.key]}
        label={param.label}
        extra={param.help ?? undefined}
        valuePropName="checked"
      >
        <Switch />
      </Form.Item>
    );
  }
  return (
    <Form.Item
      name={["params", param.key]}
      label={param.label}
      extra={param.help ?? undefined}
      rules={rules}
    >
      {renderParamControl(param)}
    </Form.Item>
  );
}

function renderParamControl(param: ToolParam): ReactElement {
  if (param.kind === "select") {
    return (
      <Select
        allowClear={!param.required}
        options={param.options.map((opt) => ({ value: opt, label: opt }))}
      />
    );
  }
  if (param.kind === "int" || param.kind === "float") {
    return <InputNumber precision={param.kind === "int" ? 0 : undefined} />;
  }
  if (param.kind === "text") return <Input.TextArea rows={3} />;
  return <Input placeholder={param.flag ? `对应选项 ${param.flag}` : undefined} />;
}

function defaultParamValues(
  params: ToolParam[],
): Record<string, string | number | boolean | undefined> {
  const values: Record<string, string | number | boolean | undefined> = {};
  for (const param of params) {
    if (param.default !== null && param.default !== undefined) {
      values[param.key] = param.default;
    } else if (param.kind === "bool") {
      values[param.key] = false;
    }
  }
  return values;
}

function cleanParams(
  raw: Record<string, string | number | boolean | undefined> | undefined,
): Record<string, string | number | boolean> {
  const cleaned: Record<string, string | number | boolean> = {};
  if (!raw) return cleaned;
  for (const [key, value] of Object.entries(raw)) {
    if (value !== undefined && value !== "") cleaned[key] = value;
  }
  return cleaned;
}
