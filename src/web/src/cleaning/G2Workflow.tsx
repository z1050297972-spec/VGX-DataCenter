// 独立详情操作契约，待阶段 B 接入 ConversionEntry；不更改 MCAP 或注册虚假的可用操作。
import type { ReactElement } from "react";
import type { DatasetDetail } from "../api/datasets";

interface Props {
  readonly detail: DatasetDetail;
}

/**
 * 呈现自动匹配 World 2026 的统一详情操作与整份报告。
 * @param props - 当前登记详情；不接受子集、任务、型号、Episode、区间或存储根覆盖值。
 * @returns 默认未选深度的表单、准备进度、任务→子集→集的冻结计划及逐任务实际状态。
 * @throws 无；读取或提交失败在页面显示平台诊断，不把缺相机标为已复核。
 * @sideEffects 阶段 B 仅经平台 API 提交 keep/remove、按报告身份取六路图，并提交整份摘要；不直读文件。
 * @timeSemantics 准备中及零可执行任务禁确认；确认意向未复验不算执行许可，入库警告另行确认。
 */
export function G2Workflow(props: Props): ReactElement {
  throw new Error(`数据集 ${props.detail.entry.dataset_id ?? "未登记"} 的受管操作待阶段 B 实现`);
}
