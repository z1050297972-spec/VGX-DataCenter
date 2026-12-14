import "./tools.css";
// 极简通用工具库页面（ADR 0013）：动态扫描清单、支持多模式与分组全量参数编辑、实时预览命令并直跳流式日志。
import { useEffect, useRef, useState, type ReactElement } from "react";
import {
  Alert,
  AutoComplete,
  Breadcrumb,
  Button,
  Card,
  Collapse,
  Empty,
  Flex,
  Form,
  Input,
  InputNumber,
  Modal,
  Pagination,
  Radio,
  Select,
  Switch,
  Tag,
  Typography,
} from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { getRouteApi, useNavigate } from "@tanstack/react-router";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { listDatasets } from "../api/datasets";
import { toFailureView, type RequestFailureView } from "../api/problems";
import {
  listTools,
  submitToolPreflight,
  submitToolRun,
  updateToolCategory,
  type ToolConflict,
  type ToolMode,
  type ToolParam,
  type ToolSummary,
} from "../api/tools";
import { DiagnosticCard } from "../DiagnosticCard";
import { canWriteToStorageRoot, type StorageRoot } from "../api/storage";
import { useStorageRoots } from "../storage/queries";
import {
  buildToolCategoryPills,
  extractToolScopeTags,
  getToolGpuBadge,
  groupPageToolsByCategory,
  isToolInPlace,
  listEditableToolCategories,
  matchesToolSearch,
  resolveToolCategory,
  sortToolsForCatalog,
  TOOLS_PAGE_SIZE,
  type ToolCategoryFilter,
} from "./catalog";
import { buildCommandPreview } from "./commandPreview";
import { validateToolsSearch, type ToolsSearch } from "./search";

export { validateToolsSearch, type ToolsSearch };

const toolsRoute = getRouteApi("/tools");

/**
 * 极简通用工具库页面：动态展示所有 rdp-tool.toml 工具并提供统一运行与预检表单。
 * @returns 工具列表与动态表单视图；提交后跳转至 /jobs/$jobId 观看实时流式输出。
 * @throws 无；请求失败由 DiagnosticCard 显示。
 * @sideEffects 查询 /api/tools、/api/datasets 与 /api/storage-roots；提交写作业接口并导航。
 * @timeSemantics 进页与手动点刷新时现场扫描工具库，无轮询、无自动重试。
 */
export function ToolsPage(): ReactElement {
  const search = toolsRoute.useSearch();
  const navigate = useNavigate();
  const client = useAccountClient();
  const account = useCurrentAccount();
  const accountId = account.data?.account_id;
  const isAdmin = account.data?.role === "administrator";
  const queryClient = useQueryClient();
  const [keyword, setKeyword] = useState("");
  const [category, setCategory] = useState<ToolCategoryFilter>("all");
  const [page, setPage] = useState(1);

  const toolsQuery = useQuery({
    queryKey: ["tools", accountId, "list"],
    enabled: !!account.data,
    queryFn: ({ signal }) => listTools({ client, payload: undefined, signal }),
    retry: false,
    staleTime: 0,
    gcTime: 0,
  });
  const items = toolsQuery.data?.items ?? [];
  const conflicts = toolsQuery.data?.conflicts ?? [];
  const editableCategories = listEditableToolCategories(items);
  const requestedToolId = search.toolId;
  const activeTool = requestedToolId
    ? items.find((item) => item.tool_id === requestedToolId)
    : undefined;
  const isDetailView = Boolean(requestedToolId);

  const handleCategorySaved = async (): Promise<void> => {
    await queryClient.invalidateQueries({ queryKey: ["tools"] });
    await toolsQuery.refetch();
  };

  const handleOpenTool = (toolId: string): void => {
    // 保留从数据集页携带的 datasetId（及可选 linkName），点击任意卡片后进入独立详情/运行视图。
    const nextSearch: ToolsSearch = search.datasetId
      ? { toolId, datasetId: search.datasetId, linkName: search.linkName }
      : { toolId };
    void navigate({ to: "/tools", search: nextSearch });
  };

  const handleBackToGrid = (): void => {
    void navigate({ to: "/tools", search: {} });
  };

  return (
    <section className="tools-page">
      <ToolsPageHeader
        isDetailView={isDetailView}
        requestedToolId={requestedToolId}
        activeToolName={activeTool?.name}
        toolsDir={toolsQuery.data?.tools_dir}
        isFetching={toolsQuery.isFetching}
        onBack={handleBackToGrid}
        onRefresh={() => {
          void toolsQuery.refetch();
        }}
      />
      {toolsQuery.isError && <DiagnosticCard failure={toFailureView(toolsQuery.error)} />}
      {conflicts.length > 0 && <ToolConflictsAlert conflicts={conflicts} />}
      {isDetailView ? (
        <ToolDetailView
          pending={toolsQuery.isPending}
          hasError={toolsQuery.isError}
          requestedToolId={requestedToolId ?? ""}
          tool={activeTool}
          prefill={search}
          isAdmin={isAdmin}
          existingCategories={editableCategories}
          onCategorySaved={handleCategorySaved}
          onBack={handleBackToGrid}
        />
      ) : (
        <ToolsCatalogGrid
          pending={toolsQuery.isPending}
          hasError={toolsQuery.isError}
          items={items}
          datasetIdHint={search.datasetId}
          keyword={keyword}
          category={category}
          page={page}
          onKeywordChange={(next) => {
            setKeyword(next);
            setPage(1);
          }}
          onCategoryChange={(next) => {
            setCategory(next);
            setPage(1);
          }}
          onPageChange={setPage}
          onSelect={handleOpenTool}
        />
      )}
    </section>
  );
}

function buildLaunchCardKey(toolId: string, search: ToolsSearch): string {
  // 将所有影响初始表单值的路由预填字段编码为组件 key，确保参数变化时 AntD Form 彻底重置。
  return JSON.stringify([
    toolId,
    search.datasetId ?? "",
    search.linkName ?? "",
    search.mode ?? "",
    search.inputPath ?? "",
    search.manifest ?? "",
    search.robotName ?? "",
    search.passOnly ?? "",
    search.onlyReady ?? "",
    search.excludeStale ?? "",
  ]);
}

function ToolConflictsAlert(props: { conflicts: readonly ToolConflict[] }): ReactElement {
  return (
    <Alert
      type="warning"
      showIcon
      title={`发现 ${String(props.conflicts.length)} 个重复 tool_id 冲突`}
      description={
        <ul className="tools-conflict-list">
          {props.conflicts.map((conflict) => (
            <li key={conflict.tool_id}>
              <Typography.Text strong>{conflict.tool_id}</Typography.Text>：{conflict.message}
              （冲突清单：{conflict.manifest_paths.join("、")}）
            </li>
          ))}
        </ul>
      }
    />
  );
}

