"""只解释真实 verify 报告，不重做三层判定。以源集表、规则与精确保留索引核对其输出。"""

import hashlib
import io
import json
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from PIL import Image

from rdp.infra.diagnostics import Diagnostic, DiagnosticLevel
from rdp.jobs.agibot_g2._io import diagnostic, metadata, reader
from rdp.jobs.agibot_g2._runtime import raw
from rdp.jobs.agibot_g2.evidence import ToolIdentity
from rdp.jobs.agibot_g2.report import EpisodePlan, Interval
from rdp.jobs.conversion.check_models import LeRobotInfo

# 原工具六路 x 至多五列，每格 192x120，正常 PNG 远小于 4 MiB。
PNG_LIMIT = 4 * 1024 * 1024
# 整份冻结报告内联保存的复核图总字节上限；超过后记录警告但不阻断裁剪计划。
IMAGE_BUDGET_BYTES = 64 * 1024 * 1024


def comparison_plan(episode: EpisodePlan) -> dict[str, object]:
    """将连续原帧压为半开区间，长视频不因逐帧 JSON 膨胀而超出沙箱请求预算。"""
    kept = episode.kept or ()
    ranges: list[tuple[int, int]] = []
    for frame in kept:
        if ranges and ranges[-1][1] == frame:
            ranges[-1] = (ranges[-1][0], frame + 1)
        else:
            ranges.append((frame, frame + 1))
    return {"source_episode": episode.source_episode, "before": episode.before, "ranges": ranges}


def warning(text: str) -> Diagnostic:
    """缺图不冒称已复核；严重程度不改变原工具的裁剪决策。"""
    return diagnostic(text).model_copy(update={"level": DiagnosticLevel.WARNING})


def picture(path: Path, cols: int) -> bytes:
    """对照登记工具的拼图几何与背景辨认缺行、空格和损坏 PNG。"""
    content = raw(path, PNG_LIMIT)
    with Image.open(io.BytesIO(content), formats=["PNG"]) as img:
        if img.size != (193 + cols * 192 + (cols - 1) * 6, 830) or img.mode != "RGB":
            raise ValueError("缺少六路相机或拼图尺寸不符")
        img.load()
        for row in range(6):
            for col in range(cols):
                x, y = 179 + 198 * col, 66 + 126 * row
                # 剔除边框与叠加的差异标签；整格只有工具背景不能证明帧可解码。
                if img.crop((x + 1, y + 1, x + 191, y + 100)).getcolors(1) == [
                    (190 * 99, (20, 22, 27))
                ]:
                    raise ValueError("有相机采样帧未成功解码")
    return content


