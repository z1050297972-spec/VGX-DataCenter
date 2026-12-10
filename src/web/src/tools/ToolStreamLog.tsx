import "./tools.css";
// 增量流式日志面板（ADR 0013）：按字节偏移追加输出行，支持超长初始日志跳尾、隐藏标签页暂停轮询与暂停滚底有界缓冲。
import { useEffect, useRef, useState, type ReactElement } from "react";
import { Alert, Button, Flex, Switch, Tag, Typography } from "antd";
import { useAccountClient } from "../accounts/runtime";
import {
  getJobLogChunk,
  JOB_STREAM_POLL_INTERVAL_MS,
  type Job,
  type JobLogChunk,
} from "../api/jobs";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { isJobTerminal } from "../jobs/progress";

/** 浏览器可见区与暂停滚底缓冲区最多保留的日志行数，防止长时大输出耗尽页面内存。 */
export const MAX_RENDERED_LINES = 2000;
const MAX_STREAM_LINES = MAX_RENDERED_LINES;
/** 首次读取偏移为 0 且总日志超过 256 KiB 时直接跳至末尾窗口，避免从头连发数千次 64 KiB 分片请求。 */
const TAIL_JUMP_THRESHOLD_BYTES = 256 * 1024;
/** 存在后续分片时的连续追赶间隔（毫秒）。 */
const STREAM_CATCHUP_DELAY_MS = 80;
/** 完整日志下载的分片循环上限（64 KiB/片 × 2048 ≈ 128 MiB），防止异常响应导致死循环。 */
const MAX_FULL_LOG_CHUNKS = 2048;

interface LogLineEntry {
  readonly seq: number;
  readonly text: string;
}

interface StreamState {
  readonly status: "loading" | "not_started" | "cleared" | "available";
  readonly lines: readonly LogLineEntry[];
  readonly nextSeq: number;
  readonly totalBytes: number;
  readonly trimmed: boolean;
  readonly hasBufferedNewOutput: boolean;
  readonly error: unknown;
}

interface StreamProps {
  /** 当前展示的作业记录，用于判断运行态与终态。 */
  job: Job;
}

const INITIAL_STREAM: StreamState = {
  status: "loading",
  lines: [],
  nextSeq: 1,
  totalBytes: 0,
  trimmed: false,
  hasBufferedNewOutput: false,
  error: undefined,
};

function isDocumentHidden(): boolean {
  return typeof document !== "undefined" && document.hidden;
}

/** 跳读至字节偏移中段后，丢弃首个换行符之前的半截 UTF-8 字符或残缺行前缀。 */
function trimJumpedChunkLines(lines: readonly string[]): string[] {
  const first = lines[0];
  if (first === undefined) return [];
  const newlineIndex = first.indexOf("\n");
  if (newlineIndex >= 0) {
    const rest = first.slice(newlineIndex + 1);
    return rest.length > 0 ? [rest, ...lines.slice(1)] : lines.slice(1);
  }
  return lines.slice(1);
}

/** 暂停滚底期间将待刷新的新输出限制在 MAX_RENDERED_LINES 行以内，防止数小时运行撑爆内存。 */
function appendBoundedLines(
  current: readonly string[],
  incoming: readonly string[],
): { lines: string[]; trimmed: boolean } {
  if (incoming.length >= MAX_RENDERED_LINES) {
    return { lines: incoming.slice(-MAX_RENDERED_LINES), trimmed: true };
  }
  const combinedLength = current.length + incoming.length;
  if (combinedLength <= MAX_RENDERED_LINES) {
    return { lines: [...current, ...incoming], trimmed: false };
  }
  return {
    lines: [...current.slice(combinedLength - MAX_RENDERED_LINES), ...incoming],
    trimmed: true,
  };
}

/**
 * 实时流式展示工具作业的完整 stdout/stderr 输出。
 * @param props - 包含当前作业记录的属性对象。
 * @returns 含状态标签、自动滚底开关、复制按钮和可滚动等宽终端面板的视图。
 * @throws 无；请求失败通过 DiagnosticCard 呈现。
 * @sideEffects 定时调用 GET /api/jobs/{job_id}/log-chunk 并按 offset 增量追加行；标签页隐藏期间暂停定时器直至重新可见。
 * @timeSemantics 运行中每 JOB_STREAM_POLL_INTERVAL_MS 拉取新分片；超 256 KiB 初始日志直接跳读末尾窗口；进入终态拉完末尾后停止。
 */