function ToolDetailView(props: {
  pending: boolean;
  hasError: boolean;
  requestedToolId: string;
  tool: ToolSummary | undefined;
  prefill: ToolsSearch;
  isAdmin: boolean;
  existingCategories: readonly string[];
  onCategorySaved: () => Promise<void>;
  onBack: () => void;
}): ReactElement {
  if (props.pending) {
    return (
      <Card>
        <Typography.Text type="secondary">正在加载工具清单…</Typography.Text>
      </Card>
    );
  }
  if (!props.tool) {
    if (props.hasError) return <></>;
    return (
      <Card>
        <div className="tools-detail-wrap">
          <Alert
            type="warning"
            showIcon
            title={`未找到工具「${props.requestedToolId}」`}
            description="请确认该工具清单是否仍在工具库目录中，或返回工具库列表重新选择。"
          />
          <div>
            <Button onClick={props.onBack}>返回工具库列表</Button>
          </div>
        </div>
      </Card>
    );
  }
  return (
    <div className="tools-detail-wrap">
      <ToolLaunchCard
        key={buildLaunchCardKey(props.tool.tool_id, props.prefill)}
        tool={props.tool}
        prefill={props.prefill}
        isAdmin={props.isAdmin}
        existingCategories={props.existingCategories}
        onCategorySaved={props.onCategorySaved}
      />
    </div>
  );
}

function ToolsCatalogGrid(props: {
  pending: boolean;
  hasError: boolean;
  items: readonly ToolSummary[];
  datasetIdHint: string | undefined;
  keyword: string;
  category: ToolCategoryFilter;
  page: number;
  onKeywordChange: (value: string) => void;
  onCategoryChange: (value: ToolCategoryFilter) => void;
  onPageChange: (page: number) => void;
  onSelect: (id: string) => void;
}): ReactElement {
  if (!props.pending && props.items.length === 0 && !props.hasError) {
    return (
      <Card>
        <Empty description="尚未找到可用工具。请联系管理员检查工具库子目录下的 rdp-tool.toml 配置。" />
      </Card>
    );
  }

  const pills = buildToolCategoryPills(props.items);
  const effectiveCategory: ToolCategoryFilter = pills.some((pill) => pill.key === props.category)
    ? props.category
    : "all";
  const ordered = sortToolsForCatalog(props.items);
  const filtered = ordered.filter((tool) => {
    if (effectiveCategory !== "all" && resolveToolCategory(tool) !== effectiveCategory) {
      return false;
    }
    return matchesToolSearch(tool, props.keyword);
  });
  const totalPages = Math.max(1, Math.ceil(filtered.length / TOOLS_PAGE_SIZE));
  const safePage = Math.min(props.page, totalPages);
  const pageStart = (safePage - 1) * TOOLS_PAGE_SIZE;
  const pageItems = filtered.slice(pageStart, pageStart + TOOLS_PAGE_SIZE);
  const pageGroups = groupPageToolsByCategory(pageItems);
  const hasFilters = props.keyword.trim().length > 0 || effectiveCategory !== "all";

  return (
    <div className="tools-detail-wrap">
      {props.datasetIdHint && (
        <Alert
          type="info"
          showIcon
          title={`已预选源数据集：${props.datasetIdHint}（选择工具后会自动填入该数据集）`}
        />
      )}
      <div className="tools-toolbar">
        <Input
          allowClear
          className="tools-search-input"
          aria-label="搜索工具"
          placeholder="搜索工具名称、编号、分类、数据集、机型或格式"
          value={props.keyword}
          onChange={(event) => {
            props.onKeywordChange(event.target.value);
          }}
        />
        <div className="tools-category-pills" role="tablist" aria-label="工具分类筛选">
          {pills.map((pill) => {
            const active = effectiveCategory === pill.key;
            return (
              <button
                key={pill.key}
                type="button"
                role="tab"
                aria-selected={active}
                className={active ? "tools-pill-btn tools-pill-active" : "tools-pill-btn"}
                onClick={() => {
                  props.onCategoryChange(pill.key);
                }}
              >
                {pill.label}
              </button>
            );
          })}
        </div>
      </div>
      {!props.pending && filtered.length === 0 ? (
        <Card>
          <Empty
            description={
              hasFilters ? "未找到匹配的工具，请调整关键词或切换分类" : "当前分类下暂无可用工具"
            }
          >
            {hasFilters && (
              <Button
                onClick={() => {
                  props.onKeywordChange("");
                  props.onCategoryChange("all");
                }}
              >
                清空筛选
              </Button>
            )}
          </Empty>
        </Card>
      ) : (
        <>
          <div className="tools-groups" role="list" aria-label="工具清单列表">
            {pageGroups.map((group) => (
              <section key={group.category} className="tools-group" aria-label={group.category}>
                <div className="tools-group-head">
                  <Typography.Title level={4} className="tools-group-title">
                    {group.category}
                  </Typography.Title>
                  <Tag>{String(group.items.length)}</Tag>
                </div>
                <div className="tools-grid">
                  {group.items.map((tool) => (
                    <ToolGridCard
                      key={tool.tool_id}
                      tool={tool}
                      onSelect={() => {
                        props.onSelect(tool.tool_id);
                      }}
                    />
                  ))}
                </div>
              </section>
            ))}
          </div>
          {filtered.length > TOOLS_PAGE_SIZE && (
            <div className="tools-pagination">
              <Pagination
                current={safePage}
                pageSize={TOOLS_PAGE_SIZE}
                total={filtered.length}
                showSizeChanger={false}
                onChange={props.onPageChange}
              />
            </div>
          )}
        </>
      )}
    </div>
  );
}

function ToolGridCard(props: { tool: ToolSummary; onSelect: () => void }): ReactElement {
  const { tool, onSelect } = props;
  const gpuBadge = getToolGpuBadge(tool);
  const inPlace = isToolInPlace(tool);
  const { visible: scopeTags, overflow } = extractToolScopeTags(tool, 3);
  const modeCount = Math.max(1, tool.modes.length);

  return (
    <div role="listitem" className="tools-grid-cell">
      <button type="button" className="tools-card" onClick={onSelect}>
        {/* 第 1 层：顶行（工具名 + 状态标签 + 轻量 GPU/原位 徽标） */}
        <div className="tools-card-top">
          <Typography.Text strong className="tools-card-name">
            {tool.name}
          </Typography.Text>
          <div className="tools-card-badges">
            <ToolStatusTag status={tool.status} />
            {gpuBadge && <Tag color="processing">{gpuBadge}</Tag>}
            {inPlace && <Tag color="warning">原位</Tag>}
          </div>
        </div>

        {/* 第 2 层：正文（description 最多 2 行截断） */}
        <p className="tools-card-desc">{tool.description || "暂无工具说明"}</p>

        {/* 第 3 层：适用范围标签（最多 3 个 + +N） */}
        <div className="tools-card-scopes">
          {scopeTags.map((tag) => (
            <Tag key={tag}>{tag}</Tag>
          ))}
          {overflow > 0 && <Tag>+{String(overflow)}</Tag>}
        </div>

        {/* 第 4 层：底行淡字（tool_id · v版本 · N 种模式） */}
        <div className="tools-card-footer">
          {tool.tool_id} · v{tool.version} · {String(modeCount)} 种模式
        </div>
      </button>
    </div>
  );
}

