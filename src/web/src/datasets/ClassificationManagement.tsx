// M1.5-16 分类管理入口；支持新增预建标签、一键重命名/合并与删除（及可选差异预览），候选与计数共用筛选缓存。
import { useState, type ReactElement } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { Alert, Button, Flex, Input, Modal, Popconfirm, Table, Tabs, Tag, Typography } from "antd";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { DiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { useDatasetFilterOptions } from "./queries";
import { AutoApplyStatus, useAutoApplyTracker } from "../navwrites/Preview";
import { useJobAction } from "../jobs/_actions";
import {
  deleteClassificationTerm,
  previewClassificationRemoval,
  previewClassificationRename,
  upsertClassificationTerm,
  type ClassificationRemoveParameters,
  type ClassificationRenameParameters,
  type CustomClassificationTermInput,
} from "../api/classificationRemove";
import { applyNavigationPreview } from "../api/dataOrigin";
import { FieldReview } from "./FieldReview";
import type { DatasetFilters } from "../api/datasets";

/**
 * 在数据中心打开场景和任务的统一管理入口。
 */
export function ClassificationManagementEntry(): ReactElement {
  const account = useCurrentAccount();
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button
        onClick={() => {
          setOpen(true);
        }}
      >
        管理场景/任务
      </Button>
      <Modal
        title="管理场景/任务"
        open={open}
        footer={null}
        width="min(780px, 94vw)"
        destroyOnHidden
        onCancel={() => {
          setOpen(false);
        }}
      >
        {open && (
          <ClassificationForm
            key={account.data?.account_id}
            onNavigateAway={() => {
              setOpen(false);
            }}
          />
        )}
      </Modal>
    </>
  );
}

function AddClassificationTermBar({
  kind,
  disabled,
  onAdd,
  pending,
}: {
  readonly kind: "scene" | "tasks";
  readonly disabled: boolean;
  readonly pending: boolean;
  readonly onAdd: (code: string, name: string) => void;
}): ReactElement {
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  const kindLabel = kind === "scene" ? "场景" : "任务";
  const canSubmit = code.trim().length > 0 && code.trim() !== "unlabeled" && !disabled;

  function submit(): void {
    if (!canSubmit) return;
    onAdd(code.trim(), name.trim());
    setCode("");
    setName("");
  }

  return (
    <Flex gap="small" align="center" wrap="wrap">
      <Input
        aria-label={`新增${kindLabel}编码`}
        placeholder={`新${kindLabel}编码（如 sim_bench 或 整理桌面）`}
        maxLength={128}
        disabled={disabled}
        value={code}
        style={{ width: 240 }}
        onChange={(event) => {
          setCode(event.target.value);
        }}
        onPressEnter={submit}
      />
      <Input
        aria-label={`新增${kindLabel}显示名`}
        placeholder="中文显示名（可选，留空同编码）"
        maxLength={128}
        disabled={disabled}
        value={name}
        style={{ width: 220 }}
        onChange={(event) => {
          setName(event.target.value);
        }}
        onPressEnter={submit}
      />
      <Button
        type="primary"
        aria-label={`新增${kindLabel}`}
        loading={pending}
        disabled={!canSubmit}
        onClick={submit}
      >
        新增{kindLabel}
      </Button>
    </Flex>
  );
}

