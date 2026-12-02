"""配置加载、CLI 参数覆盖与结构化事件输出（与 mcap2lerobot / agibot2lerobot-g2 规格一致）。"""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import sys
import time
import tomllib

TOOL_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MAIN_CONFIG = TOOL_ROOT / "configs" / "agibot_g2.toml"
DEFAULT_CLEANING_CONFIG = TOOL_ROOT / "configs" / "agibot_g2.cleaning.toml"


class ToolError(ValueError):
    """可预期的输入、配置或数据契约错误。"""


@dataclass(frozen=True)
class CleaningConfig:
    """双模型共识的三层漏斗清洗配置。"""

    robot_type: str
    fps: int
    trim_scope: str
    long_static_s: float
    min_delete_s: float
    buffer_frames: int
    min_episode_frames: int
    step_threshold: float
    window_frames: int
    window_span_threshold: float
    segment_span_threshold: float
    action_jump_threshold: float
    strict_base_observability: bool
    state_position_fields: tuple[str, ...]
    state_orientation_field: str
    action_position_fields: tuple[str, ...]
    action_velocity_field: str
    action_jump_field: str
    visual_enabled: bool
    sample_step_frames: int
    resize_width: int
    resize_height: int
    grid_rows: int
    grid_cols: int
    global_mean_threshold: float
    max_patch_threshold: float
    confirm_steps: int
    workspace_cameras: tuple[str, ...]
    all_cameras: tuple[str, ...]
    ignore_dual_frame_types: tuple[str, ...]
    rl_terminal_columns: tuple[str, ...]
    sha256: str

    @property
    def min_static_steps(self) -> int:
        return max(1, int(round(self.long_static_s * self.fps)))

    @property
    def min_delete_steps(self) -> int:
        return max(1, int(round(self.min_delete_s * self.fps)))


