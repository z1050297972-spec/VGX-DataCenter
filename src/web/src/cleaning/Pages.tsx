// 清洗报告页（M4.5-04）：展示持久化事实，选择仅在本次页面内存中存在；不重跑检查算法。
import { useMemo, useState, type ReactElement } from "react";
import { useQuery } from "@tanstack/react-query";
import { getRouteApi, Link } from "@tanstack/react-router";
import {
  Alert,
  Breadcrumb,
  Button,
  Card,
  Checkbox,
  Collapse,
  Descriptions,
  Space,
  Typography,
} from "antd";
import type { CleaningPreview, CleaningReport } from "../api/cleaning";
import { getCleaningPreview } from "../api/cleaning";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { DiagnosticCard, DiagnosticEntries } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { ReportRules } from "./Rules";
import { CleaningProcess } from "./Process";
import { ConvertFromReport } from "./Convert";
import { EpisodeTable, FileTable, episodeKey } from "./Tables";
import "./cleaning.css";

const route = getRouteApi("/cleaning/$jobId");
// 报告是持久化快照；短时缓存 10 秒，不后台刷新以免覆盖用户选择。
const REPORT_STALE_TIME_MS = 10_000;
const REPORT_GC_TIME_MS = 5 * 60 * 1000;

/**
 * 读取并显示一个清洗预览报告。
 * @returns 报告、清洗流程、规则说明、选择表和底部转换区域；404 明确表示没有报告。
 * @throws 无；接口失败使用统一诊断组件。
 * @sideEffects 按账号和路由编号读取报告；问题筛选写入类型化 URL，选择不持久化。
 * @timeSemantics 生成时间转浏览器本地显示；离页取消，不轮询、不自动重试。
 */
