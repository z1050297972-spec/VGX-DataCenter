import "./creation.css";
// M1-08 创建表单组件；负责受控输入与交互，不读文件、不自行生成计划。
import { useEffect, useRef, useState, type ReactElement } from "react";
import { Button, Card, Checkbox, Flex, Input, Select, Typography } from "antd";
import { CollectionInput } from "./CollectionInput";
import { InformationFields } from "./InformationFields";
import { LinkFields } from "./CreationFields";
import type {
  CreationOptions,
  DatasetPreviewInput,
  LinkPreviewInput,
} from "../api/datasetCreation";
import type { DatasetList } from "../api/datasets";

const REMOTE_SEARCH_DEBOUNCE_MS = 200;

/** 新增软链表单输入，数据集候选支持远程关键词搜索。 */
export interface CreateLinkFormProps {
  /** 当前服务端请求字段；格式候选未就绪时不能提交。 */
  value: LinkPreviewInput;
  /** 已登记格式、版本候选及来源，不在前端重复词表。 */
  options: CreationOptions;
  /** 当前数据集候选列表，支持按关键词远程搜索。 */
  datasets: DatasetList;
  /** 远程搜索加载中。 */
  datasetsLoading?: boolean;
  /** 预览或提交请求进行中时为 true，禁用重复点击。 */
  pending: boolean;
  /** 输入改变时调用，页面必须清空旧预览确认资格。 */
  onChange: (value: LinkPreviewInput) => void;
  /** 用户点击提交时发起预览或自动生效流程。 */
  onPreview: (value: LinkPreviewInput) => void;
  /** 按关键词向后端检索候选数据集。 */
  onDatasetSearch: (keyword: string) => void;
}

export function CreateLinkForm(props: CreateLinkFormProps): ReactElement {
  const [knownLabels, setKnownLabels] = useState<Record<string, string>>({});
  const timerRef = useRef<number | undefined>(undefined);
  useEffect(
    () => () => {
      window.clearTimeout(timerRef.current);
    },
    [],
  );

  const autoApply = Boolean(props.value.auto_apply);
  const submitLabel = autoApply ? "添加链接" : "生成预览";

  function handleDatasetSearch(keyword: string): void {
    window.clearTimeout(timerRef.current);
    const trimmed = keyword.trim();
    if (!trimmed) {
      props.onDatasetSearch("");
      return;
    }
    timerRef.current = window.setTimeout(() => {
      props.onDatasetSearch(trimmed);
    }, REMOTE_SEARCH_DEBOUNCE_MS);
  }

  const datasetOptions = [
    ...(!props.datasets.items.some((item) => item.dataset_id === props.value.dataset_id) &&
    props.value.dataset_id
      ? [
          {
            value: props.value.dataset_id,
            label: knownLabels[props.value.dataset_id] ?? props.value.dataset_id,
          },
        ]
      : []),
    ...props.datasets.items.flatMap((item) =>
      item.dataset_id ? [{ value: item.dataset_id, label: item.name }] : [],
    ),
  ];

  const matchedDataset = props.datasets.items.find(
    (item) => item.dataset_id === props.value.dataset_id,
  );
  const selectedDatasetName =
    matchedDataset?.name ??
    (props.value.dataset_id ? knownLabels[props.value.dataset_id] : undefined);

  return (
    <form
      className="creation-form"
      onSubmit={(event) => {
        event.preventDefault();
        // antd Select不参加浏览器原生required校验，键盘提交也须有数据集。
        if (props.value.dataset_id) props.onPreview(props.value);
      }}
    >
      <Card title="01 基本信息">
        <fieldset disabled={props.pending} className="creation-fields">
          <label>
            数据集 *
            <Select<string>
              virtual={false}
              allowClear
              showSearch={{
                filterOption: false,
                onSearch: handleDatasetSearch,
              }}
              loading={props.datasetsLoading}
              aria-label="数据集"
              aria-required="true"
              disabled={props.pending}
              className="creation-select-full"
              placeholder="输入名称、编号或关键词搜索数据集"
              notFoundContent={props.datasetsLoading ? "正在搜索…" : "未找到匹配的数据集"}
              value={props.value.dataset_id || undefined}
              options={datasetOptions}
              onChange={(value: string | undefined) => {
                const matched = props.datasets.items.find((item) => item.dataset_id === value);
                if (value && matched) {
                  setKnownLabels((prev) => ({ ...prev, [value]: matched.name }));
                }
                props.onChange({ ...props.value, dataset_id: value ?? "" });
              }}
            />
          </label>
          {props.value.dataset_id && (
            <p className="creation-note">
              当前目标数据集：
              {selectedDatasetName
                ? `${selectedDatasetName}（${props.value.dataset_id}）`
                : props.value.dataset_id}
            </p>
          )}
        </fieldset>
      </Card>
      <LinkFields
        value={props.value.link}
        options={props.options}
        disabled={props.pending}
        onChange={(link) => {
          props.onChange({ ...props.value, link });
        }}
      />
      <Checkbox
        checked={props.value.complete_planned_collection !== false}
        disabled={props.pending}
        onChange={(event) => {
          props.onChange({
            ...props.value,
            complete_planned_collection: event.target.checked,
          });
        }}
      >
        若该数据集处于「计划中」采集状态，新增软链时同步将状态更新为「已完成」
      </Checkbox>
      <Checkbox
        checked={autoApply}
        disabled={props.pending}
        onChange={(event) => {
          props.onChange({
            ...props.value,
            ...(event.target.checked ? { auto_apply: true } : { auto_apply: undefined }),
          });
        }}
      >
        预览无冲突时自动生效
      </Checkbox>
      <Button
        type="primary"
        htmlType="submit"
        aria-label={submitLabel}
        disabled={props.pending || !props.value.dataset_id}
        loading={props.pending}
      >
        {submitLabel}
      </Button>
    </form>
  );
}

