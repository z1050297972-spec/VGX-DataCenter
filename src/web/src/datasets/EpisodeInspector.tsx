// 最小化 LeRobot v3 单条 Episode 同步查看器：双相机共享时间游标 + 1 条可选 state/action 保极值曲线。
import { useEffect, useMemo, useRef, useState, type MouseEvent, type ReactElement } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Flex, InputNumber, Select, Slider, Space, Tag, Typography } from "antd";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import {
  fileUrl,
  inspectEpisode,
  readVideoInfo,
  videoUrl,
  type EpisodeCameraView,
  type EpisodeCurvePoint,
  type EpisodeFeatureOption,
  type EpisodeInspectView,
} from "../api/fileViewer";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";

export interface EpisodeInspectorProps {
  readonly datasetId: string;
  readonly linkName: string;
  /** 相对于链接目标的子目录路径（空串表示链接根目录本身为 LeRobot v3 根目录）。 */
  readonly subsetPath: string;
  /** 当用户需要切回目录树选择子集目录时回调。 */
  readonly onBrowseFiles?: () => void;
}

const INSPECT_QUERY_OPTIONS = {
  retry: false,
  staleTime: 15_000,
  gcTime: 60_000,
  refetchOnWindowFocus: false,
  refetchOnReconnect: false,
} as const;

const SVG_WIDTH = 800;
const SVG_HEIGHT = 180;
const SVG_PAD_LEFT = 56;
const SVG_PAD_RIGHT = 16;
const SVG_PAD_TOP = 14;
const SVG_PAD_BOTTOM = 26;
const SYNC_DRIFT_TOLERANCE_S = 0.15;

function av1Unsupported(codec: string | undefined): boolean {
  return (
    codec === "av1" &&
    typeof document !== "undefined" &&
    !document.createElement("video").canPlayType('video/mp4; codecs="av01.0.05M.08"')
  );
}

function findNearestPoint(
  points: readonly EpisodeCurvePoint[],
  targetS: number,
): EpisodeCurvePoint | null {
  if (points.length === 0) return null;
  let low = 0;
  let high = points.length - 1;
  while (low < high) {
    const mid = Math.floor((low + high) / 2);
    const pt = points[mid];
    if (pt && pt.t_s < targetS) low = mid + 1;
    else high = mid;
  }
  const curr = points[low];
  const prev = low > 0 ? points[low - 1] : undefined;
  if (!curr) return prev ?? null;
  if (!prev) return curr;
  return Math.abs(prev.t_s - targetS) <= Math.abs(curr.t_s - targetS) ? prev : curr;
}

function formatMetric(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "N/A";
  const abs = Math.abs(value);
  if (abs >= 1000 || (abs > 0 && abs < 0.001)) return value.toExponential(3);
  return value.toFixed(4);
}

function buildDimensionOptions(feature: EpisodeFeatureOption | undefined) {
  if (!feature) return [];
  return Array.from({ length: feature.dim_count }, (_, idx) => {
    const dimName = feature.names[idx];
    return {
      value: idx,
      label: dimName ? `[${String(idx)}] ${dimName}` : `维度 ${String(idx)}`,
    };
  });
}