export function ToolStreamLog(props: StreamProps): ReactElement {
  const { job } = props;
  const client = useAccountClient();
  const [state, setState] = useState<StreamState>(INITIAL_STREAM);
  const [autoScroll, setAutoScroll] = useState(true);
  const [onlyErrors, setOnlyErrors] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState<unknown>(undefined);
  const [copied, setCopied] = useState(false);
  const logRef = useRef<HTMLPreElement | null>(null);
  const downloadAbortRef = useRef<AbortController | null>(null);
  const offsetRef = useRef(0);
  const skipPartialLineRef = useRef(false);
  const bufferedLinesRef = useRef<string[]>([]);
  const bufferedTrimmedRef = useRef(false);
  const bufferedTotalBytesRef = useRef(0);
  const autoScrollRef = useRef(true);
  const activeKeyRef = useRef<{ client: unknown; jobId: string }>({ client, jobId: job.job_id });
  const terminal = isJobTerminal(job);
  const terminalRef = useRef(terminal);
  useEffect(() => {
    terminalRef.current = terminal;
  }, [terminal]);
  useEffect(() => {
    autoScrollRef.current = autoScroll;
  }, [autoScroll]);
  useEffect(() => {
    // 仅当切换作业编号或客户端时才归零游标并重置缓冲；同一作业从 queued -> running -> completed
    // 状态跃迁时必须延续 offsetRef.current，避免从第 0 字节把整份历史日志重复拼接多遍。
    if (activeKeyRef.current.client !== client || activeKeyRef.current.jobId !== job.job_id) {
      activeKeyRef.current = { client, jobId: job.job_id };
      offsetRef.current = 0;
      skipPartialLineRef.current = false;
      bufferedLinesRef.current = [];
      bufferedTrimmedRef.current = false;
      bufferedTotalBytesRef.current = 0;
      setState(INITIAL_STREAM);
    }
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let pausedByHidden = false;
    let inFlight = false;

    const scheduleNext = (delayMs: number): void => {
      if (controller.signal.aborted) return;
      if (isDocumentHidden()) {
        pausedByHidden = true;
        return;
      }
      pausedByHidden = false;
      timer = setTimeout(() => {
        timer = undefined;
        if (isDocumentHidden()) {
          pausedByHidden = true;
          return;
        }
        void poll();
      }, delayMs);
    };

    const handleAvailableChunk = (chunk: JobLogChunk["chunk"]): void => {
      offsetRef.current = chunk.next_offset;
      let lines = chunk.lines;
      if (skipPartialLineRef.current) {
        if (lines.length > 0) {
          lines = trimJumpedChunkLines(lines);
          skipPartialLineRef.current = false;
        } else if (chunk.next_offset > chunk.offset) {
          skipPartialLineRef.current = false;
        }
      }
      if (!autoScrollRef.current) {
        bufferedTotalBytesRef.current = chunk.total_bytes;
        if (lines.length > 0) {
          const bounded = appendBoundedLines(bufferedLinesRef.current, lines);
          bufferedLinesRef.current = bounded.lines;
          if (bounded.trimmed) bufferedTrimmedRef.current = true;
          setState((prev) =>
            prev.hasBufferedNewOutput && prev.error === undefined
              ? prev
              : { ...prev, hasBufferedNewOutput: true, error: undefined },
          );
        } else {
          setState((prev) => (prev.error === undefined ? prev : { ...prev, error: undefined }));
        }
        return;
      }
      setState((prev) => mergeChunk(prev, { ...chunk, lines }));
    };

    const poll = async (): Promise<void> => {
      inFlight = true;
      pausedByHidden = false;
      try {
        const requestedOffset = offsetRef.current;
        const result = await getJobLogChunk({
          client,
          payload: { jobId: job.job_id, offset: requestedOffset },
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        const { chunk } = result;
        if (
          requestedOffset === 0 &&
          chunk.status === "available" &&
          chunk.has_more &&
          chunk.total_bytes > TAIL_JUMP_THRESHOLD_BYTES
        ) {
          offsetRef.current = chunk.total_bytes - TAIL_JUMP_THRESHOLD_BYTES;
          skipPartialLineRef.current = true;
          bufferedTrimmedRef.current = true;
          setState((prev) => ({
            ...prev,
            totalBytes: chunk.total_bytes,
            trimmed: true,
            error: undefined,
          }));
          inFlight = false;
          scheduleNext(0);
          return;
        }
        if (chunk.status === "available") {
          handleAvailableChunk(chunk);
        } else {
          offsetRef.current = 0;
          skipPartialLineRef.current = false;
          bufferedLinesRef.current = [];
          bufferedTrimmedRef.current = false;
          bufferedTotalBytesRef.current = 0;
          setState((prev) => mergeChunk(prev, chunk));
        }
        inFlight = false;
        if (chunk.has_more) {
          scheduleNext(STREAM_CATCHUP_DELAY_MS);
          return;
        }
        if (!terminalRef.current) {
          scheduleNext(JOB_STREAM_POLL_INTERVAL_MS);
        }
      } catch (error: unknown) {
        inFlight = false;
        if (!controller.signal.aborted) {
          setState((prev) => ({ ...prev, error }));
        }
      }
    };

    const onVisibilityChange = (): void => {
      if (controller.signal.aborted) return;
      if (isDocumentHidden()) {
        if (timer !== undefined) {
          clearTimeout(timer);
          timer = undefined;
          pausedByHidden = true;
        }
        return;
      }
      if (pausedByHidden && !inFlight) {
        pausedByHidden = false;
        void poll();
      }
    };

    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisibilityChange);
    }
    if (isDocumentHidden()) {
      pausedByHidden = true;
    } else {
      void poll();
    }
    return () => {
      controller.abort();
      if (timer !== undefined) clearTimeout(timer);
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisibilityChange);
      }
    };
  }, [client, job.job_id, job.state]);
  useEffect(
    () => () => {
      downloadAbortRef.current?.abort();
      downloadAbortRef.current = null;
    },
    [job.job_id],
  );
  useEffect(() => {
    if (autoScroll && logRef.current) {
      logRef.current.scrollTop = logRef.current.scrollHeight;
    }
  }, [state.nextSeq, autoScroll, onlyErrors]);

  const visibleStatus: StreamState["status"] = state.status;
  const visibleLines: readonly LogLineEntry[] = state.status === "cleared" ? [] : state.lines;
  const displayedLines: readonly LogLineEntry[] = onlyErrors
    ? visibleLines.filter((item) => isErrorOrStderrLine(item.text))
    : visibleLines;
  const outcomeSummary = terminal ? buildStreamOutcomeSummary(job, visibleLines) : null;

  async function handleDownloadFullLog(): Promise<void> {
    downloadAbortRef.current?.abort();
    const controller = new AbortController();
    downloadAbortRef.current = controller;
    setDownloading(true);
    setDownloadError(undefined);
    try {
      await downloadFullJobLog(client, job.job_id, controller.signal);
    } catch (error: unknown) {
      if (!controller.signal.aborted) {
        setDownloadError(error);
      }
    } finally {
      if (downloadAbortRef.current === controller) {
        downloadAbortRef.current = null;
      }
      if (!controller.signal.aborted) {
        setDownloading(false);
      }
    }
  }

  function handleToggleAutoScroll(checked: boolean): void {
    autoScrollRef.current = checked;
    setAutoScroll(checked);
    if (!checked) return;
    const pendingLines = bufferedLinesRef.current;
    const pendingTrimmed = bufferedTrimmedRef.current;
    const pendingTotalBytes = bufferedTotalBytesRef.current;
    bufferedLinesRef.current = [];
    bufferedTrimmedRef.current = false;
    bufferedTotalBytesRef.current = 0;
    setState((prev) => {
      const base: StreamState = {
        ...prev,
        trimmed: prev.trimmed || pendingTrimmed,
        hasBufferedNewOutput: false,
      };
      if (pendingLines.length === 0 && pendingTotalBytes === 0) {
        return base;
      }
      return mergeChunk(base, {
        status: "available",
        lines: pendingLines,
        total_bytes: Math.max(prev.totalBytes, pendingTotalBytes),
      });
    });
  }

  return (
    <section className="tools-stream-panel" aria-label="工具流式输出">
      <Flex align="center" justify="space-between" wrap gap="small">
        <Flex align="center" gap="small" wrap>
          <Tag color={terminal ? "default" : "processing"}>
            {terminal ? "输出已结束" : "实时流式输出中"}
          </Tag>
          {!autoScroll && state.hasBufferedNewOutput && (
            <Tag color="warning">已暂停滚底（有新输出）</Tag>
          )}
          <Typography.Text type="secondary">
            {onlyErrors
              ? `筛选后 ${String(displayedLines.length)} / ${String(state.lines.length)} 行`
              : `共 ${String(state.lines.length)} 行`}
            （{state.totalBytes} bytes）
            {state.trimmed ? ` · 仅保留最近 ${String(MAX_STREAM_LINES)} 行` : ""}
          </Typography.Text>
        </Flex>
        <Flex align="center" gap="middle" wrap>
          <Flex align="center" gap="small">
            <Typography.Text>仅看 stderr / 报错</Typography.Text>
            <Switch aria-label="仅看 stderr / 报错" checked={onlyErrors} onChange={setOnlyErrors} />
          </Flex>
          <Flex align="center" gap="small">
            <Typography.Text>自动滚底</Typography.Text>
            <Switch aria-label="自动滚底" checked={autoScroll} onChange={handleToggleAutoScroll} />
          </Flex>
          <Button
            size="small"
            loading={downloading}
            disabled={visibleStatus !== "available" || state.totalBytes === 0}
            onClick={() => {
              void handleDownloadFullLog();
            }}
          >
            下载完整日志
          </Button>
          <Button
            size="small"
            disabled={displayedLines.length === 0}
            onClick={() => {
              void copyText(displayedLines.map((item) => item.text).join("\n"), setCopied);
            }}
          >
            {copied ? "已复制" : "复制输出"}
          </Button>
        </Flex>
      </Flex>
      {state.error !== undefined && <DiagnosticCard failure={toFailureView(state.error)} />}
      {downloadError !== undefined && <DiagnosticCard failure={toFailureView(downloadError)} />}
      {outcomeSummary && (
        <Alert
          type={outcomeSummary.alertType}
          showIcon
          className="tools-outcome-banner"
          title={outcomeSummary.title}
          description={
            <div className="tools-failure-banner-body">
              {outcomeSummary.diagnosticReason && (
                <Typography.Paragraph className="tools-failure-summary">
                  {outcomeSummary.diagnosticReason}
                </Typography.Paragraph>
              )}
              {outcomeSummary.tailLines.length > 0 && (
                <pre aria-label="末尾关键输出摘要" className="tools-error-tail">
                  {outcomeSummary.tailLines.join("\n")}
                </pre>
              )}
            </div>
          }
        />
      )}
      <StreamBody
        status={visibleStatus}
        lines={displayedLines}
        totalLoadedLines={visibleLines.length}
        onlyErrors={onlyErrors}
        logRef={logRef}
      />
    </section>
  );
}

