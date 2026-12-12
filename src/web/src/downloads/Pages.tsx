import "./downloads.css";
// 方案 A 开源下载工作台：实时生成零依赖 rdp-dl 终端命令，并可选通过极简工具引擎（ADR 0013）一键在平台后台执行同一 CLI。
import { useEffect, useRef, useState, type ReactElement } from "react";
import {
  Alert,
  Breadcrumb,
  Button,
  Card,
  Collapse,
  Flex,
  Form,
  Input,
  InputNumber,
  Radio,
  Select,
  Space,
  Switch,
  Tag,
  Typography,
  type FormInstance,
} from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createLink, getRouteApi, Link, useNavigate } from "@tanstack/react-router";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { getTokenState } from "../api/downloadToken";
import { toFailureView } from "../api/problems";
import { canWriteToStorageRoot, type StorageRoot } from "../api/storage";
import { listTools, submitToolPreflight, submitToolRun, type ToolSummary } from "../api/tools";
import { DiagnosticCard } from "../DiagnosticCard";
import { useStorageRoots } from "../storage/queries";
import {
  buildRdpDlCommands,
  parseRepoInput,
  type BuiltRdpDlCommands,
  type DownloadRepoType,
  type RdpDlCommandInput,
} from "./commandBuilder";
import { DownloadGuide } from "./DownloadGuide";

const RouteLinkButton = createLink(Button);
const downloadsRoute = getRouteApi("/downloads");

type IngestMode = "new_dataset" | "none";

const ENDPOINT_OPTIONS = [
  { value: "https://hf-mirror.com", label: "国内镜像（https://hf-mirror.com）" },
  { value: "https://huggingface.co", label: "官方站（https://huggingface.co）" },
];

const DEFAULT_DATASET_DIR = "开源下载";
const DEFAULT_MODEL_DIR = "模型权重";

interface WorkbenchState {
  repoInput: string;
  repoType: DownloadRepoType;
  revision: string;
  outputRoot?: string;
  targetDir: string;
  targetDirTouched: boolean;
  folderName: string;
  subdir: string;
  stripSubdir: boolean;
  excludeVideo: boolean;
  excludeCamera: string;
  include: string;
  exclude: string;
  workers: number;
  limitRate: number;
  endpoint: string;
  proxy: string;
  useSystemd: boolean;
  ingestMode: IngestMode;
}

interface DownloadFormChecks {
  repoCheck?: string;
  rootCheck?: string;
}

function isValidHfRepoId(repo: string): boolean {
  return /^[^/\s]+\/[^/\s]+$/u.test(repo.trim());
}

/**
 * 开源下载工作台（方案 A）：终端优先生成 rdp-dl 命令，同时支持在平台一键运行纯 CLI 后台任务。
 */
