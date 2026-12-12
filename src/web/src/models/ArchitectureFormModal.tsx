// 管理员新建与编辑模型架构弹窗（支持内置模板、克隆已有架构、空白创建与规则编辑提示）。
import { useState, type ReactElement } from "react";
import { Alert, Button, Checkbox, Input, Modal, Radio, Select, Typography } from "antd";
import type { CheckSpec, ModelArchitecture, ModelSettings, ModelTemplate } from "../api/models";
import type { StorageRoot } from "../api/storage";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { useCreateModelArchitecture, useUpdateModelArchitecture } from "./queries";
import { CheckSpecEditor, createBlankCheckSpec } from "./CheckSpecEditor";
import { isWritableWeightRoot } from "./badges";

const SLUG_PATTERN = /^[a-z][a-z0-9_-]{0,63}$/u;

type CreateOriginMode = "template" | "clone" | "blank";

export interface ArchitectureFormModalProps {
  readonly open: boolean;
  readonly sessionId: number;
  readonly mode: "create" | "edit";
  readonly architecture: ModelArchitecture | null;
  readonly architectures: readonly ModelArchitecture[];
  readonly templates: readonly ModelTemplate[];
  readonly settings: ModelSettings | undefined;
  readonly storageRoots: readonly StorageRoot[];
  readonly onClose: () => void;
  readonly onSuccess: (arch: ModelArchitecture, action: "create" | "edit") => void;
}

/** 新建或编辑模型架构弹窗；用 sessionId 键控内部表单状态，避免旧草稿串用。 */
export function ArchitectureFormModal(props: ArchitectureFormModalProps): ReactElement {
  return (
    <Modal
      open={props.open}
      title={
        props.mode === "create" ? "新建模型架构" : `编辑模型架构：${props.architecture?.name ?? ""}`
      }
      width={860}
      footer={null}
      destroyOnHidden
      onCancel={props.onClose}
    >
      {props.open && (
        <ArchitectureFormBody
          key={`${props.mode}-${String(props.sessionId)}-${String(props.architecture?.arch_id ?? 0)}`}
          {...props}
        />
      )}
    </Modal>
  );
}

interface InitialDraft {
  readonly name: string;
  readonly slug: string;
  readonly description: string;
  readonly storageRootName: string | null;
  readonly baseRelDir: string;
  readonly weightsRelDir: string;
  readonly checkSpec: CheckSpec;
}

function buildInitialDraft(
  mode: "create" | "edit",
  architecture: ModelArchitecture | null,
  firstTemplate: ModelTemplate | null,
): InitialDraft {
  if (mode === "edit" && architecture) {
    return {
      name: architecture.name,
      slug: architecture.slug,
      description: architecture.description ?? "",
      storageRootName: architecture.storage_root_name,
      baseRelDir: architecture.base_rel_dir ?? "",
      weightsRelDir: architecture.weights_rel_dir ?? "",
      checkSpec: architecture.check_spec,
    };
  }
  return {
    name: firstTemplate?.name ?? "",
    slug: firstTemplate?.slug ?? "",
    description: firstTemplate?.description ?? "",
    storageRootName: null,
    baseRelDir: "",
    weightsRelDir: "",
    checkSpec: firstTemplate ? firstTemplate.check_spec : createBlankCheckSpec(),
  };
}

function validateArchForm(
  mode: "create" | "edit",
  name: string,
  slug: string,
  checkSpec: CheckSpec,
): string | null {
  if (!name.trim()) return "请填写架构显示名称。";
  if (mode === "create" && !SLUG_PATTERN.test(slug.trim())) {
    return "稳定标识 slug 须以小写字母开头，仅含小写字母、数字、下划线或连字符。";
  }
  if (checkSpec.allowed_versions.length === 0) {
    return "请至少指定一个允许的 LeRobot 版本号。";
  }
  return null;
}

