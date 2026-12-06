import "./tools.css";
// 增量流式日志面板（ADR 0013）：按字节偏移追加输出行，保留有界行数缓冲并支持自动滚底。
import { useEffect, useRef, useState, type ReactElement } from "react";
import { Button, Flex, Switch, Tag, Typography } from "antd";
import { useAccountClient } from "../accounts/runtime";
import { getJobLogChunk, JOB_STREAM_POLL_INTERVAL_MS, type Job } from "../api/jobs";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { isJobTerminal } from "../jobs/progress";

/** 浏览器内存中最多保留的日志行数，防止长时间大输出拖垮页面内存。 */
const MAX_STREAM_LINES = 2000;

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
  readonly error: unknown;
}

interface FrozenLogSnapshot {
  readonly jobId: string;
  readonly status: StreamState["status"];
  readonly lines: readonly LogLineEntry[];
  readonly lastSeq: number;
}

const INITIAL_STREAM: StreamState = {
  status: "loading",
  lines: [],
  nextSeq: 1,
  totalBytes: 0,
  trimmed: false,
  error: undefined,
};

interface StreamProps {
  /** 当前展示的作业记录，用于判断运行态与终态。 */
  job: Job;
}

/**
 * 实时流式展示工具作业的完整 stdout/stderr 输出。
 * @param props - 包含当前作业记录的属性对象。
 * @returns 含状态标签、自动滚底开关、复制按钮和可滚动等宽终端面板的视图。
 * @throws 无；请求失败通过 DiagnosticCard 呈现。
 * @sideEffects 定时调用 GET /api/jobs/{job_id}/log-chunk 并按 offset 增量追加行。
 * @timeSemantics 运行中每 JOB_STREAM_POLL_INTERVAL_MS 拉取新分片；进入终态拉完末尾后停止。
 */
export function ToolStreamLog(props: StreamProps): ReactElement {
  const { job } = props;
  const client = useAccountClient();
  const [state, setState] = useState<StreamState>(INITIAL_STREAM);
  const [autoScroll, setAutoScroll] = useState(true);
  const [frozenSnapshot, setFrozenSnapshot] = useState<FrozenLogSnapshot | null>(null);
  const [copied, setCopied] = useState(false);
  const logRef = useRef<HTMLPreElement | null>(null);
  const offsetRef = useRef(0);
  const activeKeyRef = useRef<{ client: unknown; jobId: string }>({ client, jobId: job.job_id });
  const terminal = isJobTerminal(job);
  const terminalRef = useRef(terminal);
  useEffect(() => {
    terminalRef.current = terminal;
  }, [terminal]);
  useEffect(() => {
    // 仅当切换作业编号或客户端时才归零游标并重置缓冲；同一作业从 queued -> running -> completed
    // 状态跃迁时必须延续 offsetRef.current，避免从第 0 字节把整份历史日志重复拼接多遍。
    if (activeKeyRef.current.client !== client || activeKeyRef.current.jobId !== job.job_id) {
      activeKeyRef.current = { client, jobId: job.job_id };
      offsetRef.current = 0;
      setState(INITIAL_STREAM);
    }
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async (): Promise<void> => {
      try {
        const result = await getJobLogChunk({
          client,
          payload: { jobId: job.job_id, offset: offsetRef.current },
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        const { chunk } = result;
        offsetRef.current = chunk.status === "available" ? chunk.next_offset : 0;
        setState((prev) => mergeChunk(prev, chunk));
        if (chunk.has_more) {
          timer = setTimeout(() => void poll(), 80);
          return;
        }
        if (!terminalRef.current) {
          timer = setTimeout(() => void poll(), JOB_STREAM_POLL_INTERVAL_MS);
        }
      } catch (error: unknown) {
        if (!controller.signal.aborted) {
          setState((prev) => ({ ...prev, error }));
        }
      }
    };
    void poll();
    return () => {
      controller.abort();
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [client, job.job_id, job.state]);
  useEffect(() => {
    if (autoScroll && logRef.current) {
      logRef.current.scrollTop = logRef.current.scrollHeight;
    }
  }, [state.nextSeq, autoScroll]);

  const activeFreeze = !autoScroll && frozenSnapshot?.jobId === job.job_id ? frozenSnapshot : null;
  const hasBufferedNewOutput = activeFreeze !== null && state.nextSeq - 1 > activeFreeze.lastSeq;
  const visibleStatus: StreamState["status"] =
    state.status === "cleared" ? "cleared" : (activeFreeze?.status ?? state.status);
  const visibleLines: readonly LogLineEntry[] =
    state.status === "cleared" ? [] : (activeFreeze?.lines ?? state.lines);

  function handleToggleAutoScroll(checked: boolean): void {
    if (checked) {
      setFrozenSnapshot(null);
      setAutoScroll(true);
      return;
    }
    setFrozenSnapshot({
      jobId: job.job_id,
      status: state.status,
      lines: state.lines,
      lastSeq: state.nextSeq - 1,
    });
    setAutoScroll(false);
  }

  return (
    <section className="tools-stream-panel" aria-label="工具流式输出">
      <Flex align="center" justify="space-between" wrap gap="small">
        <Flex align="center" gap="small" wrap>
          <Tag color={terminal ? "default" : "processing"}>
            {terminal ? "输出已结束" : "实时流式输出中"}
          </Tag>
          {hasBufferedNewOutput && <Tag color="warning">已暂停滚底（有新输出）</Tag>}
          <Typography.Text type="secondary">
            共 {state.lines.length} 行（{state.totalBytes} bytes）
            {state.trimmed ? ` · 仅保留最近 ${String(MAX_STREAM_LINES)} 行` : ""}
          </Typography.Text>
        </Flex>
        <Flex align="center" gap="middle" wrap>
          <Flex align="center" gap="small">
            <Typography.Text>自动滚底</Typography.Text>
            <Switch aria-label="自动滚底" checked={autoScroll} onChange={handleToggleAutoScroll} />
          </Flex>
          <Button
            size="small"
            disabled={visibleLines.length === 0}
            onClick={() => {
              void copyText(visibleLines.map((item) => item.text).join("\n"), setCopied);
            }}
          >
            {copied ? "已复制" : "复制输出"}
          </Button>
        </Flex>
      </Flex>
      {state.error !== undefined && <DiagnosticCard failure={toFailureView(state.error)} />}
      <StreamBody status={visibleStatus} lines={visibleLines} logRef={logRef} />
    </section>
  );
}

function StreamBody(props: {
  status: StreamState["status"];
  lines: readonly LogLineEntry[];
  logRef: React.RefObject<HTMLPreElement | null>;
}): ReactElement {
  const { status, lines, logRef } = props;
  if (status === "loading") return <Typography.Text>正在连接工具输出…</Typography.Text>;
  if (status === "not_started") return <Typography.Text>作业排队中，尚未产生输出</Typography.Text>;
  if (status === "cleared") return <Typography.Text>作业日志已清除</Typography.Text>;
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
      error: undefined,
    };
  }
  if (chunk.lines.length === 0) {
    return { ...prev, status: "available", totalBytes: chunk.total_bytes, error: undefined };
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
    error: undefined,
  };
}

function isStderrLine(line: string): boolean {
  return /\bstderr\s+[^│]*│/u.test(line);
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
