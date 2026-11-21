// 两工具共享的数据集详情操作契约，与现有可编辑 MCAP 转换表单隔离；本阶段不挂载。
import type { ReactElement } from "react";

export type DepthPolicy = "keep" | "remove";

export interface WorkflowDetailProps {
  /** 当前详情的登记编号；不从用户表单读取路径、任务或型号。 */
  readonly datasetId: string;
}

/**
 * 展示显式深度选择、全量报告、整份确认和逐任务入库状态，不提供区间或子集编辑器。
 * @param props - 当前已登记数据集详情；两工具共用同一入口。
 * @returns 准备中只示进度；完成后按任务、原集展示会裁、仅报告、阻断、原时间及保留帧。
 * @throws 无；登记不适用、报告过期或作业失败显示服务端诊断。
 * @sideEffects 仅显式操作提交预览或确认；未选深度不预览，零可执行任务不确认。
 * @timeSemantics 改选深度使旧报告不可确认；展示服务端快照，不用裁后播放时间代替源时间。
 */
export function AgibotWorkflow(props: WorkflowDetailProps): ReactElement {
  throw new Error(`阶段 A：数据集 ${props.datasetId} 的工作流详情尚未接线`);
}