export function DownloadPage(): ReactElement {
  const search = downloadsRoute.useSearch();
  const client = useAccountClient();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const account = useCurrentAccount();
  const accountId = account.data?.account_id;
  const [form] = Form.useForm<DownloadFormChecks>();
  const roots = useStorageRoots();
  const tools = useQuery({
    queryKey: ["tools", accountId, "list"],
    enabled: !!account.data,
    queryFn: ({ signal }) => listTools({ client, payload: undefined, signal }),
    retry: false,
    staleTime: 0,
    gcTime: 0,
  });
  const isAdmin = account.data?.role === "administrator";
  const tokenQuery = useQuery({
    queryKey: ["downloads", accountId, "token"],
    queryFn: ({ signal }) => getTokenState(client, signal),
    enabled: isAdmin,
    retry: false,
    staleTime: 0,
  });

  const searchKey = `${search.repo ?? ""}\0${search.type ?? ""}`;
  const [syncedSearchKey, setSyncedSearchKey] = useState(searchKey);
  const [state, setState] = useState<WorkbenchState>(() =>
    createInitialState(search.repo, search.type ?? "dataset"),
  );
  if (syncedSearchKey !== searchKey) {
    setSyncedSearchKey(searchKey);
    setState(createInitialState(search.repo, search.type ?? "dataset"));
  }
  const writableRoots = (roots.data?.items ?? []).filter(
    (item) => canWriteToStorageRoot(item) && matchesRepoUsageKind(item, state.repoType),
  );
  const defaultRoot = pickDefaultRoot(writableRoots);

  const effectiveRootName = writableRoots.some((item) => item.name === state.outputRoot)
    ? state.outputRoot
    : defaultRoot;
  const selectedRoot = writableRoots.find((item) => item.name === effectiveRootName);
  const rdpDlTool = tools.data?.items.find((item) => item.tool_id === "rdp-dl");
  const built = buildRdpDlCommands(toCommandInput(state, selectedRoot?.path));
  const validationRef = useRef<{ repo: string; outputRoot: string | undefined }>({
    repo: built.repo,
    outputRoot: effectiveRootName,
  });
  useEffect(() => {
    validationRef.current = { repo: built.repo, outputRoot: effectiveRootName };
  }, [built.repo, effectiveRootName]);

  const runMutation = useMutation({
    mutationFn: () => {
      const targetDir = state.targetDir.trim() || defaultTargetDir(state.repoType);
      const ingestMode: IngestMode = state.repoType === "model" ? "none" : state.ingestMode;
      const customName = state.folderName.trim() || null;
      return submitToolRun({
        client,
        toolId: "rdp-dl",
        payload: {
          mode: "download",
          dataset_id: null,
          link_name: null,
          input_path: null,
          params: built.toolParams,
          output_root: effectiveRootName ?? "",
          target_dir: targetDir,
          dataset_name: ingestMode === "new_dataset" ? customName : null,
          ingest_mode: ingestMode,
          auto_ingest: ingestMode === "new_dataset",
        },
        signal: new AbortController().signal,
      });
    },
    onSuccess: (job) => {
      void queryClient.invalidateQueries({ queryKey: ["jobs"] });
      void queryClient.invalidateQueries({ queryKey: ["scheduling"] });
      void navigate({ to: "/jobs/$jobId", params: { jobId: job.job_id } });
    },
  });

  const preflightMutation = useMutation({
    mutationFn: () =>
      submitToolPreflight({
        client,
        toolId: "rdp-dl",
        payload: {
          mode: "download",
          dataset_id: null,
          link_name: null,
          input_path: null,
          params: built.toolParams,
        },
        signal: new AbortController().signal,
      }),
    onSuccess: (job) => {
      void queryClient.invalidateQueries({ queryKey: ["jobs"] });
      void queryClient.invalidateQueries({ queryKey: ["scheduling"] });
      void navigate({ to: "/jobs/$jobId", params: { jobId: job.job_id } });
    },
  });

  function updateRepoInput(raw: string): void {
    form.setFields([{ name: "repoCheck", errors: [] }]);
    const parsed = parseRepoInput(raw, state.repoType);
    setState((prev) => {
      const nextType = parsed.detectedFromUrl ? parsed.repoType : prev.repoType;
      const nextTargetDir = prev.targetDirTouched ? prev.targetDir : defaultTargetDir(nextType);
      const nextIngest: IngestMode =
        nextType === "model" ? "none" : parsed.detectedFromUrl ? "new_dataset" : prev.ingestMode;
      return {
        ...prev,
        repoInput: raw,
        repoType: nextType,
        targetDir: nextTargetDir,
        ingestMode: nextIngest,
        ...(parsed.revision ? { revision: parsed.revision } : {}),
        ...(parsed.subdir ? { subdir: parsed.subdir } : {}),
      };
    });
  }

  function updateRepoType(nextType: DownloadRepoType): void {
    setState((prev) => ({
      ...prev,
      repoType: nextType,
      targetDir: prev.targetDirTouched ? prev.targetDir : defaultTargetDir(nextType),
      ingestMode: nextType === "model" ? "none" : "new_dataset",
    }));
  }

  async function handleRunSubmit(): Promise<void> {
    try {
      await form.validateFields(["repoCheck", "rootCheck"]);
      runMutation.mutate();
    } catch {
      // 表单未通过校验时保留错误提示，不发起后台下载。
    }
  }

  async function handlePreflightSubmit(): Promise<void> {
    try {
      await form.validateFields(["repoCheck"]);
      preflightMutation.mutate();
    } catch {
      // 表单未通过校验时保留错误提示，不发起在线预检。
    }
  }

  return (
    <section className="downloads-page">
      <header className="downloads-header">
        <Breadcrumb items={[{ title: "开源下载" }]} />
        <Flex align="center" justify="space-between" wrap gap="middle">
          <Typography.Title level={2} className="downloads-title">
            开源下载（rdp-dl 终端工作台）
          </Typography.Title>
          <Space wrap>
            {isAdmin && (
              <RouteLinkButton to="/datasets" search={{ sync: true }}>
                数据集一键扫描
              </RouteLinkButton>
            )}
            <RouteLinkButton to="/models">模型权重扫描</RouteLinkButton>
            <RouteLinkButton to="/tools" search={{ toolId: "rdp-dl" }}>
              完整工具表单
            </RouteLinkButton>
          </Space>
        </Flex>
        <Typography.Text type="secondary">
          推荐复制下方 rdp-dl 命令在服务器终端或 systemd-run 后台直接下载（断网续传、流式 SHA-256
          校验、自动生成 .download_receipt.json 血缘回执）；也可一键由平台工具引擎后台运行同一 CLI。
        </Typography.Text>
      </header>

      <DownloadStatusBar
        tool={rdpDlTool}
        toolsLoading={tools.isPending}
        isAdmin={isAdmin}
        tokenConfigured={tokenQuery.data?.configured}
      />

      <DownloadGuide />

      {roots.isError && <DiagnosticCard failure={toFailureView(roots.error)} />}
      {tools.isError && <DiagnosticCard failure={toFailureView(tools.error)} />}

      <div className="downloads-workbench">
        <DownloadConfigCard
          form={form}
          validationRef={validationRef}
          state={state}
          effectiveRootName={effectiveRootName}
          writableRoots={writableRoots}
          rootsLoading={roots.isPending}
          built={built}
          onRepoInputChange={updateRepoInput}
          onRepoTypeChange={updateRepoType}
          onPatch={(patch) => {
            if (patch.outputRoot !== undefined) {
              form.setFields([{ name: "rootCheck", errors: [] }]);
            }
            setState((prev) => ({ ...prev, ...patch }));
          }}
        />
        <div className="downloads-side-column">
          <TerminalCommandsCard
            built={built}
            useSystemd={state.useSystemd}
            repoType={state.repoType}
            onToggleSystemd={(checked) => {
              setState((prev) => ({ ...prev, useSystemd: checked }));
            }}
          />
          <PlatformRunCard
            tool={rdpDlTool}
            toolsLoading={tools.isPending}
            repoType={state.repoType}
            outputRoot={effectiveRootName}
            ingestMode={state.repoType === "model" ? "none" : state.ingestMode}
            onIngestModeChange={(mode) => {
              setState((prev) => ({ ...prev, ingestMode: mode }));
            }}
            runMutation={runMutation}
            preflightMutation={preflightMutation}
            onSubmitRun={() => {
              void handleRunSubmit();
            }}
            onSubmitPreflight={() => {
              void handlePreflightSubmit();
            }}
          />
        </div>
      </div>
    </section>
  );
}