/** 新建数据集受控表单。 */
export interface CreateDatasetFormProps {
  /** URL 指定采集任务模式，地址必填并显示采集控件。 */
  collectionMode?: boolean;
  /** 数据集名、来源和首条链接。 */
  value: DatasetPreviewInput;
  /** 数据来源和格式唯一登记候选。 */
  options: CreationOptions;
  /** 请求在途时 true，禁止重复提交。 */
  pending: boolean;
  /** 任一参数改变都清空旧预览；名称保持原样，不自动修剪重命名。 */
  onChange: (value: DatasetPreviewInput) => void;
  /** 点击预览后上交参数，来源必须由用户选择。 */
  onPreview: (value: DatasetPreviewInput) => void;
}

/**
 * 填写新数据集信息；采集模式要求地址，计划中可省略第一条链接。
 * @param props - 服务端字段类型的受控值、候选与预览回调。
 * @returns 新数据集表单；编号由预览提供，页面不能指定。
 * @throws 无；必填/名称错误显示可修正反馈，服务端拒绝由父页面展示诊断。
 * @sideEffects 只发出字段变更和预览事件；不创建入口或来源文件。
 * @timeSemantics pending 禁用按钮；不缓存未提交表单到浏览器存储。
 */
function hasCompleteLink(
  optionalLink: boolean,
  emptyLink: boolean,
  link: NonNullable<DatasetPreviewInput["link"]>,
): boolean {
  if (optionalLink && emptyLink) return true;
  return Boolean(link.name.trim() && link.target_path.trim());
}

function collectMissingDatasetFields(
  props: CreateDatasetFormProps,
  validAddress: boolean,
  linkComplete: boolean,
): string[] {
  const missing: string[] = [];
  if (!props.value.dataset_name.trim()) missing.push("数据集名");
  if (!props.value.data_origin) missing.push("数据来源");
  if (!validAddress) missing.push("第 2 项：地址");
  if (!linkComplete) {
    missing.push("02 链接（链接名与目标路径）");
  }
  return missing;
}

function DatasetLinkAndFormatSection({
  props,
  optionalLink,
  emptyLink,
  link,
}: {
  readonly props: CreateDatasetFormProps;
  readonly optionalLink: boolean;
  readonly emptyLink: boolean;
  readonly link: NonNullable<DatasetPreviewInput["link"]>;
}): ReactElement {
  const [plannedLinkExpanded, setPlannedLinkExpanded] = useState(!emptyLink);
  // 一旦链接字段有内容（如从预览恢复或已填写），强制保持展开，防止清空单字段时区域突然折叠。
  if (!emptyLink && !plannedLinkExpanded) {
    setPlannedLinkExpanded(true);
  }
  const collapsed = Boolean(
    props.collectionMode && optionalLink && emptyLink && !plannedLinkExpanded,
  );
  return (
    <>
      {props.collectionMode && optionalLink && (
        <Flex justify="space-between" align="center" wrap="wrap" gap="small">
          <Typography.Text type="secondary">
            当前采集状态为「计划中」，暂无需填写数据链接；采集完成后通过详情页「新增软链」挂接即可。
          </Typography.Text>
          <Button
            size="small"
            type="link"
            disabled={!collapsed && !emptyLink}
            onClick={() => {
              setPlannedLinkExpanded((prev) => !prev);
            }}
          >
            {collapsed ? "展开预填链接" : "收起可选链接"}
          </Button>
        </Flex>
      )}
      <div className={collapsed ? "creation-fields creation-notes-collapsed" : "creation-fields"}>
        <LinkFields
          optional={optionalLink}
          value={link}
          options={props.options}
          disabled={props.pending}
          onChange={(nextLink) => {
            props.onChange({ ...props.value, link: nextLink });
          }}
        />
      </div>
    </>
  );
}