/** LeRobot v3 单条 Episode 同步查看面板。 */
export function EpisodeInspector(props: EpisodeInspectorProps): ReactElement {
  const { datasetId, linkName, subsetPath, onBrowseFiles } = props;
  const client = useAccountClient();
  const identity = useCurrentAccount();

  const [episodeIndex, setEpisodeIndex] = useState(0);
  const [featureKey, setFeatureKey] = useState<string | undefined>(undefined);
  const [dimIndex, setDimIndex] = useState(0);

  const query = useQuery({
    ...INSPECT_QUERY_OPTIONS,
    enabled: Boolean(datasetId && linkName),
    queryKey: [
      "datasets",
      identity.data?.account_id,
      "episode-inspect",
      datasetId,
      linkName,
      subsetPath,
      episodeIndex,
      featureKey ?? "",
      dimIndex,
    ],
    queryFn: ({ signal }) =>
      inspectEpisode({
        client,
        payload: {
          datasetId,
          linkName,
          path: subsetPath,
          episodeIndex,
          featureKey,
          dimIndex,
        },
        signal,
      }),
  });

  const data = query.data;
  const totalEpisodes = data?.total_episodes ?? 0;

  return (
    <section aria-label="LeRobot v3 Episode 同步查看器" className="episode-inspector">
      <Flex justify="space-between" align="center" gap="small" wrap>
        <Space wrap size="small">
          <Typography.Text strong>Episode 编号：</Typography.Text>
          <InputNumber
            aria-label="Episode 编号"
            size="small"
            min={0}
            max={totalEpisodes > 0 ? totalEpisodes - 1 : 10_000_000}
            value={episodeIndex}
            onChange={(value) => {
              if (typeof value === "number" && Number.isInteger(value) && value >= 0) {
                setEpisodeIndex(value);
              }
            }}
          />
          <Button
            size="small"
            disabled={episodeIndex <= 0}
            onClick={() => {
              setEpisodeIndex((prev) => Math.max(0, prev - 1));
            }}
          >
            上一集
          </Button>
          <Button
            size="small"
            disabled={totalEpisodes > 0 && episodeIndex + 1 >= totalEpisodes}
            onClick={() => {
              setEpisodeIndex((prev) => prev + 1);
            }}
          >
            下一集
          </Button>
          {data && (
            <>
              <Tag color="blue">LeRobot {data.codebase_version}</Tag>
              <Tag>{String(data.fps)} FPS</Tag>
              <Tag>{String(data.length)} 帧</Tag>
              <Tag>{data.duration_s.toFixed(2)} s</Tag>
              <Tag>共 {String(data.total_episodes)} 集</Tag>
            </>
          )}
        </Space>
        {onBrowseFiles && (
          <Button size="small" onClick={onBrowseFiles}>
            返回文件目录
          </Button>
        )}
      </Flex>

      {subsetPath && (
        <Typography.Text type="secondary" className="episode-subpath">
          当前子集目录：{subsetPath}
        </Typography.Text>
      )}

      {query.isFetching && !data && <p role="status">正在加载 Episode 元数据与轨迹曲线…</p>}

      {query.error && (
        <div className="episode-error-box">
          <DiagnosticCard failure={toFailureView(query.error)} />
          {onBrowseFiles && (
            <Alert
              type="info"
              showIcon
              title="若该数据集包含多个子集目录，可先在文件目录中进入具体的 LeRobot v3 子集目录再点击「Episode 同步查看」。"
              action={
                <Button size="small" onClick={onBrowseFiles}>
                  去选子集目录
                </Button>
              }
            />
          )}
        </div>
      )}

      {data && (
        <EpisodePlaybackSession
          key={`${datasetId}:${linkName}:${subsetPath}:${String(data.episode_index)}`}
          datasetId={datasetId}
          linkName={linkName}
          episode={data}
          onFeatureChange={(nextKey) => {
            setFeatureKey(nextKey);
            setDimIndex(0);
          }}
          onDimChange={setDimIndex}
        />
      )}
    </section>
  );
}

interface EpisodePlaybackSessionProps {
  readonly datasetId: string;
  readonly linkName: string;
  readonly episode: EpisodeInspectView;
  readonly onFeatureChange: (featureKey: string) => void;
  readonly onDimChange: (dimIndex: number) => void;
}