function createInitialState(
  initialRepo: string | undefined,
  initialType: DownloadRepoType,
): WorkbenchState {
  const parsed = initialRepo ? parseRepoInput(initialRepo, initialType) : null;
  const repoType = parsed?.detectedFromUrl ? parsed.repoType : initialType;
  return {
    repoInput: initialRepo ?? "",
    repoType,
    revision: parsed?.revision ?? "main",
    outputRoot: undefined,
    targetDir: defaultTargetDir(repoType),
    targetDirTouched: false,
    folderName: "",
    subdir: parsed?.subdir ?? "",
    stripSubdir: false,
    excludeVideo: false,
    excludeCamera: "",
    include: "",
    exclude: "",
    workers: 8,
    limitRate: 0,
    endpoint: "https://hf-mirror.com",
    proxy: "none",
    useSystemd: false,
    ingestMode: repoType === "model" ? "none" : "new_dataset",
  };
}

function defaultTargetDir(repoType: DownloadRepoType): string {
  return repoType === "model" ? DEFAULT_MODEL_DIR : DEFAULT_DATASET_DIR;
}

function pickDefaultRoot(writableRoots: readonly StorageRoot[]): string | undefined {
  return (writableRoots.find((item) => item.online) ?? writableRoots[0])?.name;
}

// 按仓库类型隔离存储根用途：数据集允许 dataset/mixed，模型允许 model_weights/mixed（未带 usage_kind 的旧测试夹具兼容放行）。
function matchesRepoUsageKind(root: StorageRoot, repoType: DownloadRepoType): boolean {
  const usage = (root as Partial<StorageRoot>).usage_kind;
  if (!usage) return true;
  return repoType === "model" ? usage !== "dataset" : usage !== "model_weights";
}