function ToolScopeSummary(props: { tool: ToolSummary }): ReactElement {
  const { tool } = props;
  const targetDatasets = tool.target_datasets;
  const fallbackParts: string[] = [];
  if (tool.formats.length > 0) fallbackParts.push(`格式 ${tool.formats.join(" / ")}`);
  if (tool.robot_models.length > 0) fallbackParts.push(`机型 ${tool.robot_models.join(" / ")}`);
  return (
    <div className="tools-scope-box" aria-label="工具适用说明">
      {tool.description && (
        <Typography.Paragraph className="tools-scope-desc">{tool.description}</Typography.Paragraph>
      )}
      <Flex align="center" gap="small" wrap className="tools-scope-row">
        <Typography.Text strong>适用数据集：</Typography.Text>
        {targetDatasets.length > 0 ? (
          targetDatasets.map((name) => (
            <Tag key={name} color="blue">
              {name}
            </Tag>
          ))
        ) : (
          <Typography.Text type="secondary">
            {fallbackParts.length > 0
              ? `不限特定名称（适用 ${fallbackParts.join("；")}）`
              : "通用工具（不限特定数据集）"}
          </Typography.Text>
        )}
      </Flex>
    </div>
  );
}

function ToolStatusTag(props: { status: ToolSummary["status"] }): ReactElement {
  if (props.status === "ready") return <Tag color="success">可用</Tag>;
  if (props.status === "missing_executable") return <Tag color="warning">缺少程序</Tag>;
  return <Tag color="error">清单无效</Tag>;
}

type IngestMode = "new_dataset" | "none";

interface LaunchFormValues {
  mode?: string;
  inputMode: "dataset" | "path";
  dataset_id?: string;
  link_name?: string;
  input_path?: string;
  output_root?: string;
  target_dir?: string;
  dataset_name?: string;
  ingest_mode: IngestMode;
  params: Record<string, string | number | boolean | undefined>;
}

interface EffectiveModeView {
  modeId: string | null;
  label: string;
  description: string;
  requiresGpu: boolean;
  gpuCount: number | null;
  requiresInput: boolean;
  defaultTargetDir: string;
  outputFormat: string;
  defaultIngestMode: IngestMode;
  hasPreflight: boolean;
  usesOutputDir: boolean;
  modifiesInput: boolean;
  runArgs: readonly string[];
}

function ToolsPageHeader(props: {
  isDetailView: boolean;
  requestedToolId: string | undefined;
  activeToolName: string | undefined;
  toolsDir: string | undefined;
  isFetching: boolean;
  onBack: () => void;
  onRefresh: () => void;
}): ReactElement {
  const { isDetailView, requestedToolId, activeToolName, toolsDir, isFetching, onBack, onRefresh } =
    props;
  const pageTitle = isDetailView ? (activeToolName ?? requestedToolId) : "工具库";
  return (
    <header className="tools-header">
      <Breadcrumb
        items={
          isDetailView
            ? [
                {
                  title: (
                    <button type="button" className="tools-crumb-back" onClick={onBack}>
                      工具库
                    </button>
                  ),
                },
                { title: pageTitle },
              ]
            : [{ title: "工具库" }]
        }
      />
      <Flex align="center" justify="space-between" wrap gap="middle">
        <Typography.Title level={2} className="tools-title">
          {pageTitle}
        </Typography.Title>
        <Flex align="center" gap="small" wrap>
          {isDetailView && <Button onClick={onBack}>返回工具库</Button>}
          <Button loading={isFetching} onClick={onRefresh}>
            重新扫描工具清单
          </Button>
        </Flex>
      </Flex>
      {!isDetailView && toolsDir && (
        <Typography.Text type="secondary">
          扫描目录：{toolsDir}（递归扫描子目录中的
          rdp-tool.toml，自动忽略「实验」与隐藏目录，无需重启服务）
        </Typography.Text>
      )}
    </header>
  );
}

function resolveActiveMode(tool: ToolSummary, selectedModeId?: string): EffectiveModeView {
  const matched = tool.modes.find((item) => item.id === selectedModeId) ?? tool.modes[0];
  if (matched) return fromModeSummary(tool, matched);
  return {
    modeId: null,
    label: tool.name,
    description: tool.description,
    requiresGpu: tool.requires_gpu,
    gpuCount: tool.requires_gpu ? (tool.gpu_count ?? 1) : null,
    requiresInput: tool.requires_input,
    defaultTargetDir: tool.default_target_dir,
    outputFormat: tool.output_format,
    defaultIngestMode: tool.default_ingest_mode,
    hasPreflight: tool.has_preflight,
    usesOutputDir: tool.uses_output_dir,
    modifiesInput: tool.modifies_input,
    runArgs: tool.run_args,
  };
}

function fromModeSummary(tool: ToolSummary, mode: ToolMode): EffectiveModeView {
  return {
    modeId: mode.id,
    label: mode.label,
    description: mode.description || tool.description,
    requiresGpu: mode.requires_gpu,
    gpuCount: mode.requires_gpu ? (mode.gpu_count ?? tool.gpu_count ?? 1) : null,
    requiresInput: mode.requires_input,
    defaultTargetDir: mode.default_target_dir,
    outputFormat: mode.output_format,
    defaultIngestMode: mode.default_ingest_mode,
    hasPreflight: mode.has_preflight,
    usesOutputDir: mode.uses_output_dir,
    modifiesInput: mode.modifies_input,
    runArgs: mode.run_args,
  };
}

function resolveInitialModeId(tool: ToolSummary, requestedMode?: string): string | undefined {
  if (requestedMode && tool.modes.some((item) => item.id === requestedMode)) {
    return requestedMode;
  }
  return tool.modes[0]?.id;
}

function isTargetDirectoryConflict(failure: RequestFailureView): boolean {
  if (failure.kind !== "problem" || failure.problem.status !== 409) return false;
  const rules = failure.problem.diagnostics.map((item) => item.rule);
  if (rules.length === 0) return true;
  return rules.includes("TOOL_CATEGORY_TARGET_EXISTS");
}

type CategoryFeedback =
  | { readonly toolId: string; readonly kind: "saved"; readonly message: string }
  | { readonly toolId: string; readonly kind: "validation"; readonly message: string }
  | {
      readonly toolId: string;
      readonly kind: "conflict";
      readonly category: string;
      readonly message: string;
    }
  | { readonly toolId: string; readonly kind: "error"; readonly failure: RequestFailureView };

function buildCategoryErrorFeedback(
  toolId: string,
  targetCategory: string,
  error: unknown,
): CategoryFeedback {
  const failure = toFailureView(error);
  if (isTargetDirectoryConflict(failure)) {
    const message =
      failure.kind === "problem"
        ? (failure.problem.diagnostics[0]?.actual ?? failure.problem.detail)
        : "目标分类目录下已存在同名工具目录";
    return { toolId, kind: "conflict", category: targetCategory, message };
  }
  return { toolId, kind: "error", failure };
}