function StreamBody(props: {
  status: StreamState["status"];
  lines: readonly LogLineEntry[];
  totalLoadedLines: number;
  onlyErrors: boolean;
  logRef: React.RefObject<HTMLPreElement | null>;
}): ReactElement {
  const { status, lines, totalLoadedLines, onlyErrors, logRef } = props;
  if (status === "loading") return <Typography.Text>正在连接工具输出…</Typography.Text>;
  if (status === "not_started") return <Typography.Text>作业排队中，尚未产生输出</Typography.Text>;
  if (status === "cleared") return <Typography.Text>作业日志已清除</Typography.Text>;
  if (onlyErrors && lines.length === 0 && totalLoadedLines > 0) {
    return (
      <pre ref={logRef} role="log" aria-label="工具流式日志" className="tools-stream-log">
        当前缓冲窗口中未匹配到 stderr 或报错行（可关闭筛选或点击“下载完整日志”查看全文）。
      </pre>
    );
  }
  return (
    <pre ref={logRef} role="log" aria-label="工具流式日志" className="tools-stream-log">
      {lines.map((line) => (
        <div key={line.seq} className={isStderrLine(line.text) ? "tools-log-stderr" : undefined}>
          {line.text}
        </div>
      ))}
    </pre>
  );
}

function mergeChunk(
  prev: StreamState,
  chunk: {
    status: "available" | "not_started" | "cleared";
    lines: string[];
    total_bytes: number;
  },
): StreamState {
  if (chunk.status !== "available") {
    return {
      status: chunk.status,
      lines: [],
      nextSeq: 1,
      totalBytes: 0,
      trimmed: false,
      hasBufferedNewOutput: false,
      error: undefined,
    };
  }
  if (chunk.lines.length === 0) {
    return {
      ...prev,
      status: "available",
      totalBytes: chunk.total_bytes,
      hasBufferedNewOutput: false,
      error: undefined,
    };
  }
  const appended: LogLineEntry[] = chunk.lines.map((text, idx) => ({
    seq: prev.nextSeq + idx,
    text,
  }));
  const combined = [...prev.lines, ...appended];
  const trimmed = prev.trimmed || combined.length > MAX_STREAM_LINES;
  const lines = combined.length > MAX_STREAM_LINES ? combined.slice(-MAX_STREAM_LINES) : combined;
  return {
    status: "available",
    lines,
    nextSeq: prev.nextSeq + chunk.lines.length,
    totalBytes: chunk.total_bytes,
    trimmed,
    hasBufferedNewOutput: false,
    error: undefined,
  };
}