function toCommandInput(state: WorkbenchState, rootPath?: string): RdpDlCommandInput {
  return {
    repoInput: state.repoInput,
    repoType: state.repoType,
    revision: state.revision,
    rootPath,
    targetDir: state.targetDir,
    folderName: state.folderName,
    subdir: state.subdir,
    stripSubdir: state.stripSubdir,
    excludeVideo: state.excludeVideo,
    excludeCamera: state.excludeCamera,
    include: state.include,
    exclude: state.exclude,
    workers: state.workers,
    limitRate: state.limitRate,
    endpoint: state.endpoint,
    proxy: state.proxy,
    useSystemd: state.useSystemd,
  };
}

function DownloadStatusBar(props: {
  tool: ToolSummary | undefined;
  toolsLoading: boolean;
  isAdmin: boolean;
  tokenConfigured: boolean | undefined;
}): ReactElement {
  const toolTag = renderToolStatusTag(props.tool, props.toolsLoading);
  return (
    <div className="downloads-status-bar">
      <Space wrap size="small">
        <Typography.Text strong>下载执行器 rdp-dl：</Typography.Text>
        {toolTag}
        {props.isAdmin && props.tokenConfigured !== undefined && (
          <Tag color={props.tokenConfigured ? "success" : "default"}>
            HF Token：{props.tokenConfigured ? "已配置（后台运行自动注入）" : "未配置"}
          </Tag>
        )}
      </Space>
      <Space wrap size="small">
        {props.isAdmin && <Link to="/accounts">配置 Hugging Face Token（受限仓库）</Link>}
        <Link to="/jobs">查看下载作业日志</Link>
      </Space>
    </div>
  );
}

function renderToolStatusTag(tool: ToolSummary | undefined, loading: boolean): ReactElement {
  if (loading) return <Tag>检测中…</Tag>;
  if (!tool) return <Tag color="warning">未登记平台清单（终端命令仍可直接使用）</Tag>;
  if (tool.status === "ready")
    return <Tag color="success">平台与终端均就绪（v{tool.version}）</Tag>;
  if (tool.status === "missing_executable") return <Tag color="warning">缺少可执行文件</Tag>;
  return <Tag color="error">清单无效</Tag>;
}

function ControlledFieldShell({ children }: { readonly children: ReactElement }): ReactElement {
  return children;
}