function CategoryOverwriteModal(props: {
  conflict: Extract<CategoryFeedback, { readonly kind: "conflict" }> | null;
  confirmLoading: boolean;
  onCancel: () => void;
  onConfirm: (category: string) => void;
}): ReactElement {
  return (
    <Modal
      open={props.conflict !== null}
      title="目标分类下已存在同名工具目录"
      okText="覆盖"
      cancelText="不覆盖"
      okButtonProps={{ danger: true }}
      confirmLoading={props.confirmLoading}
      destroyOnHidden
      onCancel={props.onCancel}
      onOk={() => {
        if (props.conflict) props.onConfirm(props.conflict.category);
      }}
    >
      <Typography.Paragraph>{props.conflict?.message}</Typography.Paragraph>
      <Typography.Paragraph type="secondary">
        选择「覆盖」将替换目标分类「{props.conflict?.category}
        」下的同名目录；选择「不覆盖」将留在当前页面，可重新选择或输入其他分类。
      </Typography.Paragraph>
    </Modal>
  );
}

function ToolCategoryManagerBar(props: {
  tool: ToolSummary;
  existingCategories: readonly string[];
  onCategorySaved: () => Promise<void>;
}): ReactElement {
  const client = useAccountClient();
  const initialCategory = props.tool.category?.trim() ?? "";
  const [draftOverride, setDraftOverride] = useState<{
    readonly toolId: string;
    readonly baseCategory: string;
    readonly value: string;
  } | null>(null);
  const [feedback, setFeedback] = useState<CategoryFeedback | null>(null);

  const isSameDraftBase =
    draftOverride?.toolId === props.tool.tool_id && draftOverride.baseCategory === initialCategory;
  const draftCategory = isSameDraftBase ? draftOverride.value : initialCategory;
  const activeFeedback = feedback?.toolId === props.tool.tool_id ? feedback : null;
  const conflict = activeFeedback?.kind === "conflict" ? activeFeedback : null;

  const saveMutation = useMutation({
    mutationFn: (variables: { readonly category: string; readonly overwrite: boolean }) =>
      updateToolCategory({
        client,
        toolId: props.tool.tool_id,
        payload: { category: variables.category, overwrite: variables.overwrite },
        signal: new AbortController().signal,
      }),
    onMutate: () => {
      setFeedback(null);
    },
    onSuccess: async (updated, variables) => {
      await props.onCategorySaved();
      setFeedback({
        toolId: props.tool.tool_id,
        kind: "saved",
        message: `已保存分类「${updated.category ?? variables.category}」`,
      });
    },
    onError: (error, variables) => {
      setFeedback(buildCategoryErrorFeedback(props.tool.tool_id, variables.category, error));
    },
  });

  const handleSave = (): void => {
    const trimmed = draftCategory.trim();
    if (!trimmed) {
      setFeedback({
        toolId: props.tool.tool_id,
        kind: "validation",
        message: "请输入或选择有效的分类名称",
      });
      return;
    }
    saveMutation.mutate({ category: trimmed, overwrite: false });
  };

  return (
    <div className="tools-category-bar" aria-label="工具分类管理">
      <Flex align="center" justify="space-between" wrap gap="small">
        <Flex align="center" gap="small" wrap className="tools-category-controls">
          <Typography.Text strong>所属分类</Typography.Text>
          <AutoComplete
            aria-label="工具所属分类"
            className="tools-category-input"
            allowClear
            value={draftCategory}
            options={props.existingCategories.map((item) => ({ value: item }))}
            showSearch={{
              filterOption: (inputValue, option) => {
                const query = inputValue.trim().toLowerCase();
                if (!query || query === initialCategory.toLowerCase()) return true;
                return (option?.value ?? "").toLowerCase().includes(query);
              },
            }}
            placeholder="选择现有分类或输入自定义分类"
            onChange={(next: string) => {
              setDraftOverride({
                toolId: props.tool.tool_id,
                baseCategory: initialCategory,
                value: next,
              });
              setFeedback(null);
            }}
          />
          <Button type="primary" loading={saveMutation.isPending} onClick={handleSave}>
            保存
          </Button>
          {!initialCategory && <Tag>当前：未分类</Tag>}
        </Flex>
        {activeFeedback?.kind === "saved" && (
          <Typography.Text type="success">{activeFeedback.message}</Typography.Text>
        )}
      </Flex>
      {activeFeedback?.kind === "validation" && (
        <Alert
          type="warning"
          showIcon
          title={activeFeedback.message}
          className="tools-category-feedback"
        />
      )}
      {activeFeedback?.kind === "error" && (
        <div className="tools-category-feedback">
          <DiagnosticCard failure={activeFeedback.failure} />
        </div>
      )}
      <CategoryOverwriteModal
        conflict={conflict}
        confirmLoading={saveMutation.isPending}
        onCancel={() => {
          setFeedback(null);
        }}
        onConfirm={(targetCategory) => {
          saveMutation.mutate({ category: targetCategory, overwrite: true });
        }}
      />
    </div>
  );
}

function ToolLaunchCard(props: {
  tool: ToolSummary;
  prefill: ToolsSearch;
  isAdmin: boolean;
  existingCategories: readonly string[];
  onCategorySaved: () => Promise<void>;
}): ReactElement {
  const { tool, prefill, isAdmin, existingCategories, onCategorySaved } = props;
  const categoryBar = isAdmin ? (
    <ToolCategoryManagerBar
      tool={tool}
      existingCategories={existingCategories}
      onCategorySaved={onCategorySaved}
    />
  ) : null;
  if (tool.status !== "ready") {
    const previewMode = resolveActiveMode(tool, resolveInitialModeId(tool, prefill.mode));
    return (
      <Card title={`${tool.name}（${tool.tool_id}）`}>
        {categoryBar}
        <div className="tools-unready-stack">
          <ToolScopeSummary tool={tool} />
          {tool.status !== "invalid" && <ToolMetaTags tool={tool} activeMode={previewMode} />}
          <Alert
            type="error"
            title="该工具当前不可运行"
            description={tool.error ?? "请检查清单配置"}
          />
        </div>
      </Card>
    );
  }
  return <ReadyToolLaunchCard tool={tool} prefill={prefill} categoryBar={categoryBar} />;
}

const TOOL_DATASET_SEARCH_LIMIT = 50;
const TOOL_DATASET_SEARCH_DEBOUNCE_MS = 200;

function collectNewDatasetLabels(
  items: readonly { dataset_id?: string | null; name: string }[],
  knownLabels: Readonly<Record<string, string>>,
): Record<string, string> | null {
  const additions: Record<string, string> = {};
  let hasNew = false;
  for (const item of items) {
    if (!item.dataset_id) continue;
    const label = `${item.name}（${item.dataset_id}）`;
    if (knownLabels[item.dataset_id] !== label) {
      additions[item.dataset_id] = label;
      hasNew = true;
    }
  }
  return hasNew ? additions : null;
}