function resolveDualCameras(
  cameras: readonly EpisodeCameraView[],
  camAKey: string,
  camBKey: string,
): { cameraA: EpisodeCameraView | null; cameraB: EpisodeCameraView | null } {
  const cameraA = cameras.find((c) => c.key === camAKey) ?? cameras[0] ?? null;
  if (cameras.length <= 1) return { cameraA, cameraB: null };
  const cameraB =
    cameras.find((c) => c.key === camBKey && c.key !== cameraA?.key) ??
    cameras.find((c) => c.key !== cameraA?.key) ??
    null;
  return { cameraA, cameraB };
}

function seekVideoElement(
  el: HTMLVideoElement | null,
  cam: EpisodeCameraView | null,
  mode: "native" | "transcoded",
  relS: number,
): void {
  if (!el || !cam) return;
  const targetTime = mode === "native" ? cam.from_timestamp + relS : relS;
  if (Number.isFinite(targetTime)) {
    el.currentTime = Math.max(0, targetTime);
  }
}

function EpisodePlaybackSession({
  datasetId,
  linkName,
  episode,
  onFeatureChange,
  onDimChange,
}: EpisodePlaybackSessionProps): ReactElement {
  const cameras = episode.cameras;
  const [camAKey, setCamAKey] = useState<string>(() => cameras[0]?.key ?? "");
  const [camBKey, setCamBKey] = useState<string>(() => cameras[1]?.key ?? "");
  const [cursorS, setCursorS] = useState(0);
  const [playing, setPlaying] = useState(false);

  const videoARef = useRef<HTMLVideoElement | null>(null);
  const videoBRef = useRef<HTMLVideoElement | null>(null);
  const camAModeRef = useRef<"native" | "transcoded">("native");
  const camBModeRef = useRef<"native" | "transcoded">("native");

  const { cameraA, cameraB } = resolveDualCameras(cameras, camAKey, camBKey);

  const durationS = episode.duration_s;
  const stepS = episode.fps > 0 ? Math.max(0.01, Number((1 / episode.fps).toFixed(3))) : 0.05;

  const selectedFeatureMeta = episode.features.find((f) => f.key === episode.selected_feature);
  const dimOptions = useMemo(
    () => buildDimensionOptions(selectedFeatureMeta),
    [selectedFeatureMeta],
  );
  const curvePoints = episode.points;
  const nearestPoint = useMemo(
    () => findNearestPoint(curvePoints, cursorS),
    [curvePoints, cursorS],
  );

  function handleSeek(nextRelS: number): void {
    const clamped = Math.max(0, Math.min(durationS, nextRelS));
    setCursorS(clamped);
    seekVideoElement(videoARef.current, cameraA, camAModeRef.current, clamped);
    seekVideoElement(videoBRef.current, cameraB, camBModeRef.current, clamped);
  }

  function handleTogglePlay(): void {
    const nextPlaying = !playing;
    if (nextPlaying) {
      const startFrom = cursorS >= durationS - stepS ? 0 : cursorS;
      if (startFrom !== cursorS) {
        handleSeek(startFrom);
      }
      if (videoARef.current) void videoARef.current.play().catch(() => undefined);
      if (videoBRef.current) void videoBRef.current.play().catch(() => undefined);
      setPlaying(true);
    } else {
      videoARef.current?.pause();
      videoBRef.current?.pause();
      setPlaying(false);
    }
  }

  function handlePrimaryTimeUpdate(): void {
    const elA = videoARef.current;
    if (!elA || !cameraA) return;
    const relA =
      camAModeRef.current === "native" ? elA.currentTime - cameraA.from_timestamp : elA.currentTime;
    const clamped = Math.max(0, Math.min(durationS, relA));
    setCursorS(clamped);
    if (relA >= durationS && playing) {
      elA.pause();
      videoBRef.current?.pause();
      setPlaying(false);
      return;
    }
    const elB = videoBRef.current;
    if (elB && cameraB) {
      const relB =
        camBModeRef.current === "native"
          ? elB.currentTime - cameraB.from_timestamp
          : elB.currentTime;
      if (Math.abs(relB - clamped) > SYNC_DRIFT_TOLERANCE_S) {
        seekVideoElement(elB, cameraB, camBModeRef.current, clamped);
      }
    }
  }

  useEffect(() => {
    const elA = videoARef.current;
    const elB = videoBRef.current;
    return () => {
      elA?.pause();
      elB?.pause();
    };
  }, []);

  return (
    <div className="episode-session">
      {episode.task_text && (
        <Typography.Text className="episode-task-line">
          任务指令：{episode.task_text}
        </Typography.Text>
      )}

      {cameras.length > 0 ? (
        <div
          className={cameraB ? "episode-video-grid episode-video-grid-dual" : "episode-video-grid"}
        >
          {cameraA && (
            <EpisodeCameraCard
              label="相机 A"
              datasetId={datasetId}
              linkName={linkName}
              camera={cameraA}
              cameras={cameras}
              videoRef={videoARef}
              initialRelS={cursorS}
              onSelectCamera={setCamAKey}
              onModeChange={(mode) => {
                camAModeRef.current = mode;
              }}
              onTimeUpdate={handlePrimaryTimeUpdate}
            />
          )}
          {cameraB && (
            <EpisodeCameraCard
              label="相机 B"
              datasetId={datasetId}
              linkName={linkName}
              camera={cameraB}
              cameras={cameras}
              videoRef={videoBRef}
              initialRelS={cursorS}
              onSelectCamera={setCamBKey}
              onModeChange={(mode) => {
                camBModeRef.current = mode;
              }}
            />
          )}
        </div>
      ) : (
        <Alert type="info" showIcon title="该 episode 未声明视频相机列，仅展示数值轨迹曲线。" />
      )}

      <div className="episode-timeline-bar">
        <Flex align="center" gap="middle" wrap>
          <Button
            type="primary"
            size="small"
            disabled={cameras.length === 0 || durationS <= 0}
            onClick={handleTogglePlay}
          >
            {playing ? "暂停同步播放" : "同步播放"}
          </Button>
          <Typography.Text className="episode-mono">
            时间游标：{cursorS.toFixed(2)}s / {durationS.toFixed(2)}s
            {nearestPoint ? ` · 帧 #${String(nearestPoint.frame_index)}` : ""}
          </Typography.Text>
        </Flex>
        <Slider
          ariaLabelForHandle="Episode 同步时间游标"
          min={0}
          max={Math.max(stepS, durationS)}
          step={stepS}
          value={cursorS}
          disabled={durationS <= 0}
          onChange={handleSeek}
        />
      </div>

      <div className="episode-curve-card">
        <Flex justify="space-between" align="center" gap="small" wrap>
          <Space wrap size="small">
            <Typography.Text strong>状态 / 动作曲线：</Typography.Text>
            <Select<string>
              size="small"
              aria-label="选择轨迹特征"
              className="episode-feature-select"
              value={episode.selected_feature ?? undefined}
              options={episode.features.map((feat) => ({
                value: feat.key,
                label: `${feat.key} (${String(feat.dim_count)}D)`,
              }))}
              onChange={onFeatureChange}
            />
            <Select<number>
              size="small"
              aria-label="选择特征维度"
              className="episode-dim-select"
              value={episode.selected_dim}
              options={dimOptions}
              onChange={onDimChange}
            />
          </Space>
          <Space wrap size="small">
            <Tag className="episode-mono">当前值：{formatMetric(nearestPoint?.value)}</Tag>
            <Tag className="episode-mono">min：{formatMetric(episode.min_value)}</Tag>
            <Tag className="episode-mono">max：{formatMetric(episode.max_value)}</Tag>
            {episode.non_finite_count > 0 && (
              <Tag color="error">NaN/Inf：{String(episode.non_finite_count)} 帧</Tag>
            )}
          </Space>
        </Flex>

        <EpisodeCurveSvg
          points={curvePoints}
          durationS={durationS}
          cursorS={cursorS}
          minValue={episode.min_value ?? null}
          maxValue={episode.max_value ?? null}
          nearestPoint={nearestPoint}
          onSeek={handleSeek}
        />
      </div>
    </div>
  );
}