function isStderrLine(line: string): boolean {
  return /\bstderr\s+[^│]*│/u.test(line);
}

const KEY_ERROR_LINE_RE =
  /(error|exception|traceback|failed|fatal|assert|errno|panic|permission denied|not found|报错|失败|异常)/iu;

function isErrorOrStderrLine(line: string): boolean {
  return isStderrLine(line) || KEY_ERROR_LINE_RE.test(line);
}

async function downloadFullJobLog(
  client: ReturnType<typeof useAccountClient>,
  jobId: string,
  signal: AbortSignal,
): Promise<void> {
  let offset = 0;
  const allLines: string[] = [];
  for (let step = 0; step < MAX_FULL_LOG_CHUNKS; step += 1) {
    const { chunk } = await getJobLogChunk({ client, payload: { jobId, offset }, signal });
    if (chunk.status !== "available") {
      break;
    }
    if (chunk.lines.length > 0) {
      allLines.push(...chunk.lines);
    }
    if (!chunk.has_more || chunk.next_offset <= offset) {
      break;
    }
    offset = chunk.next_offset;
  }
  if (signal.aborted) return;
  const payload = allLines.length > 0 ? `${allLines.join("\n")}\n` : "";
  const blob = new Blob([payload], { type: "text/plain;charset=utf-8" });
  if (typeof URL === "undefined" || typeof URL.createObjectURL !== "function") return;
  const href = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = href;
  anchor.download = `job-${jobId}.log`;
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  if (typeof URL.revokeObjectURL === "function") {
    URL.revokeObjectURL(href);
  }
}