function mergeToolDatasetOptions(
  remoteOptions: { value: string; label: string }[],
  selectedDatasetId: string | undefined,
  fallbackLabel: string | undefined,
): { value: string; label: string }[] {
  if (!selectedDatasetId || remoteOptions.some((opt) => opt.value === selectedDatasetId)) {
    return remoteOptions;
  }
  return [
    { value: selectedDatasetId, label: fallbackLabel ?? selectedDatasetId },
    ...remoteOptions,
  ];
}

function useResolvedMissingToolDataset(params: {
  readonly accountId: string | undefined;
  readonly hasAccount: boolean;
  readonly selectedDatasetId: string | undefined;
  readonly shouldResolve: boolean;
}): { readonly label: string | undefined; readonly isFetching: boolean } {
  const client = useAccountClient();
  const query = useQuery({
    queryKey: ["tools", params.accountId, "dataset-resolve", params.selectedDatasetId],
    enabled: params.shouldResolve && params.hasAccount && Boolean(params.selectedDatasetId),
    queryFn: async ({ signal }) => {
      const targetId = params.selectedDatasetId ?? "";
      const page = await listDatasets({
        client,
        payload: { q: targetId, limit: TOOL_DATASET_SEARCH_LIMIT, offset: 0 },
        signal,
      });
      const matched = page.items.find((item) => item.dataset_id === targetId);
      return matched?.dataset_id ? `${matched.name}（${matched.dataset_id}）` : targetId;
    },
    retry: false,
    staleTime: 60_000,
  });
  return { label: query.data, isFetching: query.isFetching };
}

function useToolDatasetOptions(
  selectedDatasetId: string | undefined,
  enabled: boolean,
): {
  readonly options: { value: string; label: string }[];
  readonly loading: boolean;
  readonly onSearch: (raw: string) => void;
  readonly recordSelection: (datasetId: string | undefined) => void;
} {
  const client = useAccountClient();
  const account = useCurrentAccount();
  const accountId = account.data?.account_id;
  const [keyword, setKeyword] = useState("");
  const [knownLabels, setKnownLabels] = useState<Record<string, string>>({});
  const timerRef = useRef<number | undefined>(undefined);
  useEffect(
    () => () => {
      window.clearTimeout(timerRef.current);
    },
    [],
  );

  const datasets = useQuery({
    queryKey: ["tools", accountId, "dataset-options", keyword],
    enabled: enabled && !!account.data,
    queryFn: ({ signal }) =>
      listDatasets({
        client,
        payload: { q: keyword || undefined, limit: TOOL_DATASET_SEARCH_LIMIT, offset: 0 },
        signal,
      }),
    placeholderData: (previous) => previous,
    retry: false,
    staleTime: 0,
  });

  const currentItems = datasets.data?.items;
  const [syncedItems, setSyncedItems] = useState<typeof currentItems>(undefined);
  if (currentItems && currentItems !== syncedItems) {
    setSyncedItems(currentItems);
    const additions = collectNewDatasetLabels(currentItems, knownLabels);
    if (additions) setKnownLabels((prev) => ({ ...prev, ...additions }));
  }

  const remoteOptions = buildDatasetOptions(currentItems ?? []);
  const knownSelectedLabel = selectedDatasetId ? knownLabels[selectedDatasetId] : undefined;
  const shouldResolve =
    enabled &&
    !datasets.isPending &&
    !knownSelectedLabel &&
    !remoteOptions.some((opt) => opt.value === selectedDatasetId);

  const resolved = useResolvedMissingToolDataset({
    accountId,
    hasAccount: Boolean(account.data),
    selectedDatasetId,
    shouldResolve,
  });

  function onSearch(raw: string): void {
    window.clearTimeout(timerRef.current);
    const trimmed = raw.trim();
    if (!trimmed) {
      setKeyword("");
      return;
    }
    timerRef.current = window.setTimeout(() => {
      setKeyword(trimmed);
    }, TOOL_DATASET_SEARCH_DEBOUNCE_MS);
  }

  function recordSelection(datasetId: string | undefined): void {
    const matched = remoteOptions.find((opt) => opt.value === datasetId);
    if (datasetId && matched) {
      setKnownLabels((prev) => ({ ...prev, [datasetId]: matched.label }));
    }
  }

  return {
    options: mergeToolDatasetOptions(
      remoteOptions,
      selectedDatasetId,
      knownSelectedLabel ?? resolved.label,
    ),
    loading: datasets.isFetching || resolved.isFetching,
    onSearch,
    recordSelection,
  };
}

function buildPreflightFieldNames(
  activeMode: EffectiveModeView,
  inputMode: "dataset" | "path",
  activeParams: readonly ToolParam[],
): (string | readonly [string, string])[] {
  const fields: (string | readonly [string, string])[] = [];
  if (activeMode.modeId !== null) fields.push("mode");
  if (activeMode.requiresInput) {
    fields.push(inputMode === "dataset" ? "dataset_id" : "input_path");
  }
  for (const param of activeParams) {
    fields.push(["params", param.key] as const);
  }
  return fields;
}

function buildInitialLaunchValues(params: {
  readonly activeMode: EffectiveModeView;
  readonly initialInputMode: "dataset" | "path";
  readonly prefill: ToolsSearch;
  readonly defaultWritableRoot: string | undefined;
  readonly initialParams: Record<string, string | number | boolean | undefined>;
}): LaunchFormValues {
  return {
    mode: params.activeMode.modeId ?? undefined,
    inputMode: params.initialInputMode,
    dataset_id: params.initialInputMode === "dataset" ? params.prefill.datasetId : undefined,
    link_name:
      params.initialInputMode === "dataset" && params.prefill.datasetId
        ? params.prefill.linkName
        : undefined,
    input_path: params.initialInputMode === "path" ? params.prefill.inputPath : undefined,
    output_root: params.defaultWritableRoot,
    target_dir: params.activeMode.defaultTargetDir,
    ingest_mode: params.activeMode.defaultIngestMode,
    params: params.initialParams,
  };
}

function isRdpDlModelDownload(
  toolId: string,
  watchedValues: Partial<LaunchFormValues> | undefined,
  ingestMode: IngestMode,
): boolean {
  return (
    toolId === "rdp-dl" && watchedValues?.params?.repo_type === "model" && ingestMode === "none"
  );
}

