// 检查页只提交作业和读取本次产物，原文格式与检查结论由 lerobot_validator 决定。
import { useState, type ReactElement } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { Button, Card, Flex, Select, Typography } from "antd";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { readFileText } from "../api/fileViewer";
import { listValidationReports, submitValidation } from "../api/models";
import { toFailureView } from "../api/problems";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { InlineJobProgressBanner } from "../jobs/InlineJobProgressBanner";
import { isJobTerminal } from "../jobs/progress";
import { useRemoteDatasetSelectOptions } from "./datasetOptions";
import { AdmissionGuide } from "./AdmissionGuide";
import { useTrackedModelJob } from "./queries";

const route = getRouteApi("/models");

export function AdmissionTab(): ReactElement {
  const { datasetId, jobId } = route.useSearch();
  const navigate = route.useNavigate();
  const client = useAccountClient();
  const datasets = useRemoteDatasetSelectOptions(datasetId ? [datasetId] : []);
  const submit = useMutation({
    mutationFn: (id: string) =>
      submitValidation({ client, payload: id, signal: new AbortController().signal }),
    onSuccess: (job, id) =>
      navigate({ search: { tab: "admission", datasetId: id, jobId: job.job_id }, replace: true }),
  });
  const tracked = useTrackedModelJob(jobId ?? null);
  const job = tracked.data;
  const busy =
    submit.isPending || Boolean(jobId && (tracked.isPending || (job && !isJobTerminal(job))));
  const error = submit.error ?? tracked.error;
  return (
    <div className="models-tab-body">
      <Card>
        <Flex align="center" gap="middle" wrap>
          <Select<string>
            aria-label="选择数据集"
            className="models-select-wide"
            placeholder="搜索数据集名称或 ID"
            showSearch={{ filterOption: false, onSearch: datasets.onSearch }}
            virtual={false}
            value={datasetId}
            loading={datasets.loading}
            disabled={busy}
            options={datasets.options}
            onChange={(id) => {
              submit.reset();
              datasets.recordSelection([id]);
              void navigate({ search: { tab: "admission", datasetId: id }, replace: true });
            }}
          />
          <Button
            type="primary"
            disabled={!datasetId}
            loading={busy}
            onClick={() => {
              if (datasetId) submit.mutate(datasetId);
            }}
          >
            开始检查
          </Button>
        </Flex>
      </Card>
      {error && <DiagnosticCard failure={toFailureView(error)} />}
      {job && <InlineJobProgressBanner job={job} labelPrefix="数据集检查" />}
      {job && job.diagnostics.length > 0 && <JobDiagnosticCard job={job} />}
      {datasetId && job?.state === "completed" && !submit.isPending && (
        <Reports key={job.job_id} datasetId={datasetId} jobId={job.job_id} />
      )}
      <AdmissionGuide />
    </div>
  );
}

/** 多子集默认显示第一份，按路径切换时只加载所选原文。 */
function Reports({ datasetId, jobId }: { datasetId: string; jobId: string }): ReactElement | null {
  const client = useAccountClient();
  const account = useCurrentAccount();
  const [selected, setSelected] = useState<string>();
  const key = ["models", account.data?.account_id, "validation", datasetId, jobId];
  const reports = useQuery({
    queryKey: key,
    queryFn: ({ signal }) =>
      listValidationReports({
        client,
        payload: { dataset_id: datasetId, job_id: jobId },
        signal,
      }),
  });
  const location = selected ?? reports.data?.[0] ?? "";
  const file = useQuery({
    queryKey: [...key, location],
    enabled: Boolean(location),
    queryFn: ({ signal }) => {
      const split = location.indexOf("/");
      return readFileText({
        client,
        signal,
        payload: { datasetId, linkName: location.slice(0, split), path: location.slice(split + 1) },
      });
    },
  });
  const error = reports.error ?? file.error;
  if (error) return <DiagnosticCard failure={toFailureView(error)} />;
  if (!location) return null;
  return (
    <Card>
      <div className="models-stack">
        {reports.data && reports.data.length > 1 ? (
          <Select
            aria-label="报告路径"
            value={location}
            onChange={setSelected}
            options={reports.data.map((path) => ({ value: path, label: path }))}
          />
        ) : (
          <Typography.Text strong>{location}</Typography.Text>
        )}
        <pre className="models-validation-report">
          {file.isPending ? "正在读取报告…" : file.data}
        </pre>
      </div>
    </Card>
  );
}