function ArchitectureFormBody({
  mode,
  architecture,
  architectures,
  templates,
  settings,
  storageRoots,
  onClose,
  onSuccess,
}: ArchitectureFormModalProps): ReactElement {
  const createMutation = useCreateModelArchitecture();
  const updateMutation = useUpdateModelArchitecture();
  const busy = createMutation.isPending || updateMutation.isPending;
  const activeError = mode === "create" ? createMutation.error : updateMutation.error;

  const eligibleRoots = storageRoots.filter(isWritableWeightRoot);
  const firstTemplate = templates[0] ?? null;
  const initial = buildInitialDraft(mode, architecture, firstTemplate);

  const [originMode, setOriginMode] = useState<CreateOriginMode>("template");
  const [templateId, setTemplateId] = useState<string | null>(firstTemplate?.template_id ?? null);
  const [cloneArchId, setCloneArchId] = useState<number | null>(architectures[0]?.arch_id ?? null);

  const [name, setName] = useState<string>(initial.name);
  const [slug, setSlug] = useState<string>(initial.slug);
  const [description, setDescription] = useState<string>(initial.description);
  const [inheritDefaultStorage, setInheritDefaultStorage] = useState<boolean>(mode === "create");
  const [storageRootName, setStorageRootName] = useState<string | null>(initial.storageRootName);
  const [baseRelDir, setBaseRelDir] = useState<string>(initial.baseRelDir);
  const [weightsRelDir, setWeightsRelDir] = useState<string>(initial.weightsRelDir);
  const [checkSpec, setCheckSpec] = useState<CheckSpec>(initial.checkSpec);
  const [validationError, setValidationError] = useState<string | null>(null);

  function applyTemplate(nextTemplateId: string): void {
    setTemplateId(nextTemplateId);
    const tpl = templates.find((item) => item.template_id === nextTemplateId);
    if (!tpl) return;
    setName(tpl.name);
    setSlug(tpl.slug);
    setDescription(tpl.description);
    setCheckSpec(tpl.check_spec);
  }

  function applyClone(nextArchId: number): void {
    setCloneArchId(nextArchId);
    const src = architectures.find((item) => item.arch_id === nextArchId);
    if (!src) return;
    setName(`${src.name} 副本`);
    setSlug(`${src.slug}_copy`);
    setDescription(src.description ?? "");
    setCheckSpec(src.check_spec);
  }

  function handleOriginChange(nextMode: CreateOriginMode): void {
    setOriginMode(nextMode);
    if (nextMode === "template") {
      const target = templates.find((item) => item.template_id === templateId) ?? templates[0];
      if (target) applyTemplate(target.template_id);
      return;
    }
    if (nextMode === "clone") {
      const target = architectures.find((item) => item.arch_id === cloneArchId) ?? architectures[0];
      if (target) applyClone(target.arch_id);
      return;
    }
    setName("");
    setSlug("");
    setDescription("");
    setCheckSpec(createBlankCheckSpec());
  }

  function handleSubmit(): void {
    const err = validateArchForm(mode, name, slug, checkSpec);
    setValidationError(err);
    if (err) return;

    const cleanDescription = description.trim() || null;
    const cleanBaseRel = baseRelDir.trim() || null;
    const cleanWeightsRel = weightsRelDir.trim() || null;

    if (mode === "create") {
      createMutation.mutate(
        {
          slug: slug.trim(),
          name: name.trim(),
          description: cleanDescription,
          inherit_default_storage: inheritDefaultStorage,
          storage_root_name: inheritDefaultStorage ? null : storageRootName,
          base_rel_dir: inheritDefaultStorage ? null : cleanBaseRel,
          weights_rel_dir: cleanWeightsRel,
          template_id: originMode === "template" ? templateId : null,
          clone_from_arch_id: originMode === "clone" ? cloneArchId : null,
          check_spec: checkSpec,
        },
        {
          onSuccess: (created) => {
            onSuccess(created, "create");
          },
        },
      );
      return;
    }
    if (!architecture) return;
    updateMutation.mutate(
      {
        archId: architecture.arch_id,
        payload: {
          name: name.trim(),
          description: cleanDescription,
          storage_root_name: storageRootName,
          base_rel_dir: cleanBaseRel,
          weights_rel_dir: cleanWeightsRel,
          check_spec: checkSpec,
        },
      },
      {
        onSuccess: (updated) => {
          onSuccess(updated, "edit");
        },
      },
    );
  }

  return (
    <div className="models-stack">
      {mode === "create" ? (
        <Alert
          type="info"
          showIcon
          title="请确认新建的是「机器人训练准入架构」"
          description="此处创建的架构会自动进入「数据准入矩阵」用于核验机器人数据集。若仅需登记 Qwen、FLUX、SAM 等通用视觉/多模态基座或工具模型权重，请关闭此窗口，前往「权重仓库 → 手动登记 / 占位」选择「独立模型（不绑定架构）」。"
        />
      ) : (
        <Alert
          type="info"
          showIcon
          title="编辑模型架构提示"
          description="修改显示名称仅更新展示名，不会重命名或移动磁盘物理目录（稳定标识 slug 不可变更）；若修改准入检查规则或 L3 清单，将自动递增规则版本号 spec_version，并将已有核验记录标记为「规则已升级」。"
        />
      )}
      {activeError && <DiagnosticCard failure={toFailureView(activeError)} />}
      {validationError && <Alert type="error" showIcon title={validationError} />}

      {mode === "create" && (
        <OriginSelectorSection
          originMode={originMode}
          templateId={templateId}
          cloneArchId={cloneArchId}
          templates={templates}
          architectures={architectures}
          busy={busy}
          onOriginChange={handleOriginChange}
          onTemplateChange={applyTemplate}
          onCloneChange={applyClone}
        />
      )}

      <BasicAndStorageSection
        mode={mode}
        name={name}
        slug={slug}
        description={description}
        inheritDefaultStorage={inheritDefaultStorage}
        storageRootName={storageRootName}
        baseRelDir={baseRelDir}
        weightsRelDir={weightsRelDir}
        settings={settings}
        eligibleRoots={eligibleRoots}
        busy={busy}
        onNameChange={setName}
        onSlugChange={setSlug}
        onDescriptionChange={setDescription}
        onInheritChange={setInheritDefaultStorage}
        onRootChange={setStorageRootName}
        onBaseRelChange={setBaseRelDir}
        onWeightsRelChange={setWeightsRelDir}
      />

      <CheckSpecEditor value={checkSpec} onChange={setCheckSpec} disabled={busy} />

      <div className="models-modal-footer">
        <Button disabled={busy} onClick={onClose}>
          取消
        </Button>
        <Button type="primary" loading={busy} onClick={handleSubmit}>
          {mode === "create" ? "创建架构" : "保存修改"}
        </Button>
      </div>
    </div>
  );
}