function ReadyToolLaunchCard(props: {
  tool: ToolSummary;
  prefill: ToolsSearch;
  categoryBar: ReactElement | null;
}): ReactElement {
  const { tool, prefill, categoryBar } = props;
  const client = useAccountClient();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [form] = Form.useForm<LaunchFormValues>();
  const initialModeId = resolveInitialModeId(tool, prefill.mode);
  const initialMode = resolveActiveMode(tool, initialModeId);
  // 当目标模式需要本地输入且路由传入了子集绝对路径时，直接切到路径输入模式并回填 input_path。
  const initialInputMode: "dataset" | "path" =
    initialMode.requiresInput && Boolean(prefill.inputPath) ? "path" : "dataset";
  const initialParams = buildInitialParamValues(tool.params, prefill);
  const prefilledParamKeys = collectPrefilledParamKeys(tool.params, prefill);
  const [inputMode, setInputMode] = useState<"dataset" | "path">(initialInputMode);
  const [activeModeId, setActiveModeId] = useState<string | undefined>(initialModeId);
  const activeMode = resolveActiveMode(tool, activeModeId);
  const activeParams = filterModeParams(tool.params, activeMode.modeId);
  const roots = useStorageRoots();
  const watchedValues = Form.useWatch([], form) as Partial<LaunchFormValues> | undefined;
  const fallbackDatasetId = initialInputMode === "dataset" ? prefill.datasetId : undefined;
  const datasetSelect = useToolDatasetOptions(
    watchedValues?.dataset_id ?? fallbackDatasetId,
    activeMode.requiresInput && inputMode === "dataset",
  );
  const currentIngestMode = watchedValues?.ingest_mode ?? activeMode.defaultIngestMode;
  const isModelDownload = isRdpDlModelDownload(tool.tool_id, watchedValues, currentIngestMode);
  const writableRoots = (roots.data?.items ?? []).filter((item) =>
    matchesToolStorageUsage(item, isModelDownload),
  );
  const defaultWritableRoot = pickDefaultWritableRoot(writableRoots);
  useDefaultOutputRoot(form, defaultWritableRoot, writableRoots);
  const invalidateJobQueues = (): void => {
    void queryClient.invalidateQueries({ queryKey: ["jobs"] });
    void queryClient.invalidateQueries({ queryKey: ["scheduling"] });
  };
  const runMutation = useMutation({
    mutationFn: (values: LaunchFormValues) =>
      submitToolRun({
        client,
        toolId: tool.tool_id,
        payload: buildRunPayload(values, activeMode, activeParams),
        signal: new AbortController().signal,
      }),
    onSuccess: (job) => {
      invalidateJobQueues();
      void navigate({ to: "/jobs/$jobId", params: { jobId: job.job_id } });
    },
  });
  const preflightMutation = useMutation({
    mutationFn: (values: LaunchFormValues) =>
      submitToolPreflight({
        client,
        toolId: tool.tool_id,
        payload: buildPreflightPayload(values, activeMode, activeParams),
        signal: new AbortController().signal,
      }),
    onSuccess: (job) => {
      invalidateJobQueues();
      void navigate({ to: "/jobs/$jobId", params: { jobId: job.job_id } });
    },
  });
  const initialFormValues = buildInitialLaunchValues({
    activeMode,
    initialInputMode,
    prefill,
    defaultWritableRoot,
    initialParams,
  });
  const commandPreview = buildLivePreview(
    tool,
    activeMode,
    activeParams,
    watchedValues ?? initialFormValues,
  );
  const handlePreflight = async (): Promise<void> => {
    try {
      await form.validateFields(buildPreflightFieldNames(activeMode, inputMode, activeParams));
      preflightMutation.mutate(form.getFieldsValue());
    } catch {
      // 表单必填项未通过校验时保留字段错误提示，不发起只读预检请求。
    }
  };
  return (
    <Card title={`${tool.name}（${tool.tool_id}）`}>
      {categoryBar}
      <Form<LaunchFormValues>
        form={form}
        layout="vertical"
        initialValues={initialFormValues}
        onFinish={(values) => {
          runMutation.mutate(values);
        }}
      >
        <ToolScopeSummary tool={tool} />
        <ToolMetaTags tool={tool} activeMode={activeMode} />
        <ToolModeSelector
          modes={tool.modes}
          description={activeMode.description}
          onModeChange={(nextModeId) => {
            const nextMode = resolveActiveMode(tool, nextModeId);
            setActiveModeId(nextModeId);
            form.setFieldValue("ingest_mode", nextMode.defaultIngestMode);
            form.setFieldValue("target_dir", nextMode.defaultTargetDir);
          }}
        />
        {activeMode.requiresInput && (
          <ToolInputFields
            inputMode={inputMode}
            onInputModeChange={setInputMode}
            datasetLoading={datasetSelect.loading}
            datasetOptions={datasetSelect.options}
            onDatasetSearch={datasetSelect.onSearch}
            onDatasetChange={(nextDatasetId) => {
              datasetSelect.recordSelection(nextDatasetId);
              // 切换源数据集时清空旧的 link_name，避免将原数据集的链接名误提交给新数据集。
              form.setFieldValue("link_name", undefined);
            }}
          />
        )}
        <ToolParamFields params={activeParams} prefilledKeys={prefilledParamKeys} />
        <ToolOutputFields
          usesOutputDir={activeMode.usesOutputDir}
          ingestMode={currentIngestMode}
          rootsLoading={roots.isPending}
          writableRoots={writableRoots}
        />
        <ToolCommandPreview preview={commandPreview} />
        <ToolLaunchActions
          hasPreflight={activeMode.hasPreflight}
          runMutation={runMutation}
          preflightMutation={preflightMutation}
          onPreflight={() => {
            void handlePreflight();
          }}
        />
      </Form>
    </Card>
  );
}

function buildDatasetOptions(
  items: readonly { dataset_id?: string | null; name: string }[],
): { value: string; label: string }[] {
  return items
    .filter((item) => Boolean(item.dataset_id))
    .map((item) => ({
      value: item.dataset_id ?? "",
      label: `${item.name}（${item.dataset_id ?? ""}）`,
    }));
}

function filterModeParams(params: readonly ToolParam[], modeId: string | null): ToolParam[] {
  if (!modeId) return [...params];
  return params.filter((param) => param.modes.length === 0 || param.modes.includes(modeId));
}

function pickDefaultWritableRoot(
  writableRoots: { name: string; online: boolean }[],
): string | undefined {
  return (writableRoots.find((item) => item.online) ?? writableRoots[0])?.name;
}

function matchesToolStorageUsage(root: StorageRoot, isModelDownload: boolean): boolean {
  if (!canWriteToStorageRoot(root)) return false;
  const usage = (root as Partial<StorageRoot>).usage_kind;
  if (!usage) return true;
  return isModelDownload ? usage !== "dataset" : usage !== "model_weights";
}

function useDefaultOutputRoot(
  form: ReturnType<typeof Form.useForm<LaunchFormValues>>[0],
  defaultRoot: string | undefined,
  writableRoots: readonly { name: string }[],
): void {
  useEffect(() => {
    // 存储盘列表异步返回或切换模式导致原选存储盘不再适用时，自动切回首个合法在线可写根。
    const current = form.getFieldsValue().output_root;
    const stillValid = Boolean(current && writableRoots.some((item) => item.name === current));
    if (defaultRoot && (!current || !stillValid)) {
      form.setFieldValue("output_root", defaultRoot);
    }
  }, [defaultRoot, form, writableRoots]);
}