export function CreateDatasetForm(props: CreateDatasetFormProps): ReactElement {
  const link = props.value.link ?? { name: "", target_path: "", fallback_format: null };
  const optionalLink = props.value.collection?.status === "planned";
  const emptyLink = isEmptyLink(link);
  const validAddress = hasRequiredAddress(props);
  const linkComplete = hasCompleteLink(optionalLink, emptyLink, link);
  const autoApply = Boolean(props.value.auto_apply);
  const submitLabel = autoApply ? "创建数据集" : "生成预览";
  const missingRequired = collectMissingDatasetFields(props, validAddress, linkComplete);
  const canSubmit = missingRequired.length === 0;
  const linkAndFormatSection = (
    <DatasetLinkAndFormatSection
      props={props}
      optionalLink={optionalLink}
      emptyLink={emptyLink}
      link={link}
    />
  );
  const infoSection = (
    <InformationFields
      addressRequired={props.collectionMode}
      value={props.value.information}
      disabled={props.pending}
      onChange={(information) => {
        props.onChange({ ...props.value, information });
      }}
    />
  );
  return (
    <form
      className="creation-form"
      onSubmit={(event) => {
        event.preventDefault();
        // 校验全部必填项（含非空白数据集名、来源、采集地址与非可选链接），禁止键盘提交残缺表单。
        if (canSubmit) {
          props.onPreview({ ...props.value, link: optionalLink && emptyLink ? null : link });
        }
      }}
    >
      <Card title="01 基本信息">
        <fieldset disabled={props.pending} className="creation-fields">
          <label>
            数据集名 *
            <Input
              aria-label="数据集名"
              required
              value={props.value.dataset_name}
              onChange={(event) => {
                props.onChange({ ...props.value, dataset_name: event.target.value });
              }}
            />
          </label>
          <label>
            数据来源 *
            <Select<string>
              virtual={false}
              aria-label="数据来源"
              aria-required="true"
              disabled={props.pending}
              className="creation-select-full"
              placeholder="请选择数据来源"
              value={props.value.data_origin || undefined}
              options={props.options.data_origins.map((value) => ({ value, label: value }))}
              onChange={(value) => {
                props.onChange({ ...props.value, data_origin: value });
              }}
            />
          </label>
        </fieldset>
      </Card>
      {props.collectionMode && <NewCollectionFields {...props} />}
      {props.collectionMode ? (
        <>
          {infoSection}
          {linkAndFormatSection}
        </>
      ) : (
        <>
          {linkAndFormatSection}
          {infoSection}
        </>
      )}
      <Checkbox
        checked={autoApply}
        disabled={props.pending}
        onChange={(event) => {
          props.onChange({
            ...props.value,
            ...(event.target.checked ? { auto_apply: true } : { auto_apply: undefined }),
          });
        }}
      >
        预览无冲突时自动生效
      </Checkbox>
      {missingRequired.length > 0 && (
        <p className="creation-note">待填写必填项：{missingRequired.join("、")}</p>
      )}
      <Button
        type="primary"
        htmlType="submit"
        aria-label={submitLabel}
        disabled={props.pending || !canSubmit}
        loading={props.pending}
      >
        {submitLabel}
      </Button>
    </form>
  );
}

function hasRequiredAddress(props: CreateDatasetFormProps): boolean {
  if (!props.collectionMode) return true;
  return !!props.value.information?.fields
    .find((field) => field.number === 2)
    ?.value_markdown.trim();
}
// 将采集方式和带出的来源合并为一次更新，避免受控表单旧值覆盖新值。
function NewCollectionFields(props: CreateDatasetFormProps): ReactElement {
  return (
    <Card title="采集信息">
      <CollectionInput
        value={props.value.collection ?? null}
        original={null}
        disabled={props.pending}
        onChange={(collection, origin, robotModel) => {
          // 方式、单型号机器人与带出的来源合并为一次原子更新，仅当机器人型号未填时自动带出。
          const currentInfo = props.value.information ?? {
            fields: [],
            robot_model: "",
            scene: [],
            tasks: [],
          };
          const nextInfo =
            robotModel && !currentInfo.robot_model
              ? { ...currentInfo, robot_model: robotModel }
              : props.value.information;
          props.onChange({
            ...props.value,
            collection,
            information: nextInfo,
            data_origin:
              origin && (!props.value.data_origin || props.value.data_origin === "未知")
                ? origin
                : props.value.data_origin,
          });
        }}
      />
    </Card>
  );
}

// 任一链接字段已填写就不能丢弃整条链接，半填情况仍交必填校验。
function isEmptyLink(link: LinkPreviewInput["link"]): boolean {
  return !link.name && !link.target_path && !link.fallback_format;
}