interface EpisodeCameraCardProps {
  readonly label: string;
  readonly datasetId: string;
  readonly linkName: string;
  readonly camera: EpisodeCameraView;
  readonly cameras: readonly EpisodeCameraView[];
  readonly videoRef: React.RefObject<HTMLVideoElement | null>;
  readonly initialRelS: number;
  readonly onSelectCamera: (key: string) => void;
  readonly onModeChange: (mode: "native" | "transcoded") => void;
  readonly onTimeUpdate?: () => void;
}

function EpisodeCameraCard({
  label,
  datasetId,
  linkName,
  camera,
  cameras,
  videoRef,
  initialRelS,
  onSelectCamera,
  onModeChange,
  onTimeUpdate,
}: EpisodeCameraCardProps): ReactElement {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const [nativeFailed, setNativeFailed] = useState(false);

  const location = useMemo(
    () => ({ datasetId, linkName, path: camera.video_path }),
    [datasetId, linkName, camera.video_path],
  );
  const infoQuery = useQuery({
    ...INSPECT_QUERY_OPTIONS,
    queryKey: ["datasets", identity.data?.account_id, "episode-video-info", location],
    queryFn: ({ signal }) => readVideoInfo({ client, payload: location, signal }),
  });

  const transcoded = nativeFailed || av1Unsupported(infoQuery.data?.codec);
  const clipDuration = Math.min(
    300,
    Math.max(1, Math.ceil(camera.to_timestamp - camera.from_timestamp + 1)),
  );
  const src = transcoded
    ? videoUrl({ ...location, startS: camera.from_timestamp, durationS: clipDuration })
    : fileUrl(location);

  useEffect(() => {
    onModeChange(transcoded ? "transcoded" : "native");
  }, [transcoded, onModeChange]);

  return (
    <div className="episode-camera-card">
      <Flex justify="space-between" align="center" gap="small" wrap>
        <Select<string>
          size="small"
          aria-label={`选择${label}`}
          className="episode-camera-select"
          value={camera.key}
          options={cameras.map((item) => ({ value: item.key, label: item.key }))}
          onChange={(nextKey) => {
            setNativeFailed(false);
            onSelectCamera(nextKey);
          }}
        />
        <Typography.Text type="secondary" className="episode-mono">
          {transcoded ? "转码片段" : "原片直播"} · {camera.from_timestamp.toFixed(2)}s–
          {camera.to_timestamp.toFixed(2)}s
        </Typography.Text>
      </Flex>
      <video
        ref={videoRef}
        key={src}
        aria-label={`${label}视频 ${camera.key}`}
        className="episode-video-el"
        src={src}
        muted
        playsInline
        preload="metadata"
        onLoadedMetadata={(event) => {
          const target = transcoded ? initialRelS : camera.from_timestamp + initialRelS;
          event.currentTarget.currentTime = Math.max(0, target);
        }}
        onTimeUpdate={onTimeUpdate}
        onError={() => {
          if (!transcoded) setNativeFailed(true);
        }}
      />
    </div>
  );
}