function OriginSelectorSection({
  originMode,
  templateId,
  cloneArchId,
  templates,
  architectures,
  busy,
  onOriginChange,
  onTemplateChange,
  onCloneChange,
}: {
  readonly originMode: CreateOriginMode;
  readonly templateId: string | null;
  readonly cloneArchId: number | null;
  readonly templates: readonly ModelTemplate[];
  readonly architectures: readonly ModelArchitecture[];
  readonly busy: boolean;
  readonly onOriginChange: (mode: CreateOriginMode) => void;
  readonly onTemplateChange: (id: string) => void;
  readonly onCloneChange: (id: number) => void;
}): ReactElement {
  return (
    <div className="models-soft-panel">
      <div className="models-panel-head">
        <div className="models-panel-title-block">
          <Typography.Text strong>创建起点</Typography.Text>
          <span className="models-sub-caption">可套用内置模板快速起步，或从已有架构克隆配置</span>
        </div>
        <Radio.Group
          optionType="button"
          size="small"
          value={originMode}
          disabled={busy}
          onChange={(event) => {
            onOriginChange(event.target.value as CreateOriginMode);
          }}
        >
          <Radio value="template">从内置预设模板</Radio>
          <Radio value="clone" disabled={architectures.length === 0}>
            克隆已有架构
          </Radio>
          <Radio value="blank">空白创建</Radio>
        </Radio.Group>
      </div>

      {originMode === "template" && (
        <div className="models-field">
          <label htmlFor="arch-template-select" className="models-field-label">
            选择内置模板（LingBot-VLA v2 / LeRobot 0.3~0.6+）
          </label>
          <Select<string>
            id="arch-template-select"
            aria-label="选择内置模板"
            value={templateId ?? undefined}
            disabled={busy}
            options={templates.map((tpl) => ({
              value: tpl.template_id,
              label: `${tpl.name} — ${tpl.summary}`,
            }))}
            onChange={onTemplateChange}
          />
        </div>
      )}

      {originMode === "clone" && (
        <div className="models-field">
          <label htmlFor="arch-clone-select" className="models-field-label">
            选择要克隆的源架构
          </label>
          <Select<number>
            id="arch-clone-select"
            aria-label="选择要克隆的源架构"
            value={cloneArchId ?? undefined}
            disabled={busy}
            options={architectures.map((item) => ({
              value: item.arch_id,
              label: `${item.name} (${item.slug} · v${String(item.spec_version)})`,
            }))}
            onChange={onCloneChange}
          />
        </div>
      )}
    </div>
  );
}