@dataclass
class Native:
    """单子集原生证据，不在不同子集之间复用同名拼图。

    Attributes:
        root: 实际只读输入。
        folder: 子集独占的报告与图目录。
        tool: 登记版本和配置。
        images: 本份报告截至当前的已验证副本。
        image_digests: 仅复验时使用，按插入顺序记录复核图 (字节数, sha256) 以免常驻原图。
        prefetched: 仅复验时使用，并发预校验阶段缓存的拼图 (字节数, sha256) 或失败原因。
        collect_prefetched: 为真时只收集拼图预校验结果、不淘汰超预算图，供主线程按序重放。
        allowed_sheets: 仅单任务范围复验时传入已冻结的复核图键集合，精确复现全局 64 MiB 预算边界。
    """

    root: Path
    folder: Path
    tool: ToolIdentity
    images: dict[str, bytes]
    image_digests: dict[str, tuple[int, str]] | None = None
    prefetched: dict[Path, tuple[int, str] | str] | None = None
    collect_prefetched: bool = False
    allowed_sheets: frozenset[str] | None = None

    def _load_digest(self, png: Path, cols: int) -> tuple[int, str]:
        """复用并发预校验结果或当场校验 PNG，仅保留字节数与 SHA-256 摘要。"""
        if self.prefetched is not None and png in self.prefetched:
            cached = self.prefetched[png]
            if isinstance(cached, str):
                raise ValueError(cached)
            return cached
        try:
            content = picture(png, cols)
        except (OSError, ValueError) as error:
            if self.prefetched is not None and self.collect_prefetched:
                self.prefetched[png] = str(error)
            raise
        result = (len(content), hashlib.sha256(content).hexdigest())
        if self.prefetched is not None and self.collect_prefetched:
            self.prefetched[png] = result
        return result

    def interval(
        self,
        ep: dict[str, Any],
        bounds: tuple[int, int],
        kind: tuple[Literal["cut", "report_only"], str],
        fps: float,
    ) -> Interval:
        """原闭区间绑定当前子集的 PNG，缺图时保存明确原因。"""
        a, b = bounds
        action, reason = kind
        tag = {
            "delete_ranges": "delete",
            "slow_drift_candidate": "drift",
            "unobservable_base_candidate": "unobs",
        }.get(reason)
        png = (
            self.folder
            / "sheets"
            / f"{self.root.parent.name}_ep{ep['episode_index']:06d}_{tag}_{a}_{b}.png"
        )
        errors: tuple[Diagnostic, ...] = ()
        sheet = None
        try:
            if str(png) not in ep["contact_sheets"]:
                raise ValueError("原工具未为此区间生成复核图")
            sheet = hashlib.sha256(str(png).encode()).hexdigest()
            if self.image_digests is not None:
                size, digest = self._load_digest(png, min(5, b - a + 1))
                if not self.collect_prefetched:
                    if self.allowed_sheets is not None:
                        if sheet not in self.allowed_sheets:
                            raise ValueError("报告图片超过 64 MiB 预算")
                    elif (
                        sum(sz for sz, _ in self.image_digests.values()) + size > IMAGE_BUDGET_BYTES
                    ):
                        raise ValueError("报告图片超过 64 MiB 预算")
                    self.image_digests[sheet] = (size, digest)
            else:
                content = picture(png, min(5, b - a + 1))
                if sum(map(len, self.images.values())) + len(content) > IMAGE_BUDGET_BYTES:
                    raise ValueError("报告图片超过 64 MiB 预算")
                self.images[sheet] = content
        except (OSError, ValueError) as error:
            sheet = None
            errors = (warning(str(error)),)
        return Interval(
            action=action,
            reason=reason,
            first=a,
            last=b,
            source_seconds=(a / fps, b / fps),
            sheet_id=sheet,
            diagnostics=errors,
        )

    def episode(
        self, ep: dict[str, Any], idx: int, length: int, fps: float, *, manual: bool = False
    ) -> EpisodePlan:
        """只从 delete_ranges 构造保留索引；其余全部作为报告项。"""
        if ep["episode_index"] != idx or ep["frames"] != length or not 0 < length <= 10_000_000:
            raise ValueError("原集身份或帧数不符")
        kept = list(range(length))
        last = -1
        intervals: list[Interval] = []
        for bounds in ep["delete_ranges"]:
            a, b = _bounds(bounds, length)
            if a <= last or (not manual and a != 0 and b != length - 1):
                raise ValueError("首尾规则不符或删除区间重叠")
            kept[a : b + 1] = [-1] * (b - a + 1)
            last = b
            intervals.append(self.interval(ep, (a, b), ("cut", "delete_ranges"), fps))
        errors: list[Diagnostic] = []
        for issue in ep["issues"]:
            bounds = issue.get("range_frames", issue.get("numeric_range_frames"))
            if bounds is not None:
                intervals.append(
                    self.interval(ep, _bounds(bounds, length), ("report_only", issue["check"]), fps)
                )
            else:
                errors.append(warning(json.dumps(issue, ensure_ascii=False)))
        if manual:
            # 已取消的原生裁切仍作为仅报告证据；新增区间不能借用其他端点的拼图。
            cuts = {tuple(bounds) for bounds in ep["delete_ranges"]}
            for bounds in ep["original_delete_ranges"]:
                pair = _bounds(bounds, length)
                if pair not in cuts:
                    intervals.append(self.interval(ep, pair, ("report_only", "delete_ranges"), fps))
            # 将仅报告区间提升为裁剪时保留同端点证据，避免同区间出现两种动作。
            originals = {(v.first, v.last): v for v in intervals if v.action == "report_only"}
            intervals = [
                originals[(v.first, v.last)].model_copy(update={"action": "cut"})
                if v.action == "cut" and v.sheet_id is None and (v.first, v.last) in originals
                else v
                for v in intervals
                if v.action == "cut" or (v.first, v.last) not in cuts
            ]
        saved = tuple(i for i in kept if i >= 0)
        if (
            not saved
            or ep["remaining_frames"] != len(saved)
            or ep["deleted_frames"] != length - len(saved)
        ):
            raise ValueError("报告裁后计数不符")
        return EpisodePlan(
            source_episode=idx,
            status=ep["status"],
            before=length,
            after=len(saved),
            kept=saved,
            intervals=tuple(intervals),
            diagnostics=tuple(errors),
        )

    def read(self, path: Path | None = None, *, manual: bool = False) -> tuple[EpisodePlan, ...]:
        """报告顶层、子集与原集逐层一一对应，包括规则正文摘要和最短帧约束。"""
        report = json.loads(raw(path or self.folder / "verify.json", 64 * 1024 * 1024))
        trim = tomllib.loads(self.tool.rules.decode())["trim"]
        if (
            report["schema_version"],
            report["tool_version"],
            report["config_sha256"],
            report["trim_scope"],
        ) != (2, self.tool.version, self.tool.rules_sha256, "head-tail") or any(
            report[k] != trim[k] for k in ("min_delete_s", "buffer_frames", "long_static_s")
        ):
            raise ValueError("原生报告版本、范围或规则身份不符")
        (sub,) = report["subsets"]
        info = LeRobotInfo.model_validate(metadata(self.root / "meta/info.json"))
        if (
            sub["subset_root"],
            sub["status"],
            sub["codebase_version"],
            sub["total_episodes"],
            sub["total_frames"],
        ) != (str(self.root), "ok", "v2.1", info.total_episodes, info.total_frames):
            raise ValueError("原生子集身份不符")
        with reader(self.root / "meta/episodes.jsonl") as stream:
            rows = [json.loads(line) for line in stream if line.strip()]
        if len(rows) != info.total_episodes or [r["episode_index"] for r in rows] != list(
            range(len(rows))
        ):
            raise ValueError("原始集集合不完整")
        plans = tuple(
            self.episode(
                ep, i, row["length"], info.fps, manual=manual and ep.get("manual_edits") is True
            )
            for i, (ep, row) in enumerate(zip(sub["episodes"], rows, strict=True))
        )
        if any(p.after != p.before and (p.after or 0) < trim["min_episode_frames"] for p in plans):
            raise ValueError("裁剪低于规则最少保留帧")
        return plans


def _bounds(pair: tuple[int, int], length: int) -> tuple[int, int]:
    """整数闭区间端点不允许布尔、负数或长度外值。"""
    a, b = pair
    if type(a) is not int or type(b) is not int or not 0 <= a <= b < length:
        raise ValueError("区间不属于原集")
    return a, b