export function ClassificationForm(props: {
  readonly hideCollectionLink?: boolean;
  readonly onNavigateAway?: () => void;
}): ReactElement {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  const preview = useJobAction<ClassificationRemoveParameters>(
    (payload, signal) => previewClassificationRemoval({ client, payload, signal }),
    false,
  );
  const rename = useJobAction<ClassificationRenameParameters>(
    (payload, signal) => previewClassificationRename({ client, payload, signal }),
    false,
  );
  const confirm = useJobAction<string>(
    (payload, signal) => applyNavigationPreview({ client, payload, signal }),
    { cardTitle: "删除场景/任务值" },
  );
  const upsertTerm = useMutation({
    mutationFn: (payload: CustomClassificationTermInput) =>
      upsertClassificationTerm({ client, payload, signal: new AbortController().signal }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["datasets"] });
    },
  });
  const deleteTerm = useMutation({
    mutationFn: (payload: { kind: "scene" | "tasks"; code: string }) =>
      deleteClassificationTerm({ client, payload, signal: new AbortController().signal }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["datasets"] });
    },
  });
  const [kind, setKind] = useState<"scene" | "tasks">("scene");
  const [renaming, setRenaming] = useState<string | null>(null);
  const [targetValue, setTargetValue] = useState("");
  const [autoJob, setAutoJob] = useState<{ id: string; title: string } | null>(null);
  const autoTracker = useAutoApplyTracker({
    previewJobId: autoJob?.id,
    cardTitle: autoJob?.title,
    onSuccess: () => {
      setAutoJob(null);
      setRenaming(null);
      setTargetValue("");
    },
  });
  const busy =
    preview.isPending ||
    rename.isPending ||
    confirm.isPending ||
    upsertTerm.isPending ||
    deleteTerm.isPending ||
    autoTracker.running;
  const filters = useDatasetFilterOptions();
  const rows = classificationRows(filters.data, kind);

  function resetAll(): void {
    preview.reset();
    rename.reset();
    confirm.reset();
    upsertTerm.reset();
    deleteTerm.reset();
    setAutoJob(null);
    setRenaming(null);
    setTargetValue("");
  }

  function submitRename(sourceValue: string): void {
    const trimmed = targetValue.trim();
    if (!trimmed || trimmed === sourceValue || trimmed === "unlabeled" || busy) return;
    preview.reset();
    confirm.reset();
    setAutoJob(null);
    rename.mutate(
      { kind, value: sourceValue, target_value: trimmed, auto_apply: true },
      {
        onSuccess: (job) => {
          setAutoJob({ id: job.job_id, title: "重命名场景/任务值" });
        },
      },
    );
  }

  return (
    <Flex vertical gap="small">
      <Flex justify="space-between" align="baseline" wrap="wrap" gap="small">
        <Typography.Paragraph style={{ marginBottom: 0 }}>
          可预先新增标准场景/任务供标注选用；重命名或合并会同步更新所有使用该标签的数据集（输入已有标签名将自动合并去重）；删除会从数据集中移除该值，内置词表项仍会保留。
        </Typography.Paragraph>
        {!props.hideCollectionLink && (
          <Link
            to="/collection-vocabulary"
            search={{ tab: "methods" }}
            onClick={() => {
              props.onNavigateAway?.();
            }}
          >
            管理采集方式与用途 →
          </Link>
        )}
      </Flex>
      {[
        filters.error,
        preview.error,
        rename.error,
        confirm.error,
        upsertTerm.error,
        deleteTerm.error,
      ].map((error, index) =>
        error ? <DiagnosticCard key={index} failure={toFailureView(error)} /> : null,
      )}
      <Tabs
        activeKey={kind}
        onChange={(key) => {
          resetAll();
          setKind(key === "scene" ? "scene" : "tasks");
        }}
        items={[
          { key: "scene", label: "场景", disabled: busy },
          { key: "tasks", label: "任务", disabled: busy },
        ]}
      />
      <AddClassificationTermBar
        key={kind}
        kind={kind}
        disabled={busy || filters.isError}
        pending={upsertTerm.isPending}
        onAdd={(code, name) => {
          resetAll();
          upsertTerm.mutate({ kind, code, name: name || null });
        }}
      />
      <Table
        rowKey="value"
        size="small"
        scroll={{ x: "max-content" }}
        loading={filters.isPending}
        dataSource={rows}
        columns={[
          { title: "名称", dataIndex: "name" },
          { title: "编码", dataIndex: "value" },
          { title: "使用的数据集数", dataIndex: "count" },
          {
            title: "是否内置词表",
            render: (_, row) => <Tag>{row.builtin ? "内置" : "自定义"}</Tag>,
          },
          {
            title: "操作",
            render: (_, row) => {
              const renameDisabled = row.count === 0 || busy || filters.isError;
              const deleteDisabled = (row.count === 0 && row.builtin) || busy || filters.isError;
              const isRenaming = renaming === row.value;
              const trimmed = targetValue.trim();
              const canConfirmRename = Boolean(
                trimmed && trimmed !== row.value && trimmed !== "unlabeled" && !renameDisabled,
              );
              return (
                <Flex vertical gap="small">
                  <Flex gap="small" align="center" wrap>
                    <Button
                      size="small"
                      aria-label={`重命名 / 合并 ${row.name}`}
                      disabled={renameDisabled}
                      onClick={() => {
                        preview.reset();
                        confirm.reset();
                        rename.reset();
                        setAutoJob(null);
                        setRenaming(isRenaming ? null : row.value);
                        setTargetValue("");
                      }}
                    >
                      重命名 / 合并
                    </Button>
                    <Popconfirm
                      title={
                        row.count === 0
                          ? `确认从自定义词表中移除“${row.name}”？`
                          : `确认从 ${String(row.count)} 个数据集中删除“${row.name}”？`
                      }
                      description={
                        row.count === 0
                          ? "该自定义标签当前未被任何数据集使用，将直接移除。"
                          : "确认后将自动提交写入并从数据集中移除该值。"
                      }
                      okText="确认删除"
                      cancelText="取消"
                      disabled={deleteDisabled}
                      onConfirm={() => {
                        rename.reset();
                        confirm.reset();
                        setRenaming(null);
                        setTargetValue("");
                        setAutoJob(null);
                        if (row.count === 0 && !row.builtin) {
                          deleteTerm.mutate({ kind, code: row.value });
                          return;
                        }
                        if (!row.builtin) {
                          deleteTerm.mutate({ kind, code: row.value });
                        }
                        preview.mutate(
                          { kind, value: row.value, auto_apply: true },
                          {
                            onSuccess: (job) => {
                              setAutoJob({ id: job.job_id, title: "删除场景/任务值" });
                            },
                          },
                        );
                      }}
                    >
                      <Button
                        danger
                        size="small"
                        aria-label={`删除 ${row.name}`}
                        disabled={deleteDisabled}
                      >
                        删除
                      </Button>
                    </Popconfirm>
                    <Button
                      type="link"
                      size="small"
                      aria-label={`预览差异 ${row.name}`}
                      disabled={renameDisabled}
                      onClick={() => {
                        rename.reset();
                        confirm.reset();
                        setRenaming(null);
                        setTargetValue("");
                        setAutoJob(null);
                        preview.mutate({ kind, value: row.value });
                      }}
                    >
                      预览差异
                    </Button>
                    {row.builtin && row.count === 0 && (
                      <Typography.Text type="secondary">内置词表项，没有数据集在用</Typography.Text>
                    )}
                  </Flex>
                  {isRenaming && (
                    <Flex vertical gap="small">
                      <Flex gap="small" align="center" wrap>
                        <Input
                          size="small"
                          aria-label={`目标标签名 ${row.name}`}
                          placeholder="输入新标签名或已有编码"
                          maxLength={128}
                          disabled={busy}
                          value={targetValue}
                          style={{ width: 200 }}
                          onChange={(event) => {
                            setTargetValue(event.target.value);
                          }}
                          onPressEnter={() => {
                            submitRename(row.value);
                          }}
                        />
                        <Button
                          size="small"
                          type="primary"
                          aria-label={`确认重命名 ${row.name}`}
                          loading={rename.isPending}
                          disabled={!canConfirmRename}
                          onClick={() => {
                            submitRename(row.value);
                          }}
                        >
                          确认重命名
                        </Button>
                        <Button
                          size="small"
                          disabled={busy}
                          onClick={() => {
                            setRenaming(null);
                            setTargetValue("");
                          }}
                        >
                          取消
                        </Button>
                      </Flex>
                      <Typography.Text type="secondary">
                        输入已有标签名将自动合并去重
                      </Typography.Text>
                    </Flex>
                  )}
                </Flex>
              );
            },
          },
        ]}
      />
      {filters.isPending && <Alert type="info" title="正在读取分类候选" />}
      <AutoApplyStatus tracker={autoTracker} />
      {preview.data && !autoJob && (
        <FieldReview
          key={preview.data.job_id}
          jobId={preview.data.job_id}
          allowed={!busy && !confirm.isSuccess}
          pending={confirm.isPending}
          onConfirm={(identifier) => {
            if (!busy && !confirm.isSuccess) confirm.mutate(identifier);
          }}
        />
      )}
    </Flex>
  );
}

