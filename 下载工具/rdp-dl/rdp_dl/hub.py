"""Hugging Face / hf-mirror 仓库解析、树遍历、多布局 LeRobot 探测与精准文件过滤。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
from typing import Any, Literal
from urllib.parse import quote, urljoin, urlsplit

from rdp_dl.http_client import HttpClient, HttpStatusError

RepoType = Literal["dataset", "model"]
DEFAULT_ENDPOINT = os.environ.get("RDP_HF_ENDPOINT") or os.environ.get("HF_ENDPOINT") or "https://hf-mirror.com"
_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA64_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ParsedRepoRef:
    repo_type: RepoType
    repo_id: str
    url_revision: str | None = None
    url_subdir: str | None = None


@dataclass(frozen=True)
class RepoRevision:
    commit: str
    gated: bool | str
    private: bool
    disabled: bool


@dataclass(frozen=True)
class HubFile:
    path: str
    size_bytes: int
    blob_sha1: str
    lfs_sha256: str | None


@dataclass(frozen=True)
class LeRobotMetaSummary:
    meta_rel_path: str
    codebase_version: str
    robot_type: str | None
    episodes: int
    frames: int
    fps: float
    cameras: tuple[str, ...]


@dataclass(frozen=True)
class FilterSpec:
    subdirs: tuple[str, ...] = ()
    strip_subdir: bool = False
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    exclude_video: bool = False
    exclude_cameras: tuple[str, ...] = ()


def parse_repo_input(raw: str, explicit_type: RepoType | None = None) -> ParsedRepoRef:
    """支持直接传入 `org/repo` 或完整 Hugging Face / hf-mirror 仓库及子目录链接。"""
    text = raw.strip()
    if not text:
        raise ValueError("仓库地址不能为空")

    url_match = re.match(
        r"^(?:https?://)?(?:www\.)?(?:huggingface\.co|hf-mirror\.com)/([^?#]+)(?:[?#].*)?$",
        text,
        re.IGNORECASE,
    )
    inferred_type: RepoType | None = None
    url_rev: str | None = None
    url_sub: str | None = None

    if url_match:
        segs = [s for s in url_match.group(1).strip("/").split("/") if s]
        if len(segs) >= 3 and segs[0] in ("datasets", "models"):
            inferred_type = "dataset" if segs[0] == "datasets" else "model"
            org, name = segs[1], segs[2]
            rest = segs[3:]
        elif len(segs) >= 2 and segs[0] not in ("datasets", "models", "spaces"):
            inferred_type = "model"
            org, name = segs[0], segs[1]
            rest = segs[2:]
        else:
            raise ValueError(f"无法从链接解析仓库名: {raw!r}")
        if len(rest) >= 2 and rest[0] in ("tree", "resolve", "blob"):
            url_rev = rest[1]
            if len(rest) >= 3:
                url_sub = "/".join(rest[2:])
        repo_id = f"{org}/{name}"
    else:
        parts = text.strip("/").split("/")
        if len(parts) == 3 and parts[0] in ("datasets", "models"):
            inferred_type = "dataset" if parts[0] == "datasets" else "model"
            repo_id = f"{parts[1]}/{parts[2]}"
        elif len(parts) == 2:
            repo_id = f"{parts[0]}/{parts[1]}"
        else:
            raise ValueError(f"仓库名应为 org/repo 或完整 HF 链接，收到: {raw!r}")

    org, name = repo_id.split("/")
    if (
        org in (".", "..")
        or name in (".", "..")
        or _REPO_SEGMENT_RE.fullmatch(org) is None
        or _REPO_SEGMENT_RE.fullmatch(name) is None
    ):
        raise ValueError(f"仓库名包含非法字符: {repo_id!r}")

    final_type: RepoType = explicit_type or inferred_type or "dataset"
    return ParsedRepoRef(
        repo_type=final_type,
        repo_id=repo_id,
        url_revision=url_rev,
        url_subdir=url_sub,
    )


def resolve_token(token_file: str | None = None, *, no_token: bool = False) -> str | None:
    """按优先级查找 HF Token：--no-token 强制匿名 > 显式 --token-file（空文件如 /dev/null 绝不回退）> 环境变量 > 平台状态目录 > HF 缓存。"""
    if no_token:
        return None
    if token_file is not None:
        path = Path(token_file).expanduser()
        if not path.exists():
            raise FileNotFoundError(f"指定的 Token 文件不存在: {path}")
        val = path.read_text(encoding="utf-8").strip()
        return val or None
    env_tok = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    if env_tok and env_tok.strip():
        return env_tok.strip()
    home = Path.home()
    candidates = [
        home / ".local/share/rdp-8601/hf_token",
        home / ".local/share/rdp/hf_token",
        home / ".cache/huggingface/token",
    ]
    for path in candidates:
        try:
            if path.is_file():
                val = path.read_text(encoding="utf-8").strip()
                if val:
                    return val
        except OSError:
            continue
    return None


def resolve_revision(
    client: HttpClient,
    endpoint: str,
    repo_type: RepoType,
    repo_id: str,
    revision: str,
    *,
    token: str | None,
    allow_gated_without_token: bool = False,
) -> RepoRevision:
    """将分支/标签/提交解析为完整 40 位 SHA，并核对 gated/private/disabled 状态（公开仓默认匿名优先探测）。"""
    kind = "datasets" if repo_type == "dataset" else "models"
    url = f"{endpoint.rstrip('/')}/api/{kind}/{repo_id}/revision/{quote(revision, safe='')}"
    # 公开仓优先匿名探测，仅在 401/403/404 时携 Token 重试（兼容私有仓）
    resp = client.request_bytes("GET", url, token=None)
    if resp.status in (401, 403, 404) and token is not None:
        resp = client.request_bytes("GET", url, token=token)
    if resp.status == 401 or resp.status == 403:
        raise HttpStatusError(
            resp.status,
            resp.final_url,
            "仓库需要授权访问（gated/private），请通过 HF_TOKEN 或 --token-file 提供有效令牌",
        )
    if resp.status == 404:
        raise HttpStatusError(resp.status, resp.final_url, f"仓库或版本不存在: {repo_id}@{revision}")
    if resp.status != 200:
        raise HttpStatusError(resp.status, resp.final_url, "无法解析仓库版本")
    data = json.loads(resp.body.decode("utf-8"))
    sha = str(data.get("sha") or "")
    if not _SHA40_RE.fullmatch(sha):
        raise ValueError(f"上游返回了无效的 commit SHA: {sha!r}")
    gated = data.get("gated", False)
    private = bool(data.get("private", False))
    disabled = bool(data.get("disabled", False))
    if disabled:
        raise ValueError(f"仓库 {repo_id} 已被上游禁用")
    if gated and not token and not allow_gated_without_token:
        raise PermissionError(
            f"仓库 {repo_id} 为受限仓库 (gated={gated})，请先在 Hugging Face 申请权限并通过 HF_TOKEN 或 --token-file 提供令牌"
        )
    return RepoRevision(commit=sha, gated=gated, private=private, disabled=disabled)


def probe_gated_file_access(
    client: HttpClient,
    endpoint: str,
    repo_type: RepoType,
    repo_id: str,
    commit: str,
    files: tuple[HubFile, ...],
    *,
    token: str | None,
    gated: bool | str,
) -> dict[str, Any]:
    """对 gated != False 仓库发起单文件 HEAD 预检，提前暴露 401/403 未签署协议问题。"""
    if not files:
        return {"probe_file": None, "status": None, "ok": False, "hint": "仓库文件列表为空，无法执行授权预检"}
    # 优先选体积最小的数据/元信息文件
    probe_item = min(
        files,
        key=lambda f: (0 if f.path.endswith("meta/info.json") else 1, f.size_bytes, f.path),
    )
    if not token:
        return {
            "probe_file": probe_item.path,
            "status": 401,
            "ok": False,
            "hint": f"受限仓库 (gated={gated}) 未提供 HF Token，请先在 Hugging Face 网页签署协议并通过 HF_TOKEN 或 --token-file 提供令牌",
        }
    url = build_resolve_url(endpoint, repo_type, repo_id, commit, probe_item.path)
    try:
        resp, _, status, _ = client.open_follow_redirects("HEAD", url, token=token)
        resp.close()
    except Exception as exc:
        return {
            "probe_file": probe_item.path,
            "status": None,
            "ok": False,
            "hint": f"HEAD 授权预检失败: {exc}",
        }
    if status in (200, 206):
        return {
            "probe_file": probe_item.path,
            "status": status,
            "ok": True,
            "hint": f"授权有效 (HEAD {probe_item.path} -> HTTP {status})",
        }
    if status in (401, 403):
        return {
            "probe_file": probe_item.path,
            "status": status,
            "ok": False,
            "hint": f"受限仓库授权被拒 (HTTP {status})：请前往 Hugging Face 仓库页面同意/签署访问协议并确认 Token 权限",
        }
    return {
        "probe_file": probe_item.path,
        "status": status,
        "ok": False,
        "hint": f"HEAD 授权预检返回异常状态码 HTTP {status}",
    }


def _extract_next_link(headers: dict[str, str], current_url: str) -> str | None:
    link = next((v for k, v in headers.items() if k.lower() == "link"), "")
    if not link:
        return None
    matches = re.findall(r'<([^>]+)>\s*;\s*rel="?next"?(?:\s*[,;]|\s*$)', link, re.IGNORECASE)
    if not matches:
        return None
    return urljoin(current_url, matches[0])


def list_repo_files(
    client: HttpClient,
    endpoint: str,
    repo_type: RepoType,
    repo_id: str,
    commit: str,
    *,
    token: str | None,
    subdir_hint: str | None = None,
    subdirs: tuple[str, ...] = (),
) -> tuple[HubFile, ...]:
    """递归分页列出固定 commit 下的全部文件；支持按单个或多个 --subdir 并行缩小远端树遍历范围。"""
    clean_subs = sorted({s.strip("/") for s in subdirs if s.strip("/")})
    if len(clean_subs) >= 2:
        # 去掉被父目录已覆盖的冗余子路径
        pruned: list[str] = []
        for s in clean_subs:
            if not any(s.startswith(p + "/") for p in pruned):
                pruned.append(s)
        if len(pruned) >= 2:
            try:
                def _list_one(sub: str) -> tuple[HubFile, ...]:
                    return list_repo_files(
                        client, endpoint, repo_type, repo_id, commit, token=token, subdir_hint=sub
                    )

                with ThreadPoolExecutor(max_workers=min(6, len(pruned))) as pool:
                    chunks = list(pool.map(_list_one, pruned))
                merged: list[HubFile] = []
                seen_p: set[str] = set()
                for chunk in chunks:
                    for hf in chunk:
                        if hf.path not in seen_p:
                            seen_p.add(hf.path)
                            merged.append(hf)
                return tuple(merged)
            except HttpStatusError as exc:
                if exc.status != 404:
                    raise
        elif len(pruned) == 1:
            subdir_hint = pruned[0]

    kind = "datasets" if repo_type == "dataset" else "models"
    base_path = f"/api/{kind}/{repo_id}/tree/{commit}"
    if subdir_hint:
        clean_sub = subdir_hint.strip("/")
        base_path = f"{base_path}/{quote(clean_sub, safe='/')}"
    url: str | None = f"{endpoint.rstrip('/')}{base_path}?recursive=true&expand=false"
    seen: set[str] = set()
    files: list[HubFile] = []
    seen_paths: set[str] = set()
    while url is not None:
        if url in seen:
            break
        seen.add(url)
        resp = client.request_bytes("GET", url, token=token, retries=6)
        if resp.status != 200:
            raise HttpStatusError(resp.status, resp.final_url, "无法列出仓库文件树")
        entries = json.loads(resp.body.decode("utf-8"))
        if not isinstance(entries, list):
            raise ValueError("文件树响应不是列表")
        for item in entries:
            if not isinstance(item, dict) or item.get("type") != "file":
                continue
            path = item.get("path")
            size = item.get("size")
            oid = item.get("oid")
            if (
                not isinstance(path, str)
                or not isinstance(size, int)
                or isinstance(size, bool)
                or size < 0
                or not isinstance(oid, str)
                or not _SHA40_RE.fullmatch(oid)
            ):
                continue
            if path in seen_paths:
                continue
            seen_paths.add(path)
            lfs_sha256: str | None = None
            lfs = item.get("lfs")
            if isinstance(lfs, dict):
                l_oid = lfs.get("oid")
                if isinstance(l_oid, str) and _SHA64_RE.fullmatch(l_oid):
                    lfs_sha256 = l_oid
            files.append(HubFile(path=path, size_bytes=size, blob_sha1=oid, lfs_sha256=lfs_sha256))
        url = _extract_next_link(resp.headers, url)
    return tuple(files)


def build_resolve_url(endpoint: str, repo_type: RepoType, repo_id: str, commit: str, file_path: str) -> str:
    prefix = "datasets/" if repo_type == "dataset" else ""
    return f"{endpoint.rstrip('/')}/{prefix}{quote(repo_id, safe='/')}/resolve/{commit}/{quote(file_path, safe='/')}"


def _parse_lerobot_info(meta_rel_path: str, payload: dict[str, Any]) -> LeRobotMetaSummary | None:
    episodes = payload.get("total_episodes")
    frames = payload.get("total_frames")
    fps = payload.get("fps")
    version = payload.get("codebase_version")
    features = payload.get("features")
    robot_type = payload.get("robot_type")
    if (
        not isinstance(episodes, int)
        or not isinstance(frames, int)
        or not isinstance(fps, (int, float))
        or isinstance(fps, bool)
        or fps <= 0
        or not isinstance(version, str)
        or not isinstance(features, dict)
    ):
        return None
    cameras = tuple(
        k for k, v in features.items() if isinstance(k, str) and isinstance(v, dict) and v.get("dtype") == "video"
    )
    return LeRobotMetaSummary(
        meta_rel_path=meta_rel_path,
        codebase_version=version,
        robot_type=robot_type if isinstance(robot_type, str) else None,
        episodes=episodes,
        frames=frames,
        fps=float(fps),
        cameras=cameras,
    )


def detect_lerobot_metadata(
    client: HttpClient,
    endpoint: str,
    repo_type: RepoType,
    repo_id: str,
    commit: str,
    files: tuple[HubFile, ...],
    *,
    token: str | None,
    max_probe: int = 3,
) -> tuple[list[LeRobotMetaSummary], list[str]]:
    """探测根目录及子目录中的 LeRobot meta/info.json（绝不因缺失而阻断下载）。

    Returns:
        (已成功读取的 LeRobotMetaSummary 列表, 全部发现的 meta/info.json 相对路径列表)
    """
    if repo_type != "dataset":
        return [], []
    meta_paths = [
        f.path
        for f in files
        if f.path == "meta/info.json" or f.path.endswith("/meta/info.json")
    ]
    if not meta_paths:
        return [], []
    # 根目录优先
    meta_paths.sort(key=lambda p: (0 if p == "meta/info.json" else 1, p))
    summaries: list[LeRobotMetaSummary] = []
    for meta_path in meta_paths[:max_probe]:
        url = build_resolve_url(endpoint, repo_type, repo_id, commit, meta_path)
        try:
            resp = client.request_bytes("GET", url, token=token, max_bytes=4 * 1024 * 1024)
            if resp.status == 200:
                parsed = _parse_lerobot_info(meta_path, json.loads(resp.body.decode("utf-8")))
                if parsed is not None:
                    summaries.append(parsed)
        except Exception:
            continue
    return summaries, meta_paths


def _is_video_path(path: str) -> bool:
    parts = path.split("/")
    return "videos" in parts[:-1]


def _is_excluded_camera(path: str, excluded_cameras: frozenset[str]) -> bool:
    if not excluded_cameras:
        return False
    parts = path.split("/")
    try:
        v_idx = parts.index("videos")
    except ValueError:
        return False
    rest = parts[v_idx + 1 :]
    if len(rest) < 2:
        return False
    # 兼容 v3.0 (videos/<cam>/...) 与 v2.0/v2.1 (videos/chunk-XXX/<cam>/...)
    return rest[0] in excluded_cameras or (
        len(rest) >= 3 and rest[0].startswith("chunk-") and rest[1] in excluded_cameras
    )


def filter_files(files: tuple[HubFile, ...], spec: FilterSpec) -> tuple[HubFile, ...]:
    """按子目录、include/exclude glob、跳过视频与跳过相机筛选文件列表。"""
    clean_subdirs = tuple(s.strip("/") for s in spec.subdirs if s.strip("/"))
    includes = tuple(p + "*" if p.endswith("/") else p for p in spec.include if p)
    excludes = tuple(p + "*" if p.endswith("/") else p for p in spec.exclude if p)
    excluded_cams = frozenset(c.strip() for c in spec.exclude_cameras if c.strip())

    result: list[HubFile] = []
    for item in files:
        p = item.path
        if clean_subdirs:
            if not any(p == sub or p.startswith(sub + "/") for sub in clean_subdirs):
                continue
        if includes and not any(fnmatchcase(p, pat) for pat in includes):
            continue
        if excludes and any(fnmatchcase(p, pat) for pat in excludes):
            continue
        if spec.exclude_video and _is_video_path(p):
            continue
        if _is_excluded_camera(p, excluded_cams):
            continue
        result.append(item)
    return tuple(result)


def local_rel_path(remote_path: str, spec: FilterSpec) -> str:
    """若启用 --strip-subdir 且仅选定单个子目录，则剥离顶层子目录前缀直接落盘。"""
    clean_subdirs = tuple(s.strip("/") for s in spec.subdirs if s.strip("/"))
    if spec.strip_subdir and len(clean_subdirs) == 1:
        prefix = clean_subdirs[0] + "/"
        if remote_path.startswith(prefix):
            return remote_path[len(prefix) :]
    return remote_path
