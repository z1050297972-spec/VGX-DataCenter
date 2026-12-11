import "./browser.css";
// M1-09 详情改指向弹窗：仅打开弹窗时按需加载规范入口链接，关闭时重置全部表单状态。
import { useState, type ReactElement } from "react";
import { Alert, Button, Flex, Input, Modal, Select } from "antd";
import type { DatasetDetail } from "../api/datasets";
import { previewRepoint, type RepointInput } from "../api/navigationWrites";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { useJobAction } from "../jobs/_actions";
import { useDatasetDetail } from "./queries";
import { DiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { NavigationConfirmation } from "../navwrites/Confirmation";
import {
  AutoApplyStatus,
  NavigationDifferences,
  PreviewStatus,
  useAutoApplyTracker,
  useNavigationPreview,
} from "../navwrites/Preview";

/** 改指向表单的服务端详情。 */
interface RepointProps {
  /** 编号、当前入口和已有链接目标；不能由用户声明操作者。 */ detail: DatasetDetail;
}

export function RepointEditor(props: RepointProps): ReactElement {
  const account = useCurrentAccount();
  const datasetId = props.detail.entry.dataset_id;
  const [open, setOpen] = useState(false);
  const [session, setSession] = useState(0);
  function openModal(): void {
    setSession((current) => current + 1);
    setOpen(true);
  }
  function close(): void {
    setOpen(false);
  }
  return (
    <section className="navigation-write repoint-entry" aria-label="数据集改指向">
      <Button aria-label="改指向" disabled={!datasetId} onClick={openModal}>
        改指向
      </Button>
      <Modal
        title="数据集改指向"
        open={open}
        onCancel={close}
        footer={null}
        width="min(920px, 92vw)"
        destroyOnHidden
      >
        {open && (
          <RepointModalLoader
            key={JSON.stringify([
              account.data?.account_id,
              props.detail.entry.dataset_id,
              props.detail.entry.entry_path,
              session,
            ])}
            detail={props.detail}
            onClose={close}
          />
        )}
      </Modal>
    </section>
  );
}

interface ModalLoaderProps extends RepointProps {
  onClose: () => void;
}

function RepointModalLoader(props: ModalLoaderProps): ReactElement {
  const canonicalPath = props.detail.canonical_entry_path ?? props.detail.entry.entry_path;
  const needsCanonical = canonicalPath !== props.detail.entry.entry_path;
  const canonical = useDatasetDetail(canonicalPath, needsCanonical);
  const links = needsCanonical ? canonical.data?.links : props.detail.links;
  if (!links) {
    return (
      <div className="navigation-write repoint-modal-form">
        {canonical.error ? (
          <DiagnosticCard failure={toFailureView(canonical.error)} />
        ) : (
          <Alert type="info" title="正在读取规范入口的链接目标" />
        )}
        <Flex justify="end">
          <Button aria-label="关闭" onClick={props.onClose}>
            关闭
          </Button>
        </Flex>
      </div>
    );
  }
  return <RepointForm {...props} links={links} />;
}

/** 表单的输入：当前入口详情及规范入口的链接。 */
interface FormProps extends ModalLoaderProps {
  /** 规范入口的链接，用于默认和候选旧前缀。 */ links: DatasetDetail["links"];
}
/** 前缀输入区的受控状态。 */
interface FieldsProps {
  /** 候选旧前缀。 */ targets: string[];
  /** 当前旧前缀。 */ old: string;
  /** 当前新前缀。 */ next: string;
  /** 任何输入变化：丢弃旧预览。 */ onChange: (old: string, next: string) => void;
}
// 失焦时自动剥除绝对路径末尾冗余的 /（保留根目录 /），减少用户手动修剪报错。
function normalizePrefixInput(raw: string): string {
  const trimmed = raw.trim();
  if (trimmed.length <= 1) return trimmed;
  return trimmed.replace(/\/+$/u, "") || "/";
}

function RepointFields({ targets, old, next, onChange }: FieldsProps): ReactElement {
  return (
    <div className="repoint-fields-box">
      <label>
        现有链接目标
        <Select<string>
          aria-label="选择现有链接目标"
          className="repoint-select-full"
          value={targets.includes(old) ? old : undefined}
          options={targets.map((value) => ({ value, label: value }))}
          getPopupContainer={(trigger: HTMLElement) => trigger.parentElement ?? trigger}
          virtual={false}
          onChange={(value) => {
            onChange(value, next);
          }}
        />
      </label>
      <label>
        旧前缀
        <Input
          aria-label="旧前缀"
          value={old}
          onChange={(event) => {
            onChange(event.target.value, next);
          }}
          onBlur={() => {
            const normalized = normalizePrefixInput(old);
            if (normalized !== old) onChange(normalized, next);
          }}
        />
      </label>
      <label>
        新前缀
        <Input
          aria-label="新前缀"
          value={next}
          onChange={(event) => {
            onChange(old, event.target.value);
          }}
          onBlur={() => {
            const normalized = normalizePrefixInput(next);
            if (normalized !== next) onChange(old, normalized);
          }}
        />
      </label>
      <p className="repoint-hint">
        前缀须为不带结尾 / 的绝对路径（失焦自动去除末尾 /）；original_path 和来源.json 保持原值。
      </p>
    </div>
  );
}

function useRepointPreview(
  detail: DatasetDetail,
  old: string,
  next: string,
  previewEnabled: boolean,
) {
  const client = useAccountClient();
  const submit = useJobAction<RepointInput>(
    (payload, signal) => previewRepoint({ client, payload, signal }),
    false,
  );
  const query = useNavigationPreview(previewEnabled ? submit.data?.job_id : undefined);
  const preview = query.report.data;
  const matching =
    preview?.operation === "repoint_dataset" &&
    preview.preview_job_id === submit.data?.job_id &&
    preview.parameters.dataset_id === detail.entry.dataset_id &&
    preview.parameters.old_prefix === old &&
    preview.parameters.new_prefix === next;
  return { submit, query, preview, matching };
}

function RepointResults(props: {
  flow: ReturnType<typeof useRepointPreview>;
  onClose: () => void;
}): ReactElement {
  const { submit, query, preview, matching } = props.flow;
  return (
    <>
      {submit.error && <DiagnosticCard failure={toFailureView(submit.error)} />}
      <PreviewStatus {...query} />
      {preview && matching && (
        <>
          <NavigationDifferences preview={preview} />
          <NavigationConfirmation
            key={preview.preview_job_id}
            preview={preview}
            blocked={submit.isPending}
            onCompleted={props.onClose}
          />
        </>
      )}
      {preview && !matching && <Alert type="error" title="预览与当前参数不一致，请重新预览" />}
    </>
  );
}

function RepointForm({ detail, links, onClose }: FormProps): ReactElement {
  const targets = [...new Set(links.map((link) => link.observed_target ?? link.source_path))];
  const [old, setOld] = useState(targets[0] ?? "");
  const [next, setNext] = useState("");
  const [autoMode, setAutoMode] = useState(false);
  const [autoJobId, setAutoJobId] = useState<string | undefined>(undefined);
  const flow = useRepointPreview(detail, old, next, !autoMode);
  const { submit } = flow;
  const autoTracker = useAutoApplyTracker({
    previewJobId: autoJobId,
    cardTitle: "修改指向",
    onSuccess: onClose,
  });
  const busy = submit.isPending || autoTracker.running;
  const datasetId = detail.entry.dataset_id;
  return (
    <div className="navigation-write repoint-modal-form">
      <RepointFields
        targets={targets}
        old={old}
        next={next}
        onChange={(nextOld, nextNew) => {
          if (busy) return;
          setOld(nextOld);
          setNext(nextNew);
          setAutoMode(false);
          setAutoJobId(undefined);
          submit.reset();
        }}
      />
      <Flex gap="small" wrap>
        <Button
          type="primary"
          aria-label="保存并立即生效"
          loading={submit.isPending && autoMode}
          disabled={!datasetId || !old || !next || busy}
          onClick={() => {
            if (datasetId) {
              setAutoMode(true);
              setAutoJobId(undefined);
              submit.reset();
              submit.mutate(
                { dataset_id: datasetId, old_prefix: old, new_prefix: next, auto_apply: true },
                {
                  onSuccess: (job) => {
                    setAutoJobId(job.job_id);
                  },
                },
              );
            }
          }}
        >
          保存并立即生效
        </Button>
        <Button
          aria-label="预览改指向"
          loading={submit.isPending && !autoMode}
          disabled={!datasetId || !old || !next || busy}
          onClick={() => {
            if (datasetId) {
              setAutoMode(false);
              setAutoJobId(undefined);
              submit.reset();
              submit.mutate({ dataset_id: datasetId, old_prefix: old, new_prefix: next });
            }
          }}
        >
          预览改指向
        </Button>
        <Button aria-label="取消" disabled={busy} onClick={onClose}>
          取消
        </Button>
      </Flex>
      {autoMode ? (
        <>
          {submit.error && <DiagnosticCard failure={toFailureView(submit.error)} />}
          <AutoApplyStatus tracker={autoTracker} />
        </>
      ) : (
        <RepointResults flow={flow} onClose={onClose} />
      )}
    </div>
  );
}
