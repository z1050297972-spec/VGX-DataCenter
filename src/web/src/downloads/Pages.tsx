import "./downloads.css";
// 下载页只管理表单与作业；计划、容量和文件系统操作均由 worker 完成。
import { useCallback, useEffect, useRef, useState, type ReactElement } from "react";
import {
  Alert,
  Breadcrumb,
  Button,
  Card,
  Col,
  Flex,
  Row,
  Checkbox,
  Form,
  Input,
  InputNumber,
  Select,
  Space,
  Typography,
  type FormInstance,
} from "antd";
import { createLink, getRouteApi, useNavigate, useRouter } from "@tanstack/react-router";
import { useAccountClient } from "../accounts/runtime";
import { submitDownload, type DownloadInput } from "../api/downloads";
import { toFailureView, type RequestFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { canWriteToStorageRoot } from "../api/storage";
import { useStorageRoots } from "../storage/queries";
import { Preview } from "./Preview";
import { Staging } from "./Staging";

const route = getRouteApi("/downloads");
const RouteLinkButton = createLink(Button);
const MIB = 1024 * 1024;
// 后端总限速上限为 10 GiB/s（10240 MiB/s），非零下限为 1024 B/s。
const MAX_LIMIT_MIB_PER_S = 10 * 1024;
const MAX_LIMIT_BYTES_PER_S = MAX_LIMIT_MIB_PER_S * MIB;
const MIN_NONZERO_LIMIT_BYTES_PER_S = 1024;
interface Values {
  repo_type: "dataset" | "model";
  repo_id: string;
  revision: string;
  storage_root: string;
  target_subdir?: string;
  exclude_video: boolean;
  exclude_cameras: string[];
  include_text: string;
  exclude_text: string;
  max_concurrent_downloads: number;
  max_connection_per_server: number;
  split: number;
  min_split_mib: number;
  max_overall_download_limit_mib_per_s: number;
  max_tries: number;
  retry_wait_s: number;
  space_ratio_percent: number;
  space_reserve_gib: number;
  auto_ingest: boolean;
}
const defaults: Values = {
  repo_type: "dataset",
  repo_id: "",
  revision: "main",
  storage_root: "",
  target_subdir: "",
  exclude_video: false,
  exclude_cameras: [],
  include_text: "",
  exclude_text: "",
  max_concurrent_downloads: 4,
  max_connection_per_server: 4,
  split: 4,
  min_split_mib: 20,
  max_overall_download_limit_mib_per_s: 0,
  max_tries: 5,
  retry_wait_s: 10,
  // M4-07：下载默认预留完整待下载量，再加 1 GiB 偏置。
  space_ratio_percent: 100,
  space_reserve_gib: 1,
  auto_ingest: false,
};

// 支持直接粘贴 Hugging Face 或 hf-mirror 完整仓库链接并自动提取 org/repo 与仓库类型。
function parseHuggingFaceRepoInput(
  raw: string,
): { repoId: string; repoType?: "dataset" | "model" } | null {
  const trimmed = raw.trim();
  const match =
    /^(?:https?:\/\/)?(?:www\.)?(?:huggingface\.co|hf-mirror\.com)\/([^?#]+)(?:[?#].*)?$/iu.exec(
      trimmed,
    );
  if (!match?.[1]) return null;
  const segments = match[1]
    .split("/")
    .map((segment) => segment.trim())
    .filter(Boolean);
  const [first, second, third] = segments;
  if (first === "datasets" && second && third) {
    return { repoId: `${second}/${third}`, repoType: "dataset" };
  }
  if (first === "models" && second && third) {
    return { repoId: `${second}/${third}`, repoType: "model" };
  }
  if (first && second && first !== "datasets" && first !== "models" && first !== "spaces") {
    return { repoId: `${first}/${second}` };
  }
  return null;
}

// glob 模式按行录入，空行不成为匹配规则；空数组保持服务端全部语义。
function patterns(text: string): string[] {
  return text
    .split("\n")
    .map((item) => item.trim())
    .filter(Boolean);
}
function payload(values: Values): DownloadInput {
  return {
    repo_type: values.repo_type,
    repo_id: values.repo_id.trim(),
    revision: values.revision.trim(),
    storage_root: values.storage_root,
    target_subdir: values.repo_type === "model" ? values.target_subdir?.trim() || null : null,
    include: patterns(values.include_text),
    exclude: patterns(values.exclude_text),
    exclude_video: values.exclude_video,
    // 只有数据集支持按相机名过滤；模型仓始终清空相机排除项，防止跨类型残留键触发 400。
    exclude_cameras: values.repo_type === "dataset" ? values.exclude_cameras : [],
    max_concurrent_downloads: values.max_concurrent_downloads,
    max_connection_per_server: values.max_connection_per_server,
    split: values.split,
    min_split_size_bytes: values.min_split_mib * MIB,
    max_overall_download_limit_bytes_per_s: Math.round(
      values.max_overall_download_limit_mib_per_s * MIB,
    ),
    max_tries: values.max_tries,
    retry_wait_s: values.retry_wait_s,
    space_ratio_percent: values.space_ratio_percent,
    space_reserve_gib: values.space_reserve_gib,
    ...(values.repo_type === "dataset" && values.auto_ingest ? { auto_ingest: true } : {}),
  };
}

/**
 * 在下载页填写参数、提交 worker 预览并确认下载。
 * @returns 参数表单、预览快照及诊断。
 * @throws Error 缺少路由或客户端提供器。
 * @sideEffects 只提交作业和读取状态；不访问存储根，不持久化表单或凭据。
 * @timeSemantics 预览时才观察容量；修改表单后须重新预览；离页取消请求。
 */
export function DownloadPage(): ReactElement {
  const search = route.useSearch();
  const navigate = useNavigate();
  if (search.invalidDownloadSearch) {
    return (
      <Alert
        type="error"
        showIcon
        title="下载页面参数不合法"
        description="当前地址栏中的预览或暂存作业编号格式无效，请重置页面参数后重新操作。"
        action={
          <Button
            size="small"
            onClick={() => {
              void navigate({ to: "/downloads", search: {} });
            }}
          >
            重置页面参数
          </Button>
        }
      />
    );
  }
  return (
    <section className="downloads-page">
      <header className="app-page-header">
        <Breadcrumb items={[{ title: "数据" }, { title: "下载" }]} />
        <Flex justify="space-between" align="center" wrap="wrap" gap="middle">
          <Typography.Title level={2} className="app-page-title">
            下载
          </Typography.Title>
          <Space wrap>
            <RouteLinkButton to="/jobs" search={{ type_name: "download" }}>
              查看下载作业
            </RouteLinkButton>
            <RouteLinkButton to="/tools">工具库</RouteLinkButton>
          </Space>
        </Flex>
      </header>
      <DownloadForm previewId={search.preview_job_id} />
      <Card>
        <Staging />
      </Card>
    </section>
  );
}

interface DownloadDraftMemory {
  previewId: string;
  values: Values;
}

// 按路由实例缓存预览提交时的表单草稿，避免 URL search 更新触发壳层重挂载时丢失已填参数。
const previewDraftByRouter = new WeakMap<object, DownloadDraftMemory>();

function DownloadForm({ previewId }: { previewId: string | undefined }): ReactElement {
  const routerInstance = useRouter();
  const navigate = useNavigate();
  const roots = useStorageRoots();
  const savedDraft = previewDraftByRouter.get(routerInstance);
  const initialFormValues =
    savedDraft && (!previewId || savedDraft.previewId === previewId) ? savedDraft.values : defaults;
  const [form] = Form.useForm<Values>();
  const repoType = Form.useWatch("repo_type", form);
  // Form.useWatch 在首帧挂载前实际返回 undefined，显式标出可空类型以兜底初始相机列表。
  const cameras = Form.useWatch("exclude_cameras", form) as string[] | undefined;
  const [advanced, setAdvanced] = useState(false);
  const [fields, setFields] = useState<ServerField[]>([]);
  // 切换仓库或重置参数后隐藏旧仓库预览卡片，避免旧相机复选框再次写回隐藏字段。
  const [dismissedPreviewId, setDismissedPreviewId] = useState<string | undefined>(undefined);
  const activePreviewId = previewId && previewId !== dismissedPreviewId ? previewId : undefined;
  const defaultWritableRoot = (roots.data?.items ?? []).find(
    (root) => root.online && canWriteToStorageRoot(root),
  )?.name;
  // 存储根列表加载后若尚未选择目标存储根，自动默认填入首个在线可写存储根。
  useEffect(() => {
    if (!defaultWritableRoot) return;
    const current = form.getFieldValue("storage_root") as string | undefined;
    if (!current) {
      form.setFieldValue("storage_root", defaultWritableRoot);
    }
  }, [defaultWritableRoot, form]);
  const reportFields = useCallback((errors: ServerField[]) => {
    if (errors.length) {
      setAdvanced(true);
      setFields(errors);
    }
  }, []);
  const clearDismissedPreview = useCallback(() => {
    setDismissedPreviewId(undefined);
  }, []);
  // 等高级区域挂载后再设置字段错误，避免收起的字段丢失服务端反馈。
  useEffect(() => {
    if (fields.length) form.setFields(fields);
  }, [form, advanced, fields]);
  const flow = useDownloadFlow(form, reportFields, clearDismissedPreview);
  const setCameras = useCallback(
    (value: string[]) => {
      form.setFieldValue("exclude_cameras", value);
    },
    [form],
  );
  // 仓库编号或仓库类型改变时，前序预览勾选的相机列表不再属于新目标，必须清空草稿与隐藏字段。
  const clearRepoCameraDraft = (): void => {
    previewDraftByRouter.delete(routerInstance);
    if (previewId) {
      setDismissedPreviewId(previewId);
    }
  };
  return (
    <section className="downloads-page">
      {roots.isError && <DiagnosticCard failure={toFailureView(roots.error)} />}
      {flow.failure && <DiagnosticCard failure={flow.failure} />}
      <Card>
        <Form
          form={form}
          layout="vertical"
          initialValues={initialFormValues}
          onValuesChange={(changed: Partial<Values>) => {
            setFields([]);
            if (typeof changed.repo_id === "string") {
              clearRepoCameraDraft();
              const parsed = parseHuggingFaceRepoInput(changed.repo_id);
              if (parsed) {
                form.setFieldsValue({
                  repo_id: parsed.repoId,
                  ...(parsed.repoType ? { repo_type: parsed.repoType } : {}),
                  exclude_cameras: [],
                });
                return;
              }
              form.setFieldValue("exclude_cameras", []);
              return;
            }
            if (changed.repo_type !== undefined) {
              clearRepoCameraDraft();
              form.setFieldValue("exclude_cameras", []);
            }
          }}
        >
          <Row gutter={16}>
            <Col xs={24} md={12}>
              <Form.Item name="repo_type" label="仓库类型" rules={[{ required: true }]}>
                <Select
                  options={[
                    { value: "dataset", label: "数据集" },
                    { value: "model", label: "模型" },
                  ]}
                />
              </Form.Item>
            </Col>
            <Col xs={24} md={12}>
              <Form.Item
                name="repo_id"
                label="仓库编号"
                rules={[{ required: true, whitespace: true, message: "请输入仓库编号" }]}
              >
                <Input
                  placeholder="命名空间/仓库（支持粘贴 Hugging Face 链接）"
                  onPaste={(event) => {
                    const pasted = event.clipboardData.getData("text");
                    const parsed = parseHuggingFaceRepoInput(pasted);
                    if (parsed) {
                      event.preventDefault();
                      setFields([]);
                      clearRepoCameraDraft();
                      form.setFieldsValue({
                        repo_id: parsed.repoId,
                        ...(parsed.repoType ? { repo_type: parsed.repoType } : {}),
                        exclude_cameras: [],
                      });
                    }
                  }}
                />
              </Form.Item>
            </Col>
            <Col xs={24} md={12}>
              <Form.Item
                name="revision"
                label="版本"
                rules={[{ required: true, whitespace: true, message: "请输入版本" }]}
              >
                <Input />
              </Form.Item>
            </Col>
            <Col xs={24} md={12}>
              <Form.Item
                name="storage_root"
                label="目标存储根"
                rules={[{ required: true, message: "请选择可写存储根" }]}
              >
                <Select
                  options={(roots.data?.items ?? [])
                    .filter((root) => canWriteToStorageRoot(root))
                    .map((root) => ({ value: root.name, label: root.name }))}
                />
              </Form.Item>
            </Col>
            {repoType === "model" && (
              <Col xs={24} md={12}>
                <Form.Item
                  name="target_subdir"
                  label="子目录"
                  extra="默认：命名空间/仓库@commit前12位"
                >
                  <Input placeholder="命名空间/仓库@commit前12位" />
                </Form.Item>
              </Col>
            )}
            <Col xs={24} md={12}>
              <Form.Item name="exclude_video" valuePropName="checked">
                <Checkbox>不要视频</Checkbox>
              </Form.Item>
            </Col>
            {repoType === "dataset" && (
              <Col xs={24} md={12}>
                <Form.Item name="auto_ingest" valuePropName="checked">
                  <Checkbox>下载完成后自动入库（无路径冲突时）</Checkbox>
                </Form.Item>
              </Col>
            )}
            <Form.Item name="exclude_cameras" hidden>
              <Input />
            </Form.Item>
            <Col xs={24} md={12}>
              <Form.Item
                name="max_overall_download_limit_mib_per_s"
                label="总限速（MiB/s）"
                extra="0 表示不限速；上限 10240 MiB/s（10 GiB/s）"
                rules={[
                  { required: true, message: "请输入总限速（0 表示不限速）" },
                  {
                    validator: (_, value: number) => {
                      if (!Number.isFinite(value) || value < 0)
                        return Promise.reject(new Error("限速不能为负数"));
                      const bytes = Math.round(value * MIB);
                      if (value > 0 && bytes < MIN_NONZERO_LIMIT_BYTES_PER_S)
                        return Promise.reject(new Error("限速须为 0 或至少 0.001 MiB/s"));
                      if (bytes > MAX_LIMIT_BYTES_PER_S)
                        return Promise.reject(new Error("限速不能超过 10240 MiB/s"));
                      return Promise.resolve();
                    },
                  },
                ]}
              >
                <InputNumber min={0} max={MAX_LIMIT_MIB_PER_S} />
              </Form.Item>
            </Col>
          </Row>
          <Button
            className="downloads-advanced-toggle"
            aria-label="高级参数"
            onClick={() => {
              setAdvanced(!advanced);
            }}
          >
            高级参数
          </Button>
          {advanced && <AdvancedFields />}
          <Flex gap="small" wrap="wrap">
            <Button
              aria-label="预览"
              onClick={() => {
                void flow.send(true);
              }}
              loading={flow.busy}
              disabled={flow.busy}
            >
              预览
            </Button>
            <Button
              aria-label="确认下载"
              type="primary"
              loading={flow.busy}
              onClick={() => {
                void flow.send(false);
              }}
              disabled={!flow.canSubmit}
            >
              确认下载
            </Button>
            <Button
              aria-label="重置参数"
              disabled={flow.busy}
              onClick={() => {
                previewDraftByRouter.delete(routerInstance);
                setFields([]);
                flow.clearFailure();
                if (previewId) {
                  setDismissedPreviewId(previewId);
                  void navigate({
                    to: "/downloads",
                    search: (previous) => ({
                      ...(previous.staging_job_id
                        ? { staging_job_id: previous.staging_job_id }
                        : {}),
                    }),
                  });
                }
                form.resetFields();
                form.setFieldsValue({
                  ...defaults,
                  storage_root: defaultWritableRoot ?? "",
                });
              }}
            >
              重置参数
            </Button>
          </Flex>
        </Form>
      </Card>
      {activePreviewId && (
        <Preview
          key={activePreviewId}
          jobId={activePreviewId}
          excluded={cameras ?? initialFormValues.exclude_cameras}
          onChange={setCameras}
          onReady={flow.onReady}
        />
      )}
    </section>
  );
}

function useDownloadFlow(
  form: FormInstance<Values>,
  reportFields: (fields: ServerField[]) => void,
  onPreviewSubmitted: () => void,
) {
  const routerInstance = useRouter();
  const client = useAccountClient();
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<RequestFailureView | null>(null);
  const active = useRef<AbortController | null>(null);
  useEffect(
    () => () => {
      active.current?.abort();
    },
    [],
  );
  const onReady = useCallback(() => undefined, []);
  const clearFailure = useCallback(() => {
    setFailure(null);
  }, []);
  async function send(preview: boolean): Promise<void> {
    if (active.current) return;
    try {
      await form.validateFields();
    } catch {
      return;
    }
    // getFieldsValue(true) 保留收起的高级字段及其默认值；不再强制要求先跑预览才能确认下载。
    const values = form.getFieldsValue(true) as Values;
    const input = payload(values);
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setFailure(null);
    try {
      const job = await submitDownload(client, input, preview, controller.signal);
      if (controller.signal.aborted) return;
      if (preview) {
        previewDraftByRouter.set(routerInstance, { previewId: job.job_id, values });
        onPreviewSubmitted();
        await navigate({
          to: "/downloads",
          search: (previous) => ({ ...previous, preview_job_id: job.job_id }),
        });
      } else {
        previewDraftByRouter.delete(routerInstance);
        await navigate({ to: "/jobs/$jobId", params: { jobId: job.job_id } });
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        const view = toFailureView(error);
        setFailure(view);
        reportFields(serverFields(view));
      }
    } finally {
      active.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  return {
    send,
    busy,
    failure,
    clearFailure,
    onReady,
    canSubmit: !busy,
  };
}

// 接口诊断中的字段位置只匹配已声明的安全白名单，永不把任意键当作表单路径。
const SERVER_FIELD_NAMES = new Map<string, keyof Values>([
  ["repo_type", "repo_type"],
  ["repo_id", "repo_id"],
  ["revision", "revision"],
  ["storage_root", "storage_root"],
  ["target_subdir", "target_subdir"],
  ["exclude_video", "exclude_video"],
  ["exclude_cameras", "exclude_cameras"],
  ["include", "include_text"],
  ["exclude", "exclude_text"],
  ["max_concurrent_downloads", "max_concurrent_downloads"],
  ["max_connection_per_server", "max_connection_per_server"],
  ["split", "split"],
  ["min_split_size_bytes", "min_split_mib"],
  ["max_overall_download_limit_bytes_per_s", "max_overall_download_limit_mib_per_s"],
  ["max_tries", "max_tries"],
  ["retry_wait_s", "retry_wait_s"],
  ["space_ratio_percent", "space_ratio_percent"],
  ["space_reserve_gib", "space_reserve_gib"],
  ["auto_ingest", "auto_ingest"],
]);
type ServerField = { name: keyof Values; errors: string[] };
function serverFields(failure: RequestFailureView): ServerField[] {
  if (failure.kind !== "problem" || failure.problem.status !== 422) return [];
  const messages = new Map<keyof Values, Set<string>>();
  for (const diagnostic of failure.problem.diagnostics) {
    const detail = diagnostic.actual.trim() || "服务器校验未通过，请检查输入。";
    for (const object of diagnostic.objects) {
      if (object.key !== "field") continue;
      const match = /^body\.([a-z0-9_]+)(?:[.\[]|$)/.exec(object.value);
      const field = match?.[1] ? SERVER_FIELD_NAMES.get(match[1]) : undefined;
      if (!field) continue;
      const bucket = messages.get(field) ?? new Set<string>();
      bucket.add(detail);
      messages.set(field, bucket);
    }
  }
  return Array.from(messages, ([name, errors]) => ({ name, errors: Array.from(errors) }));
}

// 数字上限与后端 DownloadParameters 一致；说明明确单位和不可动态修改的原因。
function AdvancedFields(): ReactElement {
  return (
    <section>
      <Typography.Text>除并发和总限速外，修改须取消后重新提交；续传不受影响。</Typography.Text>
      {/* M4-07：空间估算由 worker 执行，表单仅校验参数范围。 */}
      <Typography.Paragraph>
        空间检查：预览和开始下载时各查一次，按「所需空间 = 待下载大小 × 百分比 +
        偏置」计算；可用空间小于所需空间就不下载。默认 100%、1 GiB。
      </Typography.Paragraph>
      <Row gutter={16}>
        <Col xs={24} md={12}>
          <Form.Item
            name="space_ratio_percent"
            label="百分比（%）"
            rules={[{ required: true, type: "integer", min: 0, max: 1000 }]}
          >
            <InputNumber min={0} max={1000} precision={0} />
          </Form.Item>
        </Col>
        <Col xs={24} md={12}>
          <Form.Item
            name="space_reserve_gib"
            label="偏置（GiB）"
            rules={[{ required: true, type: "number", min: 0, max: 1024 }]}
          >
            <InputNumber min={0} max={1024} />
          </Form.Item>
        </Col>
        <Col xs={24} md={12}>
          <Form.Item
            name="max_concurrent_downloads"
            label="同时下几个文件"
            extra="默认 4，范围 1–16，可运行中调整"
            rules={[{ required: true }]}
          >
            <InputNumber min={1} max={16} precision={0} />
          </Form.Item>
        </Col>
        <Col xs={24} md={12}>
          <Form.Item
            name="max_connection_per_server"
            label="每服务器连接数"
            extra="默认 4，范围 1–16"
            rules={[{ required: true }]}
          >
            <InputNumber min={1} max={16} precision={0} />
          </Form.Item>
        </Col>
        <Col xs={24} md={12}>
          <Form.Item
            name="split"
            label="每文件分段数"
            extra="默认 4，范围 1–16"
            rules={[{ required: true }]}
          >
            <InputNumber min={1} max={16} precision={0} />
          </Form.Item>
        </Col>
        <Col xs={24} md={12}>
          <Form.Item
            name="min_split_mib"
            label="最小分段大小（MiB）"
            extra="默认 20 MiB，范围 1–1024 MiB"
            rules={[{ required: true }]}
          >
            <InputNumber min={1} max={1024} precision={0} />
          </Form.Item>
        </Col>
        <Col xs={24} md={12}>
          <Form.Item
            name="max_tries"
            label="重试次数"
            extra="默认 5，范围 1–20"
            rules={[{ required: true }]}
          >
            <InputNumber min={1} max={20} precision={0} />
          </Form.Item>
        </Col>
        <Col xs={24} md={12}>
          <Form.Item
            name="retry_wait_s"
            label="重试间隔（秒）"
            extra="默认 10 秒，范围 0–600 秒"
            rules={[{ required: true }]}
          >
            <InputNumber min={0} max={600} precision={0} />
          </Form.Item>
        </Col>
        <Col xs={24} md={12}>
          <Form.Item name="include_text" label="包含模式" extra="每行一个 glob，留空包含全部">
            <Input.TextArea />
          </Form.Item>
        </Col>
        <Col xs={24} md={12}>
          <Form.Item name="exclude_text" label="排除模式" extra="每行一个 glob，排除优先">
            <Input.TextArea />
          </Form.Item>
        </Col>
      </Row>
    </section>
  );
}