def load_cleaning_config(path: Path | None = None) -> CleaningConfig:
    """读取并校验 TOML 清洗规则文件。"""
    cfg_path = Path(path or DEFAULT_CLEANING_CONFIG).resolve()
    if not cfg_path.is_file():
        raise ToolError(f"找不到清洗配置文件：{cfg_path}")
    raw_bytes = cfg_path.read_bytes()
    data = tomllib.loads(raw_bytes.decode("utf-8"))
    if data.get("schema_version") not in (1, 2):
        raise ToolError(f"不支持的清洗配置 schema_version：{data.get('schema_version')}")

    trim = data.get("trim") or {}
    l1 = data.get("layer1_numeric") or {}
    l2 = data.get("layer2_visual") or {}
    prot = data.get("protection") or {}

    return CleaningConfig(
        robot_type=str(data.get("robot_type", "g2a")),
        fps=int(data.get("fps", 30)),
        trim_scope=str(trim.get("scope", "head-tail")),
        long_static_s=float(trim.get("long_static_s", 3.0)),
        min_delete_s=float(trim.get("min_delete_s", 3.0)),
        buffer_frames=int(trim.get("buffer_frames", 15)),
        min_episode_frames=int(trim.get("min_episode_frames", 30)),
        step_threshold=float(l1.get("step_threshold", 0.001)),
        window_frames=int(l1.get("window_frames", 30)),
        window_span_threshold=float(l1.get("window_span_threshold", 0.003)),
        segment_span_threshold=float(l1.get("segment_span_threshold", 0.005)),
        action_jump_threshold=float(l1.get("action_jump_threshold", 0.5)),
        strict_base_observability=bool(l1.get("strict_base_observability", True)),
        state_position_fields=tuple(
            l1.get(
                "state_position_fields",
                [
                    "state/left_effector/position",
                    "state/right_effector/position",
                    "state/joint/position",
                    "state/head/position",
                    "state/waist/position",
                    "state/robot/position",
                ],
            )
        ),
        state_orientation_field=str(l1.get("state_orientation_field", "state/robot/orientation")),
        action_position_fields=tuple(
            l1.get(
                "action_position_fields",
                [
                    "action/left_effector/position",
                    "action/right_effector/position",
                    "action/joint/position",
                    "action/head/position",
                    "action/waist/position",
                ],
            )
        ),
        action_velocity_field=str(l1.get("action_velocity_field", "action/robot/velocity")),
        action_jump_field=str(l1.get("action_jump_field", "action/joint/position")),
        visual_enabled=bool(l2.get("enabled", True)),
        sample_step_frames=int(l2.get("sample_step_frames", 3)),
        resize_width=int(l2.get("resize_width", 160)),
        resize_height=int(l2.get("resize_height", 96)),
        grid_rows=int(l2.get("grid_rows", 8)),
        grid_cols=int(l2.get("grid_cols", 8)),
        global_mean_threshold=float(l2.get("global_mean_threshold", 2.0)),
        max_patch_threshold=float(l2.get("max_patch_threshold", 6.0)),
        confirm_steps=int(l2.get("confirm_steps", 2)),
        workspace_cameras=tuple(
            l2.get(
                "workspace_cameras",
                [
                    "observation.images.top_head",
                    "observation.images.hand_left",
                    "observation.images.hand_right",
                ],
            )
        ),
        all_cameras=tuple(
            l2.get(
                "all_cameras",
                [
                    "observation.images.top_head",
                    "observation.images.hand_left",
                    "observation.images.hand_right",
                    "observation.images.head_left_fisheye",
                    "observation.images.head_right_fisheye",
                    "observation.images.head_back_fisheye",
                ],
            )
        ),
        ignore_dual_frame_types=tuple(prot.get("ignore_dual_frame_types", ["Task Frame"])),
        rl_terminal_columns=tuple(
            prot.get("rl_terminal_columns", ["done", "succeed", "truncated", "intervened"])
        ),
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


def apply_cli_overrides(cfg: CleaningConfig, args) -> CleaningConfig:
    """用命令行显式传入的选项覆盖 TOML 默认值。"""
    updates = {}
    if getattr(args, "trim_scope", None) is not None:
        updates["trim_scope"] = args.trim_scope
    if getattr(args, "long_static_s", None) is not None:
        updates["long_static_s"] = float(args.long_static_s)
    if getattr(args, "min_delete_s", None) is not None:
        updates["min_delete_s"] = float(args.min_delete_s)
    if getattr(args, "buffer_frames", None) is not None:
        updates["buffer_frames"] = int(args.buffer_frames)
    if getattr(args, "min_episode_frames", None) is not None:
        updates["min_episode_frames"] = int(args.min_episode_frames)
    if getattr(args, "step_threshold", None) is not None:
        updates["step_threshold"] = float(args.step_threshold)
    if getattr(args, "window_span_threshold", None) is not None:
        updates["window_span_threshold"] = float(args.window_span_threshold)
    if getattr(args, "segment_span_threshold", None) is not None:
        updates["segment_span_threshold"] = float(args.segment_span_threshold)
    if getattr(args, "visual_global_threshold", None) is not None:
        updates["global_mean_threshold"] = float(args.visual_global_threshold)
    if getattr(args, "visual_patch_threshold", None) is not None:
        updates["max_patch_threshold"] = float(args.visual_patch_threshold)
    if getattr(args, "visual_confirm_steps", None) is not None:
        updates["confirm_steps"] = int(args.visual_confirm_steps)
    if getattr(args, "no_visual", False):
        updates["visual_enabled"] = False
    if getattr(args, "allow_unobservable_base", False):
        updates["strict_base_observability"] = False
    return replace(cfg, **updates) if updates else cfg


class EventReporter:
    """与平台受管子进程兼容的 JSONL 事件与 stderr 日志报告器。"""

    def __init__(self, target: str | None = None):
        self.target = target

    def emit(self, event: str, **payload) -> None:
        if not self.target:
            return
        record = {"event": event, "time": round(time.time(), 3), **payload}
        line = json.dumps(record, ensure_ascii=False) + "\n"
        if self.target == "-":
            sys.stdout.write(line)
            sys.stdout.flush()
        elif self.target == "/dev/stderr":
            sys.stderr.write(line)
            sys.stderr.flush()
        else:
            with Path(self.target).open("a", encoding="utf-8") as stream:
                stream.write(line)

    def progress(self, stage: str, done: int, total: int) -> None:
        self.emit("progress", stage=stage, done=done, total=total)

    def log(self, message: str, **extra) -> None:
        print(message, file=sys.stderr, flush=True)
        self.emit("log", message=message, **extra)

    def result(self, command: str, ok: bool, exit_code: int, result: dict | None = None, error: str | None = None) -> None:
        payload = {"command": command, "ok": ok, "exit_code": exit_code}
        if result is not None:
            payload["result"] = result
        if error is not None:
            payload["error"] = error
        self.emit("result", **payload)