function extractInputSource(
  values: LaunchFormValues,
  requiresInput: boolean,
): {
  dataset_id: string | null;
  link_name: string | null;
  input_path: string | null;
} {
  if (!requiresInput) {
    return { dataset_id: null, link_name: null, input_path: null };
  }
  if (values.inputMode === "dataset") {
    const datasetId = values.dataset_id ?? null;
    const linkName = values.link_name?.trim() || null;
    return {
      dataset_id: datasetId,
      link_name: datasetId ? linkName : null,
      input_path: null,
    };
  }
  return { dataset_id: null, link_name: null, input_path: values.input_path?.trim() ?? null };
}

function buildRunPayload(
  values: LaunchFormValues,
  activeMode: EffectiveModeView,
  activeParams: readonly ToolParam[],
) {
  const source = extractInputSource(values, activeMode.requiresInput);
  const ingestMode: IngestMode = activeMode.usesOutputDir ? values.ingest_mode : "none";
  const targetName = values.dataset_name?.trim() || null;
  return {
    mode: activeMode.modeId,
    dataset_id: source.dataset_id,
    link_name: source.link_name,
    input_path: source.input_path,
    params: cleanParams(values.params, activeParams),
    output_root: activeMode.usesOutputDir ? (values.output_root ?? null) : null,
    target_dir: values.target_dir?.trim() || activeMode.defaultTargetDir,
    dataset_name: ingestMode === "new_dataset" ? targetName : null,
    ingest_mode: ingestMode,
    auto_ingest: ingestMode === "new_dataset",
  };
}

function buildPreflightPayload(
  values: LaunchFormValues,
  activeMode: EffectiveModeView,
  activeParams: readonly ToolParam[],
) {
  const source = extractInputSource(values, activeMode.requiresInput);
  return {
    mode: activeMode.modeId,
    dataset_id: source.dataset_id,
    link_name: source.link_name,
    input_path: source.input_path,
    params: cleanParams(values.params, activeParams),
  };
}

function resolveInputPlaceholder(values: Partial<LaunchFormValues> | undefined): string {
  if (values?.inputMode === "path") {
    return values.input_path?.trim() || "<输入路径>";
  }
  if (values?.dataset_id) {
    const linkName = values.link_name?.trim();
    return linkName ? `<数据集:${values.dataset_id}/${linkName}>` : `<数据集:${values.dataset_id}>`;
  }
  return "<输入数据路径>";
}

function buildLivePreview(
  tool: ToolSummary,
  activeMode: EffectiveModeView,
  activeParams: readonly ToolParam[],
  values: Partial<LaunchFormValues> | undefined,
): string | null {
  if (!tool.executable_path || activeMode.runArgs.length === 0) return null;
  const rootPart = values?.output_root || "<可写存储盘>";
  return buildCommandPreview({
    executable: tool.executable_path,
    toolDir: tool.tool_dir ?? "<工具目录>",
    args: activeMode.runArgs,
    params: activeParams,
    values: values?.params ?? defaultParamValues(activeParams),
    inputPlaceholder: resolveInputPlaceholder(values),
    outputPlaceholder: activeMode.usesOutputDir
      ? `${rootPart}/暂存/工具/<作业号>/out`
      : "<本机工作区>/out",
    appendFlags: true,
  });
}

function ToolMetaTags(props: { tool: ToolSummary; activeMode: EffectiveModeView }): ReactElement {
  const { tool, activeMode } = props;
  // 严格以清单声明的 modifies_input 布尔值为准，不按标题/描述文案做启发式猜测。
  const inPlace = activeMode.modifiesInput;
  return (
    <Flex gap="small" wrap className="tools-meta-tags">
      {tool.formats.map((fmt) => (
        <Tag key={fmt}>格式：{fmt}</Tag>
      ))}
      {tool.robot_models.map((model) => (
        <Tag key={model}>型号：{model}</Tag>
      ))}
      {activeMode.requiresGpu && (
        <Tag color="processing">
          {activeMode.gpuCount && activeMode.gpuCount > 1
            ? `使用 ${String(activeMode.gpuCount)}×GPU`
            : "使用 GPU"}
        </Tag>
      )}
      {tool.allow_network && <Tag color="cyan">支持联网</Tag>}
      {!activeMode.requiresInput && <Tag color="geekblue">无需本地输入</Tag>}
      {activeMode.usesOutputDir ? (
        <Tag>整包输出（1 个数据集）</Tag>
      ) : inPlace ? (
        <Tag color="warning">直接修改原文件，不生成新目录</Tag>
      ) : (
        <Tag>无新目录产物</Tag>
      )}
    </Flex>
  );
}

function ToolModeSelector(props: {
  modes: readonly ToolMode[];
  description: string;
  onModeChange: (modeId: string) => void;
}): ReactElement | null {
  if (props.modes.length === 0) return null;
  return (
    <Form.Item name="mode" label="运行模式" extra={props.description || undefined}>
      <Select
        onChange={(value: string) => {
          props.onModeChange(value);
        }}
        options={props.modes.map((item) => ({
          value: item.id,
          label: item.label,
        }))}
      />
    </Form.Item>
  );
}

function ToolParamFields(props: {
  params: readonly ToolParam[];
  prefilledKeys: ReadonlySet<string>;
}): ReactElement {
  const basic = props.params.filter((item) => !item.group);
  const groups = groupAdvancedParams(props.params);
  // 若有 URL 预填参数落在折叠分组内，默认展开对应分组方便操作者核对预填值。
  const expandedGroups = groups
    .filter(([, groupParams]) => groupParams.some((item) => props.prefilledKeys.has(item.key)))
    .map(([groupName]) => groupName);
  return (
    <>
      {basic.map((param) => (
        <DynamicParamField key={param.key} param={param} />
      ))}
      {groups.length > 0 && (
        <Collapse
          className="tools-param-groups"
          defaultActiveKey={expandedGroups.length > 0 ? expandedGroups : undefined}
          items={groups.map(([groupName, groupParams]) => ({
            key: groupName,
            label: `${groupName}（${String(groupParams.length)} 项参数，展开可编辑）`,
            forceRender: true,
            children: (
              <>
                {groupParams.map((param) => (
                  <DynamicParamField key={param.key} param={param} />
                ))}
              </>
            ),
          }))}
        />
      )}
    </>
  );
}

function groupAdvancedParams(params: readonly ToolParam[]): [string, ToolParam[]][] {
  const map = new Map<string, ToolParam[]>();
  for (const param of params) {
    if (!param.group) continue;
    const list = map.get(param.group) ?? [];
    list.push(param);
    map.set(param.group, list);
  }
  return [...map.entries()];
}