function BasicAndStorageSection({
  mode,
  name,
  slug,
  description,
  inheritDefaultStorage,
  storageRootName,
  baseRelDir,
  weightsRelDir,
  settings,
  eligibleRoots,
  busy,
  onNameChange,
  onSlugChange,
  onDescriptionChange,
  onInheritChange,
  onRootChange,
  onBaseRelChange,
  onWeightsRelChange,
}: {
  readonly mode: "create" | "edit";
  readonly name: string;
  readonly slug: string;
  readonly description: string;
  readonly inheritDefaultStorage: boolean;
  readonly storageRootName: string | null;
  readonly baseRelDir: string;
  readonly weightsRelDir: string;
  readonly settings: ModelSettings | undefined;
  readonly eligibleRoots: readonly StorageRoot[];
  readonly busy: boolean;
  readonly onNameChange: (value: string) => void;
  readonly onSlugChange: (value: string) => void;
  readonly onDescriptionChange: (value: string) => void;
  readonly onInheritChange: (value: boolean) => void;
  readonly onRootChange: (value: string | null) => void;
  readonly onBaseRelChange: (value: string) => void;
  readonly onWeightsRelChange: (value: string) => void;
}): ReactElement {
  return (
    <div className="models-soft-panel">
      <div className="models-panel-title-block">
        <Typography.Text strong>基本信息与权重目录绑定</Typography.Text>
        <span className="models-sub-caption">
          稳定标识 slug 创建后不可变更；权重目录可继承全局默认配置或单独指定
        </span>
      </div>
      <div className="models-form-grid">
        <div className="models-field">
          <label htmlFor="arch-name-input" className="models-field-label">
            架构显示名称
          </label>
          <Input
            id="arch-name-input"
            aria-label="架构显示名称"
            value={name}
            disabled={busy}
            maxLength={64}
            placeholder="例如 LingBot-VLA v2"
            onChange={(event) => {
              onNameChange(event.target.value);
            }}
          />
        </div>
        <div className="models-field">
          <label htmlFor="arch-slug-input" className="models-field-label">
            稳定标识 slug（创建后不可变）
          </label>
          <Input
            id="arch-slug-input"
            aria-label="稳定标识 slug"
            value={slug}
            disabled={busy || mode === "edit"}
            maxLength={64}
            placeholder="例如 lingbot_vla_v2"
            onChange={(event) => {
              onSlugChange(event.target.value);
            }}
          />
        </div>
      </div>

      <div className="models-field">
        <label htmlFor="arch-desc-input" className="models-field-label">
          架构说明
        </label>
        <Input.TextArea
          id="arch-desc-input"
          aria-label="架构说明"
          rows={2}
          value={description}
          disabled={busy}
          maxLength={2000}
          onChange={(event) => {
            onDescriptionChange(event.target.value);
          }}
        />
      </div>

      {mode === "create" && (
        <div className="models-filter-chips">
          <span
            className={
              inheritDefaultStorage
                ? "models-filter-chip models-filter-chip-active"
                : "models-filter-chip"
            }
          >
            <Checkbox
              checked={inheritDefaultStorage}
              disabled={busy}
              onChange={(event) => {
                const checked = event.target.checked;
                onInheritChange(checked);
                if (!checked) {
                  if (!storageRootName && settings?.default_storage_root_name) {
                    onRootChange(settings.default_storage_root_name);
                  }
                  if (!baseRelDir && settings?.default_base_rel_dir && slug.trim()) {
                    onBaseRelChange(`${settings.default_base_rel_dir}/${slug.trim()}`);
                  }
                }
              }}
            >
              继承全局默认权重存储根
              {settings?.default_storage_root_name
                ? `（当前默认：${settings.default_storage_root_name} / ${settings.default_base_rel_dir ?? "<未设基础目录>"}）`
                : "（当前未配置全局默认根，可先留空稍后绑定）"}
            </Checkbox>
          </span>
        </div>
      )}

      {(!inheritDefaultStorage || mode === "edit") && (
        <div className="models-form-grid-three">
          <div className="models-field">
            <label htmlFor="arch-root-select" className="models-field-label">
              绑定权重存储根（仅限可写权重/混合根）
            </label>
            <Select<string | undefined>
              id="arch-root-select"
              aria-label="绑定权重存储根"
              allowClear
              placeholder="可先留空"
              value={storageRootName ?? undefined}
              disabled={busy}
              options={eligibleRoots.map((root) => ({
                value: root.name,
                label: `${root.name} (${root.path})`,
              }))}
              onChange={(next) => {
                onRootChange(next ?? null);
              }}
            />
          </div>
          <div className="models-field">
            <label htmlFor="arch-base-rel" className="models-field-label">
              架构基础相对目录
            </label>
            <Input
              id="arch-base-rel"
              aria-label="架构基础相对目录"
              value={baseRelDir}
              disabled={busy}
              placeholder="例如 models/lingbot_vla_v2"
              onChange={(event) => {
                onBaseRelChange(event.target.value);
              }}
            />
          </div>
          <div className="models-field">
            <label htmlFor="arch-weights-rel" className="models-field-label">
              权重子目录（可选，留空直接挂在架构基础目录）
            </label>
            <Input
              id="arch-weights-rel"
              aria-label="权重子目录"
              value={weightsRelDir}
              disabled={busy}
              placeholder="可选，例如 weights"
              onChange={(event) => {
                onWeightsRelChange(event.target.value);
              }}
            />
          </div>
        </div>
      )}
    </div>
  );
}
