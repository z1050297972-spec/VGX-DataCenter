// 原文件查看器（M1.5-01）：自动选中首条有效链接，目录短缓存配合面包屑跳回祖先目录，右侧只读预览。
import { useRef, useState, type ReactElement } from "react";
import { useQuery } from "@tanstack/react-query";
import { Breadcrumb, Button, Flex, Select, Slider } from "antd";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import {
  listFiles,
  readFileText,
  fileUrl,
  probeFile,
  readVideoInfo,
  videoUrl,
  probeVideo,
  type FileItem,
  type FileLocation,
  type FilePage,
  type VideoInfo,
} from "../api/fileViewer";
import { DiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { formatDateTime } from "../time";
import { formatBytes } from "./formatBytes";
import { ParquetPreview } from "./ParquetPreview";
import { JsonViewer } from "./JsonViewer";
import { EpisodeInspector } from "./EpisodeInspector";
import "./fileViewer.css";

export interface FileViewerProps {
  /** 已知永久编号。 */ datasetId: string | null;
  /** 当前规范登记链接名，不是文件系统路径。 */ linkNames: string[];
  /** 可选初始视图模式：默认 files 目录预览，传 episode 直接进入 LeRobot v3 同步查看。 */
  initialMode?: "files" | "episode";
}

/** 目录列表保留 15 秒结果时效与 60 秒内存回收，消除点上一级或面包屑返回时的重复白屏转圈；手动刷新仍立即重取。 */
const DIRECTORY_STALE_TIME_MS = 15_000;
const DIRECTORY_GC_TIME_MS = 60_000;

const directoryOptions = {
  retry: false,
  staleTime: DIRECTORY_STALE_TIME_MS,
  gcTime: DIRECTORY_GC_TIME_MS,
  refetchOnWindowFocus: false,
  refetchOnReconnect: false,
} as const;

// 大文本与流媒体探针离开即释放，避免长期占用内存。
const fileOptions = {
  retry: false,
  staleTime: 0,
  gcTime: 0,
  refetchOnWindowFocus: false,
  refetchOnReconnect: false,
} as const;

/**
 * 在已登记链接目标内逐级浏览并预览文件；存在登记链接时默认选中第一条立即加载根目录。
 */
export function FileViewer(props: FileViewerProps & { datasetId: string }): ReactElement {
  const uniqueLinks = [...new Set(props.linkNames)];
  const [selectedLink, setSelectedLink] = useState<string>(() => uniqueLinks[0] ?? "");
  const linkName =
    selectedLink && uniqueLinks.includes(selectedLink) ? selectedLink : (uniqueLinks[0] ?? "");
  const [path, setPath] = useState("");
  const activePath = selectedLink === linkName ? path : "";
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<FileItem | null>(null);
  const [viewMode, setViewMode] = useState<"files" | "episode">(props.initialMode ?? "files");
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const location = { datasetId: props.datasetId, linkName, path: activePath };
  const query = useQuery({
    ...directoryOptions,
    enabled: !!linkName,
    queryKey: ["datasets", identity.data?.account_id, "files", location, offset],
    queryFn: ({ signal }) => listFiles({ client, payload: { ...location, offset }, signal }),
  });
  function go(next: string): void {
    setSelectedLink(linkName);
    setPath(next);
    setOffset(0);
    setSelected(null);
  }
  return (
    <section aria-label="原文件查看器" className="file-viewer">
      <div className="file-viewer-head">
        <p className="file-viewer-caption">数据盘原文件 · 只读</p>
        <Select
          virtual={false}
          aria-label="选择原文件链接"
          placeholder="请选择链接"
          value={linkName || undefined}
          className="file-viewer-select-full"
          options={uniqueLinks.map((name) => ({ value: name, label: name }))}
          onChange={(name: string) => {
            setSelectedLink(name);
            setPath("");
            setOffset(0);
            setSelected(null);
          }}
        />
      </div>
      {!uniqueLinks.length && <p>没有已登记链接，请重新扫描后查看。</p>}
      {linkName && (
        <>
          <Flex
            justify="space-between"
            align="center"
            gap="small"
            wrap
            className="file-viewer-toolbar"
          >
            <Flex align="center" gap="small" wrap className="file-viewer-breadcrumb">
              <span>当前位置：</span>
              <Breadcrumb
                aria-label="原文件路径导航"
                items={buildBreadcrumbItems(activePath, go)}
              />
            </Flex>
            <Flex gap="small">
              <Button
                aria-label="原文件上一级"
                disabled={!activePath}
                onClick={() => {
                  go(activePath.split("/").slice(0, -1).join("/"));
                }}
              >
                上一级
              </Button>
              <Button
                aria-label="刷新原文件目录"
                onClick={() => {
                  void query.refetch();
                }}
              >
                刷新
              </Button>
              <Button
                type={viewMode === "episode" ? "primary" : "default"}
                aria-label="Episode 同步回放"
                onClick={() => {
                  setViewMode((prev) => (prev === "episode" ? "files" : "episode"));
                }}
              >
                {viewMode === "episode" ? "返回文件预览" : "Episode 同步回放"}
              </Button>
            </Flex>
          </Flex>
          {viewMode === "episode" ? (
            <EpisodeInspector
              datasetId={props.datasetId}
              linkName={linkName}
              subsetPath={activePath}
              onBrowseFiles={() => {
                setViewMode("files");
              }}
            />
          ) : (
            <>
              {query.isFetching && !query.data && <p role="status">正在读取目录</p>}
              {query.error && <DiagnosticCard failure={toFailureView(query.error)} />}
              <div className="file-viewer-columns">
                <div className="file-viewer-directory" aria-label="原文件目录">
                  <Directory
                    page={query.data}
                    fetching={query.isFetching}
                    offset={offset}
                    onPage={setOffset}
                    onOpen={(item) => {
                      if (item.kind === "directory")
                        go([activePath, item.name].filter(Boolean).join("/"));
                      else setSelected(item);
                    }}
                  />
                </div>
                <div className="file-viewer-preview" aria-label="原文件预览">
                  {selected ? (
                    <Preview
                      key={`${linkName}/${activePath}/${selected.name}`}
                      location={{
                        ...location,
                        path: [activePath, selected.name].filter(Boolean).join("/"),
                      }}
                      name={selected.name}
                    />
                  ) : (
                    <p>选择文件以预览</p>
                  )}
                </div>
              </div>
            </>
          )}
        </>
      )}
    </section>
  );
}

function buildBreadcrumbItems(path: string, go: (next: string) => void) {
  const segments = path ? path.split("/") : [];
  const rootItem = !segments.length
    ? { key: "__root__", title: "根目录 /" }
    : {
        key: "__root__",
        title: (
          <Button
            type="link"
            size="small"
            className="file-viewer-crumb"
            onClick={() => {
              go("");
            }}
          >
            根目录 /
          </Button>
        ),
      };
  return [
    rootItem,
    ...segments.map((segment, index) => {
      const target = segments.slice(0, index + 1).join("/");
      if (index === segments.length - 1) return { key: target, title: segment };
      return {
        key: target,
        title: (
          <Button
            type="link"
            size="small"
            className="file-viewer-crumb"
            onClick={() => {
              go(target);
            }}
          >
            {segment}
          </Button>
        ),
      };
    }),
  ];
}

function Directory(props: {
  page: FilePage | undefined;
  fetching: boolean;
  offset: number;
  onPage: (offset: number) => void;
  onOpen: (item: FileItem) => void;
}): ReactElement {
  return (
    <>
      {props.page?.items.map((item) => (
        <FileRow key={item.name} item={item} onOpen={props.onOpen} />
      ))}
      {props.page && !props.page.items.length && <p>空目录</p>}
      <div className="file-viewer-pager">
        <Button
          aria-label="原文件上一页"
          disabled={!props.offset || props.fetching}
          onClick={() => {
            props.onPage(Math.max(0, props.offset - 100));
          }}
        >
          上一页
        </Button>
        <Button
          aria-label="原文件下一页"
          disabled={!props.page?.has_more || props.fetching}
          onClick={() => {
            props.onPage(props.offset + 100);
          }}
        >
          下一页
        </Button>
      </div>
    </>
  );
}

function fileKindLabel(kind: string): string {
  switch (kind) {
    case "directory":
      return "目录";
    case "file":
      return "文件";
    case "symlink":
      return "软链接";
    case "special":
      return "特殊文件";
    default:
      return kind;
  }
}

function FileRow({
  item,
  onOpen,
}: {
  item: FileItem;
  onOpen: (item: FileItem) => void;
}): ReactElement {
  return (
    <div className="file-viewer-row">
      <Button
        block
        disabled={item.kind === "special" || item.kind === "symlink"}
        title={item.name}
        aria-label={`${item.kind === "directory" ? "打开目录" : "预览文件"} ${item.name}`}
        onClick={() => {
          onOpen(item);
        }}
      >
        {item.kind === "directory" ? "📁 " : ""}
        {item.name}
      </Button>
      <small>
        {/* 目录的 stat.st_size 是文件系统 inode 元数据块字节而非内容总大小，仅对非目录项展示字节体积；软链接展示指向目标。 */}
        {item.kind === "directory"
          ? `目录 · ${formatDateTime(item.modified_at)}`
          : item.kind === "symlink"
            ? `软链接${item.symlink_target ? ` → ${item.symlink_target}` : ""} · ${formatDateTime(item.modified_at)}`
            : `${fileKindLabel(item.kind)} · ${formatBytes(item.size_bytes)} · ${formatDateTime(item.modified_at)}`}
      </small>
    </div>
  );
}

type PreviewKind = "json" | "text" | "video" | "image" | "parquet" | "other";
function previewKind(name: string): PreviewKind {
  if (/\.parquet$/i.test(name)) return "parquet";
  if (/\.(mp4|webm|mov|m4v|ogv)$/i.test(name)) return "video";
  if (/\.(png|jpe?g|gif|webp|bmp|avif)$/i.test(name)) return "image";
  if (/\.(json|jsonl)$/i.test(name)) return "json";
  if (/\.(txt|md|csv|tsv|log|yaml|yml|toml|xml|ini|cfg)$/i.test(name)) return "text";
  return "other";
}

function Preview({ location, name }: { location: FileLocation; name: string }): ReactElement {
  const kind = previewKind(name);
  const text = kind === "json" || kind === "text";
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const query = useQuery({
    ...fileOptions,
    enabled: text,
    queryKey: ["datasets", identity.data?.account_id, "file-text", location],
    queryFn: ({ signal }) => readFileText({ client, payload: location, signal }),
  });
  return (
    <>
      <p className="file-viewer-path" title={name}>
        {name}
      </p>
      {kind === "video" ? (
        <VideoPreview location={location} />
      ) : (
        <MediaPreview kind={kind} location={location} name={name} />
      )}
      {text && query.isPending && <p role="status">正在读取文件</p>}
      {query.error && <DiagnosticCard failure={toFailureView(query.error)} />}
      {query.data !== undefined && <TextContent kind={kind} name={name} content={query.data} />}
      {kind === "parquet" && <ParquetPreview location={location} />}
      {kind === "other" && <p>此格式不支持在线预览，请下载工具查看。</p>}
    </>
  );
}

function MediaPreview({
  kind,
  location,
  name,
}: {
  kind: PreviewKind;
  location: FileLocation;
  name: string;
}): ReactElement {
  const [failed, setFailed] = useState(false);
  const src = fileUrl(location);
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const diagnostic = useQuery({
    ...fileOptions,
    enabled: failed,
    queryKey: ["datasets", identity.data?.account_id, "file-media-error", location],
    queryFn: ({ signal }) => probeFile({ client, payload: location, signal }),
  });
  return (
    <>
      {failed && <DiagnosticCard failure={toFailureView(diagnostic.error)} />}
      {kind === "image" && (
        <img
          aria-label="原文件图片"
          alt={name}
          src={src}
          onError={() => {
            setFailed(true);
          }}
        />
      )}
    </>
  );
}

function VideoPreview({ location }: { location: FileLocation }): ReactElement {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const [nativeFailed, setNativeFailed] = useState(false);
  const [failedSource, setFailedSource] = useState("");
  const [startS, setStartS] = useState(0);
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const info = useQuery({
    ...fileOptions,
    queryKey: ["datasets", identity.data?.account_id, "video-info", location],
    queryFn: ({ signal }) => readVideoInfo({ client, payload: location, signal }),
  });
  // AV1的MIME探测只在已确认编码为av1后影响决策；其他编码继续先试原文件。
  const unsupported = av1Unsupported(info.data?.codec);
  const transcoded = nativeFailed || unsupported;
  const source = transcoded ? videoUrl({ ...location, startS }) : fileUrl(location);
  const diagnostic = useQuery({
    ...fileOptions,
    enabled: failedSource === source,
    queryKey: ["datasets", identity.data?.account_id, "video-error", source],
    queryFn: ({ signal }) => probeVideo({ client, payload: { ...location, startS }, signal }),
  });
  const durationS = info.data?.duration_s ?? 0;
  function seek(value: number): void {
    setStartS(value);
    // 原文件健康播放时直接复用后端 HTTP 206 Range 秒拖，仅转码态才按段重载转码流。
    if (!transcoded && videoRef.current) {
      videoRef.current.currentTime = value;
    }
  }
  return (
    <>
      <VideoStatus info={info.data} infoError={info.error} error={diagnostic.error} />
      <p>{transcoded ? "转码播放 · H.264 · 每段60秒" : "原文件播放"}</p>
      <video
        ref={videoRef}
        key={source}
        aria-label="原文件视频"
        src={source}
        controls
        preload="metadata"
        onError={() => {
          if (transcoded) setFailedSource(source);
          else setNativeFailed(true);
        }}
      />
      {durationS > 0 && <VideoControls durationS={durationS} startS={startS} onSeek={seek} />}
    </>
  );
}

function VideoControls({
  durationS,
  startS,
  onSeek,
}: {
  durationS: number;
  startS: number;
  onSeek: (value: number) => void;
}): ReactElement {
  const [sliderS, setSliderS] = useState<number | null>(null);
  return (
    <>
      <p>起点：{startS} 秒</p>
      <Slider
        ariaLabelForHandle="视频起点"
        min={0}
        max={Math.max(0, durationS - 0.1)}
        step={0.1}
        value={sliderS ?? startS}
        onChange={setSliderS}
        onChangeComplete={(value) => {
          setSliderS(null);
          onSeek(value);
        }}
      />
      <Button
        aria-label="视频上一段"
        disabled={startS === 0}
        onClick={() => {
          onSeek(Math.max(0, startS - 60));
        }}
      >
        上一段
      </Button>
      <Button
        aria-label="视频下一段"
        disabled={startS + 60 >= durationS}
        onClick={() => {
          onSeek(startS + 60);
        }}
      >
        下一段
      </Button>
    </>
  );
}

function av1Unsupported(codec: string | undefined): boolean {
  return (
    codec === "av1" &&
    !document.createElement("video").canPlayType('video/mp4; codecs="av01.0.05M.08"')
  );
}

function VideoStatus({
  info,
  infoError,
  error,
}: {
  info: VideoInfo | undefined;
  infoError: unknown;
  error: unknown;
}): ReactElement {
  return (
    <>
      {!!infoError && <DiagnosticCard failure={toFailureView(infoError)} />}
      {!!error && <DiagnosticCard failure={toFailureView(error)} />}
      {info && (
        <p>
          编码：{info.codec} · 总时长：{info.duration_s} 秒
        </p>
      )}
    </>
  );
}

function TextContent({
  kind,
  name,
  content,
}: {
  kind: PreviewKind;
  name: string;
  content: string;
}): ReactElement {
  const isJsonl = /\.jsonl$/i.test(name);
  return kind === "json" ? (
    <JsonViewer
      content={content}
      label="原文件 JSON"
      format
      {...(isJsonl ? { jsonl: true } : {})}
    />
  ) : (
    <pre className="file-viewer-text">{content}</pre>
  );
}