function ToolInputFields(props: {
  inputMode: "dataset" | "path";
  onInputModeChange: (mode: "dataset" | "path") => void;
  datasetLoading: boolean;
  datasetOptions: { value: string; label: string }[];
  onDatasetSearch: (raw: string) => void;
  onDatasetChange: (datasetId: string | undefined) => void;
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
            { value: "path", label: "输入存储盘绝对路径" },
          ]}
        />
      </Form.Item>
      {props.inputMode === "dataset" ? (
        <>
          <Form.Item
            name="dataset_id"
            label="源数据集"
            rules={[{ required: true, message: "请选择源数据集" }]}
          >
            <Select<string>
              virtual={false}
              showSearch={{
                filterOption: false,
                optionFilterProp: "label",
                onSearch: props.onDatasetSearch,
              }}
              placeholder="搜索数据集名称或 ID 并选择"
              notFoundContent={props.datasetLoading ? "正在搜索数据集…" : "未找到匹配的数据集"}
              loading={props.datasetLoading}
              options={props.datasetOptions}
              onChange={(value: string | undefined) => {
                props.onDatasetChange(value);
              }}
            />
          </Form.Item>
          <Form.Item name="link_name" label="数据链接（可选）">
            <Input allowClear placeholder="留空默认使用该数据集第一条可读链接" />
          </Form.Item>
        </>
      ) : (
        <Form.Item
          name="input_path"
          label="源数据路径"
          rules={[{ required: true, message: "请输入存储盘内的绝对路径" }]}
        >
          <Input placeholder="/mnt/dataset1/..." />
        </Form.Item>
      )}
    </>
  );
}

function ToolOutputFields(props: {
  usesOutputDir: boolean;
  ingestMode: IngestMode;
  rootsLoading: boolean;
  writableRoots: { name: string; path: string; online: boolean }[];
}): ReactElement {
  if (!props.usesOutputDir) {
    return (
      <Typography.Paragraph type="secondary">
        当前模式不写入新数据集输出目录，将自动复用本机工作区（tool_scratch），无需选择可写输出存储盘。
      </Typography.Paragraph>
    );
  }
  const showRegisterFields = props.ingestMode === "new_dataset";
  return (
    <>
      <Form.Item
        name="output_root"
        label="输出可写存储盘"
        rules={[{ required: true, message: "请选择可写存储盘" }]}
      >
        <Select
          placeholder="选择可写存储盘"
          loading={props.rootsLoading}
          options={props.writableRoots.map((root) => ({
            value: root.name,
            label: `${root.name}（${root.path}${root.online ? "" : " · 离线"}）`,
          }))}
        />
      </Form.Item>
      <Form.Item name="ingest_mode" label="完成后结果登记方式">
        <Radio.Group
          options={[
            { value: "new_dataset", label: "自动整包登记为 1 个新数据集" },
            { value: "none", label: "仅运行输出（暂不动数据集列表）" },
          ]}
        />
      </Form.Item>
      {showRegisterFields && (
        <>
          <Form.Item
            name="target_dir"
            label="正式输出相对目录"
            rules={[{ required: true, message: "请输入目标相对目录" }]}
          >
            <Input placeholder="例如：转换 或 agibot_world_alpha" />
          </Form.Item>
          <Form.Item name="dataset_name" label="新数据集名称（可选）">
            <Input placeholder="留空则按源名称与工具名自动生成" />
          </Form.Item>
        </>
      )}
    </>
  );
}

function ToolCommandPreview(props: { preview: string | null }): ReactElement | null {
  const [copied, setCopied] = useState(false);
  if (!props.preview) return null;
  const commandText = props.preview;
  return (
    <div className="tools-preview-section">
      <Flex justify="space-between" align="center" gap="small" wrap>
        <Typography.Text strong>命令行预览</Typography.Text>
        <Button
          size="small"
          onClick={() => {
            void copyPreviewCommand(commandText, setCopied);
          }}
        >
          {copied ? "已复制" : "复制命令"}
        </Button>
      </Flex>
      <pre className="tools-command-box" aria-label="命令行预览">
        {commandText}
      </pre>
    </div>
  );
}

async function copyPreviewCommand(
  text: string,
  setCopied: (value: boolean) => void,
): Promise<void> {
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

function ToolLaunchActions(props: {
  hasPreflight: boolean;
  runMutation: { isPending: boolean; isError: boolean; error: unknown };
  preflightMutation: { isPending: boolean; isError: boolean; error: unknown };
  onPreflight: () => void;
}): ReactElement {
  const submitting = props.runMutation.isPending || props.preflightMutation.isPending;
  return (
    <>
      <Flex gap="small" wrap>
        <Button
          type="primary"
          htmlType="submit"
          loading={props.runMutation.isPending}
          disabled={submitting}
        >
          运行工具
        </Button>
        {props.hasPreflight && (
          <Button
            loading={props.preflightMutation.isPending}
            disabled={submitting}
            onClick={props.onPreflight}
          >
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

function extractUrlParamPrefills(
  params: readonly ToolParam[],
  prefill: ToolsSearch,
): Map<string, string | boolean> {
  // 仅对工具清单中显式声明的参数键生效，且区分布尔与字符串类型，不向无关字段注入数据。
  const paramByKey = new Map(params.map((item) => [item.key, item]));
  const overrides = new Map<string, string | boolean>();
  const stringBindings: readonly (readonly [string, string | undefined])[] = [
    ["manifest", prefill.manifest],
    ["robot_name", prefill.robotName],
  ];
  for (const [key, val] of stringBindings) {
    const spec = paramByKey.get(key);
    if (spec && val !== undefined && spec.kind !== "bool") {
      overrides.set(key, val);
    }
  }
  const boolBindings: readonly (readonly [string, boolean | undefined])[] = [
    ["pass_only", prefill.passOnly],
    ["only_ready", prefill.onlyReady],
    ["exclude_stale", prefill.excludeStale],
  ];
  for (const [key, val] of boolBindings) {
    const spec = paramByKey.get(key);
    if (spec && val !== undefined && spec.kind === "bool") {
      overrides.set(key, val);
    }
  }
  return overrides;
}

function buildInitialParamValues(
  params: readonly ToolParam[],
  prefill: ToolsSearch,
): Record<string, string | number | boolean | undefined> {
  const values = defaultParamValues(params);
  for (const [key, val] of extractUrlParamPrefills(params, prefill)) {
    values[key] = val;
  }
  return values;
}

function collectPrefilledParamKeys(
  params: readonly ToolParam[],
  prefill: ToolsSearch,
): ReadonlySet<string> {
  return new Set(extractUrlParamPrefills(params, prefill).keys());
}

function defaultParamValues(
  params: readonly ToolParam[],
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
  activeParams: readonly ToolParam[],
): Record<string, string | number | boolean> {
  const allowedKeys = new Set(activeParams.map((item) => item.key));
  const cleaned: Record<string, string | number | boolean> = {};
  if (!raw) return cleaned;
  for (const [key, value] of Object.entries(raw)) {
    if (allowedKeys.has(key) && value !== undefined && value !== "") {
      cleaned[key] = value;
    }
  }
  return cleaned;
}
