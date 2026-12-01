// 极简工具接口 HTTP 边界（ADR 0013）；全部类型来自 OpenAPI 生成契约。
import { boundedRequest } from "./_request";
import type { AccountCall } from "./accounts";
import { JOB_REQUEST_TIMEOUT_MS, type Job } from "./jobs";
import { toFailureView } from "./problems";
import type { components } from "./schema";

/** 动态扫描到的工具库清单响应。 */
export type ToolList = components["schemas"]["ToolListResponse"];
/** 单个工具清单摘要。 */
export type ToolSummary = components["schemas"]["ToolSummaryResponse"];
/** 多模式工具的单个模式摘要。 */
export type ToolMode = components["schemas"]["ToolModeResponse"];
/** 清单中声明的一条参数定义。 */
export type ToolParam = components["schemas"]["ToolParamResponse"];
/** 提交只读预检请求体。 */
export type SubmitToolPreflightInput = components["schemas"]["SubmitToolPreflightPayload"];
/** 提交工具运行请求体。 */
export type SubmitToolRunInput = components["schemas"]["SubmitToolRunPayload"];
/** 提交手动/部分入库请求体。 */
export type SubmitToolIngestInput = components["schemas"]["SubmitToolIngestPayload"];
/** 工具运行作业的轻量产物与控制状态。 */
export type ToolRunDetail = components["schemas"]["ToolRunDetailResponse"];
/** 单个暂存或已入库产物条目。 */
export type ToolStagedItem = components["schemas"]["StagedItem"];

/** 工具运行详情查询调用参数。 */
export interface ToolJobCall<T = undefined> extends AccountCall<T> {
  /** 作业正整数编号文本。 */
  jobId: Job["job_id"];
}

/** 面向具体工具的提交参数。 */
export interface ToolSubmitCall<T> extends AccountCall<T> {
  /** 工具稳定标识。 */
  toolId: string;
}

/**
 * 动态扫描导航层工具库目录并返回全部工具清单。
 * @param input - 已认证客户端与取消信号。
 * @returns 工具库路径及按 tool_id 升序排列的工具列表。
 * @throws Error 401/502/网络或取消错误交统一诊断。
 * @sideEffects 一次同源 GET /api/tools，服务端现场扫描 rdp-tool.toml。
 * @timeSemantics 单次最多 JOB_REQUEST_TIMEOUT_MS，无自动重试。
 */
export function listTools(input: AccountCall): Promise<ToolList> {
  return boundedRequest(input.signal, JOB_REQUEST_TIMEOUT_MS, async (signal) => {
    const response = await input.client.GET("/api/tools", { signal });
    return required(response.data);
  });
}

/**
 * 提交工具只读预检作业。
 * @param input - 客户端、toolId、预检输入与取消信号。
 * @returns 新建的 tool_preflight 排队作业记录。
 * @throws Error 校验失败、工具无预检或网络错误交统一诊断。
 * @sideEffects 一次同源 POST /api/tools/{tool_id}/preflight。
 * @timeSemantics 最多 JOB_REQUEST_TIMEOUT_MS，不等待工具结束。
 */
export function submitToolPreflight(input: ToolSubmitCall<SubmitToolPreflightInput>): Promise<Job> {
  return boundedRequest(input.signal, JOB_REQUEST_TIMEOUT_MS, async (signal) => {
    const response = await input.client.POST("/api/tools/{tool_id}/preflight", {
      params: { path: { tool_id: input.toolId } },
      body: input.payload,
      signal,
    });
    return required(response.data);
  });
}

/**
 * 提交工具运行作业。
 * @param input - 客户端、toolId、运行参数与取消信号。
 * @returns 新建的 tool_run 或 tool_run_gpu 排队作业记录。
 * @throws Error 工具不可用、参数不合法或网络错误交统一诊断。
 * @sideEffects 一次同源 POST /api/tools/{tool_id}/run。
 * @timeSemantics 最多 JOB_REQUEST_TIMEOUT_MS，不等待工具结束。
 */