function DownloadConfigCard(props: {
  form: FormInstance<DownloadFormChecks>;
  validationRef: React.RefObject<{ repo: string; outputRoot: string | undefined }>;
  state: WorkbenchState;
  effectiveRootName: string | undefined;
  writableRoots: readonly StorageRoot[];
  rootsLoading: boolean;
  built: BuiltRdpDlCommands;
  onRepoInputChange: (value: string) => void;
  onRepoTypeChange: (value: DownloadRepoType) => void;
  onPatch: (patch: Partial<WorkbenchState>) => void;
}): ReactElement {
  const { form, validationRef, state, built, onPatch } = props;
  return (
    <Card title="1. 下载目标与过滤参数">
      <Form form={form} layout="vertical">
        <Form.Item
          name="repoCheck"
          label="Hugging Face 仓库标识或链接"
          required
          rules={[
            {
              validator: () =>
                isValidHfRepoId(validationRef.current.repo)
                  ? Promise.resolve()
                  : Promise.reject(new Error("请输入有效的仓库标识（如 org/repo）或完整链接")),
            },
          ]}
          extra="支持 org/repo 或直接粘贴 huggingface.co / hf-mirror.com 链接（含 /tree/<rev>/<subdir> 自动拆解）"
        >
          <ControlledFieldShell>
            <Input
              aria-label="仓库标识或链接"
              placeholder="例如：lerobot/svla_so101_pickplace 或 https://hf-mirror.com/datasets/..."
              value={state.repoInput}
              onChange={(event) => {
                props.onRepoInputChange(event.target.value);
              }}
            />
          </ControlledFieldShell>
        </Form.Item>

        <Form.Item label="仓库类型">
          <Radio.Group
            value={state.repoType}
            onChange={(event) => {
              props.onRepoTypeChange(event.target.value as DownloadRepoType);
            }}
            options={[
              { value: "dataset", label: "数据集（dataset）" },
              { value: "model", label: "模型权重（model）" },
            ]}
          />
        </Form.Item>

        <Form.Item
          name="rootCheck"
          label="目标可写存储根"
          required
          rules={[
            {
              validator: () =>
                validationRef.current.outputRoot
                  ? Promise.resolve()
                  : Promise.reject(new Error("请选择目标可写存储根")),
            },
          ]}
          extra={
            props.writableRoots.length === 0 && !props.rootsLoading
              ? "当前账号暂无可写存储根，请联系管理员在存储根页配置权限"
              : undefined
          }
        >
          <ControlledFieldShell>
            <Select
              aria-label="目标可写存储根"
              placeholder="选择可写存储根"
              loading={props.rootsLoading}
              value={props.effectiveRootName}
              onChange={(value: string) => {
                onPatch({ outputRoot: value });
              }}
              options={props.writableRoots.map((root) => ({
                value: root.name,
                label: `${root.name}（${root.path}${root.online ? "" : " · 离线"}）`,
              }))}
            />
          </ControlledFieldShell>
        </Form.Item>

        <Form.Item label="相对分类目录">
          <Input
            aria-label="相对分类目录"
            placeholder="例如：开源下载 或 模型权重"
            value={state.targetDir}
            onChange={(event) => {
              onPatch({ targetDir: event.target.value, targetDirTouched: true });
            }}
          />
        </Form.Item>

        <Form.Item
          label={state.repoType === "model" ? "权重目录名（可选）" : "目标目录 / 数据集名（可选）"}
          extra={`留空将自动使用：${built.derivedFolderName}`}
        >
          <Input
            aria-label="目标目录名"
            placeholder={built.derivedFolderName}
            value={state.folderName}
            onChange={(event) => {
              onPatch({ folderName: event.target.value });
            }}
          />
        </Form.Item>

        <Form.Item
          label="仅下载指定子目录（可选）"
          extra="多个子目录以空格分隔；单子目录可勾选下方“剥离顶层目录前缀”直接落盘为单根结构"
        >
          <Input
            aria-label="指定子目录"
            placeholder="例如：r1lite_toast_slice_and_plate_bread"
            value={state.subdir}
            onChange={(event) => {
              onPatch({ subdir: event.target.value });
            }}
          />
        </Form.Item>

        <Flex gap="large" wrap>
          <Form.Item label="剥离单子目录前缀">
            <Switch
              aria-label="剥离单子目录前缀"
              checked={state.stripSubdir}
              onChange={(checked) => {
                onPatch({ stripSubdir: checked });
              }}
            />
          </Form.Item>
          <Form.Item label="跳过全部视频文件">
            <Switch
              aria-label="跳过全部视频文件"
              checked={state.excludeVideo}
              onChange={(checked) => {
                onPatch({ excludeVideo: checked });
              }}
            />
          </Form.Item>
        </Flex>

        <Form.Item
          label="排除指定相机（可选）"
          extra="多个相机名以空格分隔（例如 observation.images.camera_top_right），兼容 LeRobot v3.0 / v2.1"
        >
          <Input
            aria-label="排除指定相机"
            placeholder="留空则保留全部相机视角"
            value={state.excludeCamera}
            onChange={(event) => {
              onPatch({ excludeCamera: event.target.value });
            }}
          />
        </Form.Item>

        <Collapse
          className="downloads-advanced-collapse"
          items={[
            {
              key: "advanced",
              label: "网络、镜像与 Glob 高级选项（展开可编辑）",
              children: <AdvancedNetworkFields state={state} onPatch={onPatch} />,
            },
          ]}
        />
      </Form>
    </Card>
  );
}

