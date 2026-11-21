// 阶段 A 只登记可见行为；阶段 B 必须以真实组件和请求边界验证，不以这些待办代替验收。
import { describe, it } from "vitest";
import { G2Workflow } from "./G2Workflow";

describe(G2Workflow.name, () => {
  it.todo("G1：详情操作默认未选深度，只有 keep/remove；请求无型号、任务、子集、集或区间覆盖");
  it.todo("G3/G4：按任务、子集、原集展示拟名、深度、原帧闭区间、源时间与精确保留计划");
  it.todo("G8：拼图按报告及区间受控读取，缺相机或生成失败时展示对应诊断");
  it.todo("G9/G11：准备中或零可执行任务不能确认；过期提示重新预览，不提交替代报告");
  it.todo("G11/G12：整份确认后分别显示预阻断、失败、待入库警告确认和已入库");
});