interface StreamOutcomeSummary {
  readonly alertType: "error" | "warning" | "success";
  readonly title: string;
  readonly diagnosticReason: string | null;
  readonly tailLines: readonly string[];
}

function isFailedStreamJob(job: Job): boolean {
  const exitCode = job.summary?.tool_exit_code ?? null;
  return (
    job.summary?.outcome === "failed" ||
    job.summary?.aborted === true ||
    (exitCode !== null && exitCode !== 0)
  );
}

function resolveStreamStage(
  job: Job,
  firstStage: string | undefined,
  isPreflight: boolean,
): string {
  if (firstStage) return firstStage;
  const summaryStage = job.summary?.progress?.stage_name;
  if (summaryStage) return summaryStage;
  if (job.progress?.stage_name) return job.progress.stage_name;
  return isPreflight ? "执行只读预检" : "运行独立工具";
}

function selectFailureTailLines(nonEmpty: readonly string[]): readonly string[] {
  const keyLines = nonEmpty.filter((line) => isStderrLine(line) || KEY_ERROR_LINE_RE.test(line));
  return (keyLines.length > 0 ? keyLines : nonEmpty).slice(-6);
}

function buildStreamOutcomeSummary(
  job: Job,
  visibleLines: readonly LogLineEntry[],
): StreamOutcomeSummary | null {
  const isFailed = isFailedStreamJob(job);
  const isPreflight = job.type_name === "tool_preflight";
  if (!isFailed && !isPreflight) return null;

  const firstDiag = job.diagnostics.flatMap((group) => group.samples)[0];
  const stage = resolveStreamStage(job, firstDiag?.stage, isPreflight);
  const exitCode = job.summary?.tool_exit_code ?? null;
  const exitText = exitCode !== null ? ` · 退出码 ${String(exitCode)}` : "";
  const nonEmpty = visibleLines.map((item) => item.text.trim()).filter((line) => line.length > 0);

  if (isFailed) {
    return {
      alertType: "error",
      title: `执行失败 · 阶段：${stage}${exitText}`,
      diagnosticReason: firstDiag?.actual ?? null,
      tailLines: selectFailureTailLines(nonEmpty),
    };
  }

  const hasWarnings =
    job.summary?.outcome === "succeeded_with_warnings" || (job.summary?.warning_count ?? 0) > 0;
  return {
    alertType: hasWarnings ? "warning" : "success",
    title: `只读预检已完成 · 阶段：${stage}${exitText}`,
    diagnosticReason: firstDiag?.actual ?? null,
    tailLines: nonEmpty.slice(-5),
  };
}

async function copyText(text: string, setCopied: (value: boolean) => void): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
    setCopied(true);
    setTimeout(() => {
      setCopied(false);
    }, 1500);
  } catch {
    setCopied(false);
  }
}