function AdvancedNetworkFields(props: {
  state: WorkbenchState;
  onPatch: (patch: Partial<WorkbenchState>) => void;
}): ReactElement {
  const { state, onPatch } = props;
  return (
    <>
      <Form.Item label="分支 / 标签 / Commit">
        <Input
          aria-label="分支或Commit"
          value={state.revision}
          onChange={(event) => {
            onPatch({ revision: event.target.value });
          }}
        />
      </Form.Item>
      <Form.Item label="下载源（镜像 / 官方）">
        <Select
          aria-label="下载源"
          value={state.endpoint}
          options={ENDPOINT_OPTIONS}
          onChange={(value: string) => {
            onPatch({ endpoint: value });
          }}
        />
      </Form.Item>
      <Form.Item
        label="代理策略（--proxy）"
        extra="默认 none 直连镜像绕过残留系统代理；可填 auto 沿用环境变量，或填 http://127.0.0.1:7890"
      >
        <Input
          aria-label="代理策略"
          value={state.proxy}
          onChange={(event) => {
            onPatch({ proxy: event.target.value });
          }}
        />
      </Form.Item>
      <Flex gap="middle" wrap>
        <Form.Item label="并发线程数">
          <InputNumber
            aria-label="并发线程数"
            min={1}
            max={32}
            precision={0}
            value={state.workers}
            onChange={(value) => {
              onPatch({ workers: value ?? 8 });
            }}
          />
        </Form.Item>
        <Form.Item label="全局限速（MiB/s，0 不限）">
          <InputNumber
            aria-label="全局限速"
            min={0}
            step={1}
            value={state.limitRate}
            onChange={(value) => {
              onPatch({ limitRate: value ?? 0 });
            }}
          />
        </Form.Item>
      </Flex>
      <Form.Item label="包含 Glob 规则（空格分隔）">
        <Input
          aria-label="包含Glob"
          placeholder="例如：meta/* data/*"
          value={state.include}
          onChange={(event) => {
            onPatch({ include: event.target.value });
          }}
        />
      </Form.Item>
      <Form.Item label="排除 Glob 规则（空格分隔）">
        <Input
          aria-label="排除Glob"
          placeholder="例如：*.bak *.tmp"
          value={state.exclude}
          onChange={(event) => {
            onPatch({ exclude: event.target.value });
          }}
        />
      </Form.Item>
    </>
  );
}

function TerminalCommandsCard(props: {
  built: BuiltRdpDlCommands;
  useSystemd: boolean;
  repoType: DownloadRepoType;
  onToggleSystemd: (checked: boolean) => void;
}): ReactElement {
  return (
    <Card
      title="2. 终端执行命令（推荐）"
      extra={
        <Space size="small">
          <Typography.Text type="secondary">systemd 后台</Typography.Text>
          <Switch
            aria-label="systemd后台防断连"
            size="small"
            checked={props.useSystemd}
            onChange={props.onToggleSystemd}
          />
        </Space>
      }
    >
      <div className="downloads-cmd-group">
        <div>
          <Typography.Text type="secondary">预计落盘路径：</Typography.Text>
          <Typography.Text code className="downloads-target-path">
            {props.built.targetPath}
          </Typography.Text>
        </div>

        <CommandBlock
          title="下载命令（自动断点续传 + 流式哈希校验 + 写入 .download_receipt.json）"
          ariaLabel="终端下载命令"
          command={props.built.downloadCmd}
          primary
        />
        <CommandBlock
          title="下载前只读探测（查看文件数、总大小与 LeRobot 相机列表）"
          ariaLabel="终端探测命令"
          command={props.built.inspectCmd}
        />
        <CommandBlock
          title="下载后离线核验（按 .download_receipt.json 复算全部文件哈希）"
          ariaLabel="终端校验命令"
          command={props.built.verifyCmd}
        />

        <ul className="downloads-hint-list">
          <li>
            终端如访问受限仓库，先执行 <code>export HF_TOKEN=hf_xxx</code> 再运行命令。
          </li>
          <li>
            {props.repoType === "model" ? (
              <>
                模型权重下载完毕后，前往 <Link to="/models">模型与权重</Link> 扫描登记权重台账。
              </>
            ) : (
              <>
                终端下载完毕后，前往 <Link to="/datasets">数据集浏览</Link>{" "}
                点击「扫描同步」，系统会自动识别 <code>.download_receipt.json</code>{" "}
                并标记来源为「开源下载」。
              </>
            )}
          </li>
        </ul>
      </div>
    </Card>
  );
}

function CommandBlock(props: {
  title: string;
  ariaLabel: string;
  command: string;
  primary?: boolean;
}): ReactElement {
  const [copied, setCopied] = useState(false);
  return (
    <div className="downloads-cmd-block">
      <Flex justify="space-between" align="center" gap="small" wrap>
        <Typography.Text strong={props.primary}>{props.title}</Typography.Text>
        <Button
          size="small"
          onClick={() => {
            void copyToClipboard(props.command, setCopied);
          }}
        >
          {copied ? "已复制" : "复制"}
        </Button>
      </Flex>
      <pre
        aria-label={props.ariaLabel}
        className={props.primary ? "downloads-cmd-box downloads-cmd-primary" : "downloads-cmd-box"}
      >
        {props.command}
      </pre>
    </div>
  );
}