// 候选与词表分开提供，合并后才能同时显示自定义值及零计数的内置项。
function classificationRows(filters: DatasetFilters | undefined, kind: "scene" | "tasks") {
  if (!filters) return [];
  const vocabulary = kind === "scene" ? filters.scene_vocabulary : filters.task_vocabulary;
  const candidates = kind === "scene" ? filters.scenes : filters.tasks;
  // 内置零计数项也要保留；未标注是筛选哨兵，不是可以删除的分类值。
  const values = new Set([
    ...vocabulary.map((term) => term.code),
    ...candidates.map((item) => item.value),
  ]);
  return (
    [...values]
      .filter((value) => value !== "unlabeled")
      .map((value) => {
        const term = vocabulary.find((item) => item.code === value);
        const candidate = candidates.find((item) => item.value === value);
        return {
          value,
          name: term?.name ?? candidate?.label ?? value,
          count: candidate?.count ?? 0,
          builtin: !!term,
        };
      })
      // 优先把正在使用的数据集标签与用户自定义项排在首页，避免零计数的内置词表项占满第 1 页。
      .sort((a, b) => {
        const aUsed = a.count > 0 ? 1 : 0;
        const bUsed = b.count > 0 ? 1 : 0;
        if (aUsed !== bUsed) return bUsed - aUsed;
        if (a.count !== b.count) return b.count - a.count;
        if (a.builtin !== b.builtin) return a.builtin ? 1 : -1;
        return a.name.localeCompare(b.name, "zh-CN");
      })
  );
}