export function submitToolRun(input: ToolSubmitCall<SubmitToolRunInput>): Promise<Job> {
  return boundedRequest(input.signal, JOB_REQUEST_TIMEOUT_MS, async (signal) => {
    const response = await input.client.POST("/api/tools/{tool_id}/run", {
      params: { path: { tool_id: input.toolId } },
      body: input.payload,
      signal,
    });
    return required(response.data);
  });
}

/**
 * 读取工具运行作业的轻量产物与控制状态。
 * @param input - 客户端、作业编号与取消信号。
 * @returns ToolRunDetail；尚未开始运行时 state 为 null。
 * @throws Error 404/422/502 或网络错误交统一诊断。
 * @sideEffects 一次同源 GET /api/tools/runs/{job_id}，不触碰存储根。
 * @timeSemantics 最多 JOB_REQUEST_TIMEOUT_MS，无自动重试。
 */
export function getToolRun(input: ToolJobCall): Promise<ToolRunDetail> {
  return boundedRequest(input.signal, JOB_REQUEST_TIMEOUT_MS, async (signal) => {
    const response = await input.client.GET("/api/tools/runs/{job_id}", {
      params: { path: { job_id: input.jobId } },
      signal,
    });
    return required(response.data);
  });
}

/**
 * 基于原工具运行作业原地续跑（复用原暂存与临时目录）。
 * @param input - 客户端、原作业编号与取消信号。
 * @returns 新建的续跑作业记录。
 * @throws Error 409 冲突或网络错误交统一诊断。
 * @sideEffects 一次同源 POST /api/tools/runs/{job_id}/resume。
 * @timeSemantics 最多 JOB_REQUEST_TIMEOUT_MS，不自动重试。
 */
export function resumeToolRun(input: ToolJobCall): Promise<Job> {
  return boundedRequest(input.signal, JOB_REQUEST_TIMEOUT_MS, async (signal) => {
    const response = await input.client.POST("/api/tools/runs/{job_id}/resume", {
      params: { path: { job_id: input.jobId } },
      signal,
    });
    return required(response.data);
  });
}

/**
 * 手动将工具暂存中的全部或指定产物入库。
 * @param input - 客户端、工具运行作业编号、入库项配置与取消信号。
 * @returns 新建的 tool_ingest 作业记录。
 * @throws Error 409/422 或网络错误交统一诊断。
 * @sideEffects 一次同源 POST /api/tools/runs/{job_id}/ingest。
 * @timeSemantics 最多 JOB_REQUEST_TIMEOUT_MS，不自动重试。
 */
export function ingestToolRun(input: ToolJobCall<SubmitToolIngestInput>): Promise<Job> {
  return boundedRequest(input.signal, JOB_REQUEST_TIMEOUT_MS, async (signal) => {
    const response = await input.client.POST("/api/tools/runs/{job_id}/ingest", {
      params: { path: { job_id: input.jobId } },
      body: input.payload,
      signal,
    });
    return required(response.data);
  });
}

/**
 * 清理工具运行残留的暂存与本机临时目录。
 * @param input - 客户端、工具运行作业编号与取消信号。
 * @returns 新建的 tool_cleanup 作业记录。
 * @throws Error 409 或网络错误交统一诊断。
 * @sideEffects 一次同源 POST /api/tools/runs/{job_id}/cleanup。
 * @timeSemantics 最多 JOB_REQUEST_TIMEOUT_MS，不自动重试。
 */
export function cleanupToolRun(input: ToolJobCall): Promise<Job> {
  return boundedRequest(input.signal, JOB_REQUEST_TIMEOUT_MS, async (signal) => {
    const response = await input.client.POST("/api/tools/runs/{job_id}/cleanup", {
      params: { path: { job_id: input.jobId } },
      signal,
    });
    return required(response.data);
  });
}

function required<T>(value: T | undefined | null): T {
  if (value === undefined || value === null)
    throw new Error("请求失败", { cause: toFailureView(null) });
  return value;
}