export function CleaningReportPage(): ReactElement {
  const { jobId } = route.useParams();
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const query = useQuery({
    queryKey: ["cleaning-report", identity.data?.account_id, jobId],
    enabled: !!identity.data,
    queryFn: ({ signal }) => getCleaningPreview({ client, signal, payload: jobId }),
    staleTime: REPORT_STALE_TIME_MS,
    gcTime: REPORT_GC_TIME_MS,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  if (query.error) {
    const failure = toFailureView(query.error);
    return (
      <>
        {failure.kind === "problem" && failure.problem.status === 404 && (
          <Alert type="info" title="没有清洗报告" />
        )}
        <DiagnosticCard failure={failure} />
      </>
    );
  }
  if (!query.data) return <Typography.Text>正在读取清洗报告…</Typography.Text>;
  return (
    <Report
      key={`${identity.data?.account_id ?? ""}:${jobId}`}
      preview={query.data}
      jobId={jobId}
    />
  );
}

function defaultExcludedFiles(report: CleaningReport, native: boolean): Set<number> {
  return new Set([
    ...report.files
      .filter((file) => file.default_excluded || file.fatal_issues.length > 0)
      .map((file) => file.file_index),
    // 原生格式的严重数值问题也归到整集开关，避免恢复后仍被隐藏的段选择排除。
    ...(native
      ? report.episodes
          .filter(
            (episode) => episode.default_action === "exclude" || episode.fatal_issues.length > 0,
          )
          .map((episode) => episode.file_index)
      : []),
  ]);
}

function defaultExcludedEpisodes(report: CleaningReport, native: boolean): Set<string> {
  return new Set(
    native
      ? []
      : report.episodes
          .filter(
            (episode) => episode.default_action === "exclude" || episode.fatal_issues.length > 0,
          )
          .map(episodeKey),
  );
}

function Report({ preview, jobId }: { preview: CleaningPreview; jobId: string }): ReactElement {
  const report = preview.report;
  const native = ["agibot_native", "pika_native"].includes(report.source_format);
  const [excludedFiles, setExcludedFiles] = useState(() => defaultExcludedFiles(report, native));
  const [excludedEpisodes, setExcludedEpisodes] = useState(() =>
    defaultExcludedEpisodes(report, native),
  );
  const search = route.useSearch();
  const navigate = route.useNavigate();
  // 始终按报告顺序计算最终产物编号；过滤表格不能影响编号或请求身份。
  const activeEpisodes = useMemo(
    () => report.episodes.filter((episode) => !excludedFiles.has(episode.file_index)),
    [report.episodes, excludedFiles],
  );
  const keptEpisodes = useMemo(
    () => activeEpisodes.filter((episode) => !excludedEpisodes.has(episodeKey(episode))),
    [activeEpisodes, excludedEpisodes],
  );
  const numbers = useMemo(
    () => new Map(keptEpisodes.map((episode, index) => [episodeKey(episode), index])),
    [keptEpisodes],
  );
  const fileCount = useMemo(
    () => report.files.filter((file) => !excludedFiles.has(file.file_index)).length,
    [report.files, excludedFiles],
  );
  const toggleFile = (index: number) => {
    if (report.files.find((file) => file.file_index === index)?.fatal_issues.length) return;
    setExcludedFiles((previous) => toggled(previous, index));
  };
  const resetToDefault = () => {
    setExcludedFiles(defaultExcludedFiles(report, native));
    setExcludedEpisodes(defaultExcludedEpisodes(report, native));
  };
  const excludeAllWithWarnings = () => {
    setExcludedFiles((previous) => {
      const next = new Set(previous);
      for (const file of report.files) {
        if (file.warnings.length > 0 || file.fatal_issues.length > 0) next.add(file.file_index);
      }
      if (native) {
        for (const episode of report.episodes) {
          if (episode.issues.length > 0 || episode.fatal_issues.length > 0) {
            next.add(episode.file_index);
          }
        }
      }
      return next;
    });
    if (!native) {
      setExcludedEpisodes((previous) => {
        const next = new Set(previous);
        for (const episode of report.episodes) {
          if (episode.issues.length > 0 || episode.fatal_issues.length > 0) {
            next.add(episodeKey(episode));
          }
        }
        return next;
      });
    }
  };
  return (
    <section className="cleaning-page">
      <header className="app-page-header">
        <Breadcrumb
          items={[
            { title: "数据" },
            {
              title: (
                <Link to="/jobs/$jobId" params={{ jobId }}>
                  预览作业 #{jobId}
                </Link>
              ),
            },
            { title: "清洗报告" },
          ]}
        />
        <Typography.Title level={2} className="app-page-title">
          清洗报告 #{jobId}
        </Typography.Title>
      </header>
      <Card className="cleaning-section" title="报告概要">
        <Descriptions
          items={[
            { key: "dataset", label: "数据集", children: preview.dataset_id },
            { key: "tool", label: "工具", children: preview.tool_name },
            { key: "model", label: "型号", children: preview.robot_model },
            {
              key: "time",
              label: "生成时间",
              children: new Date(preview.created_at).toLocaleString(),
            },
            {
              key: "files",
              label: native ? "Episode 数 / 默认剔除" : "文件数 / 默认剔除",
              children: `${String(report.summary.files)} / ${String(
                report.summary.excluded_files + (native ? report.summary.excluded_episodes : 0),
              )}`,
            },
            ...(!native
              ? [
                  {
                    key: "episodes",
                    label: "episode 数 / 默认剔除",
                    children: `${String(report.summary.episodes)} / ${String(report.summary.excluded_episodes)}`,
                  },
                ]
              : []),
            {
              key: "frames",
              label: native ? "可转帧数" : "对齐保留帧 / 基准帧",
              children: native
                ? String(report.summary.kept_frames)
                : `${String(report.summary.kept_frames)} / ${String(report.summary.reference_frames)}`,
            },
          ]}
        />
        <DiagnosticEntries diagnostics={report.warnings} />
      </Card>
      <Collapse
        className="cleaning-section"
        items={[
          {
            key: "process",
            label:
              report.source_format === "pika_native"
                ? "查看 Pika 预检与转换流程"
                : "查看清洗流程与说明",
            children: <CleaningProcess report={report} />,
          },
          { key: "rules", label: "规则说明", children: <ReportRules report={report} /> },
        ]}
      />
      <Card
        className="cleaning-section"
        title={native ? "Episode" : report.source_format === "agibot_lerobot21" ? "归档" : "文件"}
        extra={
          <Space wrap size="small">
            <Button size="small" onClick={resetToDefault}>
              恢复默认选择
            </Button>
            <Button size="small" onClick={excludeAllWithWarnings}>
              剔除全部带警告项
            </Button>
          </Space>
        }
      >
        <FileTable report={report} excludedFiles={excludedFiles} toggleFile={toggleFile} />
        {native && (
          <Typography.Paragraph>
            当前保留：{keptEpisodes.length} 个 Episode，
            {keptEpisodes.reduce((sum, episode) => sum + episode.frame_count, 0)} 帧
          </Typography.Paragraph>
        )}
      </Card>
      {!native && (
        <Card className="cleaning-section" title="episode">
          <Checkbox
            checked={search.onlyIssues}
            onChange={(event) => {
              void navigate({ search: { onlyIssues: event.target.checked }, replace: true });
            }}
          >
            只看有问题的 episode
          </Checkbox>
          <Typography.Paragraph>
            当前保留：{fileCount} 个文件，{keptEpisodes.length} 个 episode，
            {keptEpisodes.reduce((sum, episode) => sum + episode.frame_count, 0)} 帧
          </Typography.Paragraph>
          <EpisodeTable
            report={report}
            excludedFiles={excludedFiles}
            toggleFile={toggleFile}
            excludedEpisodes={excludedEpisodes}
            numbers={numbers}
            onlyIssues={search.onlyIssues}
            toggleEpisode={(key) => {
              if (
                report.episodes.find((episode) => episodeKey(episode) === key)?.fatal_issues.length
              )
                return;
              setExcludedEpisodes((previous) => toggled(previous, key));
            }}
          />
        </Card>
      )}
      <Card className="cleaning-section" title="进行转换">
        <ConvertFromReport
          preview={preview}
          jobId={jobId}
          excludedFiles={report.files
            .filter((file) => excludedFiles.has(file.file_index))
            .map((file) => file.file_index)}
          excludedEpisodes={activeEpisodes
            .filter((episode) => excludedEpisodes.has(episodeKey(episode)))
            .map(({ file_index, segment_index }) => ({ file_index, segment_index }))}
          fileCount={fileCount}
          episodeCount={keptEpisodes.length}
        />
      </Card>
    </section>
  );
}

function toggled<T>(previous: Set<T>, key: T): Set<T> {
  const next = new Set(previous);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  return next;
}