function PlatformRunCard(props: {
  tool: ToolSummary | undefined;
  toolsLoading: boolean;
  repoType: DownloadRepoType;
  outputRoot: string | undefined;
  ingestMode: IngestMode;
  onIngestModeChange: (mode: IngestMode) => void;
  runMutation: { isPending: boolean; isError: boolean; error: unknown };
  preflightMutation: { isPending: boolean; isError: boolean; error: unknown };
  onSubmitRun: () => void;
  onSubmitPreflight: () => void;
}): ReactElement {
  const ready = props.tool?.status === "ready";
  const submitting = props.runMutation.isPending || props.preflightMutation.isPending;
  const canSubmitRun = ready && Boolean(props.outputRoot) && !submitting;
  const canSubmitPreflight = ready && !submitting;
  return (
    <Card title="3. 平台后台运行（调用同一 rdp-dl CLI）">
      {!ready && !props.toolsLoading ? (
        props.tool === undefined ? (
          <Alert
            type="info"
            showIcon
            title="平台未启用 rdp-dl 工具清单"
            description="您仍可直接复制上方终端命令下载；如需在平台后台一键触发，请将 docs/tools/examples/rdp-dl.toml 放入 /mnt/datasets/工具/_manifests/rdp-dl.toml 并刷新。"
          />
        ) : props.tool.status === "missing_executable" ? (
          <Alert
            type="warning"
            showIcon
            title="已发现 rdp-dl 清单，但可执行文件未就绪"
            description={
              props.tool.error ??
              "请确认 rdp-dl 可执行文件已安装且具备执行权限，您仍可先复制上方终端命令运行。"
            }
          />
        ) : (
          <Alert
            type="error"
            showIcon
            title="rdp-dl 工具清单校验未通过"
            description={
              props.tool.error ??
              "请修正 /mnt/datasets/工具/_manifests/rdp-dl.toml 清单语法或字段配置后刷新。"
            }
          />
        )
      ) : (
        <div className="downloads-cmd-group">
          <Typography.Text type="secondary">
            平台仅作为 CLI 调度壳，实时流式展示终端 stdout/stderr，并自动注入管理员已配置的
            HF_TOKEN（密钥不写入日志）。
          </Typography.Text>

          {props.repoType === "dataset" ? (
            <Radio.Group
              aria-label="下载完成后登记方式"
              value={props.ingestMode}
              onChange={(event) => {
                props.onIngestModeChange(event.target.value as IngestMode);
              }}
              options={[
                { value: "new_dataset", label: "下载完成后自动 O(1) 入库为新数据集（开源下载）" },
                { value: "none", label: "仅下载到暂存目录（稍后手动入库或浏览）" },
              ]}
            />
          ) : (
            <Alert
              type="info"
              showIcon
              title="模型权重将仅下载落盘，不自动登记为数据集"
              description="下载完成后可前往「模型与权重」页执行一键权重扫描。"
            />
          )}

          <Flex gap="small" wrap>
            <Button
              type="primary"
              disabled={!canSubmitRun}
              loading={props.runMutation.isPending}
              onClick={props.onSubmitRun}
            >
              在平台后台下载
            </Button>
            <Button
              disabled={!canSubmitPreflight}
              loading={props.preflightMutation.isPending}
              onClick={props.onSubmitPreflight}
            >
              平台在线预检（inspect）
            </Button>
          </Flex>

          <div className="downloads-preflight-note">
            <Typography.Text strong>「平台在线预检」做什么？</Typography.Text>
            <Typography.Text type="secondary">
              后台只读运行 <code>rdp-dl inspect</code> 提前探路（
              <strong>不下载大文件、不占存储盘空间</strong>
              ）：核对镜像连通性、受限仓 Token 授权、仓库总体积以及 LeRobot
              相机与子目录结构，确认无误再正式下载。
            </Typography.Text>
          </div>

          {props.runMutation.isError && (
            <DiagnosticCard failure={toFailureView(props.runMutation.error)} />
          )}
          {props.preflightMutation.isError && (
            <DiagnosticCard failure={toFailureView(props.preflightMutation.error)} />
          )}
        </div>
      )}
    </Card>
  );
}

async function copyToClipboard(text: string, setCopied: (value: boolean) => void): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
    setCopied(true);
    window.setTimeout(() => {
      setCopied(false);
    }, 1500);
  } catch {
    setCopied(false);
  }
}