interface EpisodeCurveSvgProps {
  readonly points: readonly EpisodeCurvePoint[];
  readonly durationS: number;
  readonly cursorS: number;
  readonly minValue: number | null;
  readonly maxValue: number | null;
  readonly nearestPoint: EpisodeCurvePoint | null;
  readonly onSeek: (tS: number) => void;
}

function EpisodeCurveSvg({
  points,
  durationS,
  cursorS,
  minValue,
  maxValue,
  nearestPoint,
  onSeek,
}: EpisodeCurveSvgProps): ReactElement {
  const plotW = SVG_WIDTH - SVG_PAD_LEFT - SVG_PAD_RIGHT;
  const plotH = SVG_HEIGHT - SVG_PAD_TOP - SVG_PAD_BOTTOM;
  const safeDuration = durationS > 0 ? durationS : 1;

  const yMin = minValue ?? 0;
  const yMax = maxValue ?? 1;
  const rawSpan = yMax - yMin;
  const pad = rawSpan > 0 ? rawSpan * 0.08 : 1;
  const domainMin = yMin - pad;
  const domainMax = yMax + pad;
  const domainSpan = domainMax - domainMin || 1;

  const mapX = (tS: number): number =>
    SVG_PAD_LEFT + (Math.max(0, Math.min(safeDuration, tS)) / safeDuration) * plotW;
  const mapY = (val: number): number => SVG_PAD_TOP + (1 - (val - domainMin) / domainSpan) * plotH;

  // 在遇到 NaN/Inf（value === null）处自然断开折线，不伪造连线。
  const segments: string[] = [];
  let current: string[] = [];
  for (const pt of points) {
    if (pt.value === null) {
      if (current.length > 0) {
        segments.push(current.join(" "));
        current = [];
      }
      continue;
    }
    current.push(`${mapX(pt.t_s).toFixed(1)},${mapY(pt.value).toFixed(1)}`);
  }
  if (current.length > 0) segments.push(current.join(" "));

  const cursorX = mapX(cursorS);
  const dotY = nearestPoint && nearestPoint.value !== null ? mapY(nearestPoint.value) : null;

  function handleChartClick(event: MouseEvent<SVGSVGElement>): void {
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.width <= 0) return;
    const svgX = ((event.clientX - rect.left) / rect.width) * SVG_WIDTH;
    const ratio = Math.max(0, Math.min(1, (svgX - SVG_PAD_LEFT) / plotW));
    onSeek(ratio * safeDuration);
  }

  return (
    <svg
      role="img"
      aria-label="Episode 状态动作同步曲线（点击曲线可跳转时间游标）"
      viewBox={`0 0 ${String(SVG_WIDTH)} ${String(SVG_HEIGHT)}`}
      className="episode-curve-svg"
      onClick={handleChartClick}
    >
      <rect
        x={SVG_PAD_LEFT}
        y={SVG_PAD_TOP}
        width={plotW}
        height={plotH}
        className="episode-curve-bg"
      />
      <line
        x1={SVG_PAD_LEFT}
        y1={SVG_PAD_TOP + plotH / 2}
        x2={SVG_PAD_LEFT + plotW}
        y2={SVG_PAD_TOP + plotH / 2}
        className="episode-curve-grid"
      />
      <text
        x={SVG_PAD_LEFT - 6}
        y={SVG_PAD_TOP + 10}
        textAnchor="end"
        className="episode-curve-axis"
      >
        {formatMetric(yMax)}
      </text>
      <text
        x={SVG_PAD_LEFT - 6}
        y={SVG_PAD_TOP + plotH}
        textAnchor="end"
        className="episode-curve-axis"
      >
        {formatMetric(yMin)}
      </text>
      <text x={SVG_PAD_LEFT} y={SVG_HEIGHT - 6} textAnchor="start" className="episode-curve-axis">
        0.00s
      </text>
      <text
        x={SVG_PAD_LEFT + plotW}
        y={SVG_HEIGHT - 6}
        textAnchor="end"
        className="episode-curve-axis"
      >
        {durationS.toFixed(2)}s
      </text>
      {segments.map((pts, idx) => (
        <polyline key={idx} points={pts} className="episode-curve-line" />
      ))}
      <line
        x1={cursorX}
        y1={SVG_PAD_TOP}
        x2={cursorX}
        y2={SVG_PAD_TOP + plotH}
        className="episode-curve-cursor"
      />
      {dotY !== null && <circle cx={cursorX} cy={dotY} r={4} className="episode-curve-dot" />}
    </svg>
  );
}
