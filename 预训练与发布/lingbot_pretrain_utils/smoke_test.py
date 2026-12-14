#!/usr/bin/env python3
"""Unified L4 real-pipeline verification & smoke-test kernel for LingBot-VLA 2.0.

Used by both `smoke-test` (all robot_configs in a manifest) and `verify-group`
(every dataset for a single robot_config).

Exercises the REAL lingbot-vla-v2 training pipeline end-to-end:
  1. Manifest audit: non-empty, absolute spaceless paths, valid `meta/info.json`.
  2. Full deduplicated task-text truncation audit across ALL subsets in the manifest
     (reading `meta/tasks.parquet` / `meta/tasks.jsonl`, applying the exact training
     chat template + tokenizer pre-truncation length check, reporting every truncated
     task and its subsets — even if only present in the final subset).
  3. Real `norm_stats` JSON audit (finite values; optional strict FP64 Popoviciu &
     constant-dim `std == 0.0` invariants).
  4. Real `VLADataset.__getitem__` (start / middle / tail anchor frames) ->
     `FeatureTransform.apply` -> `FeatureTransform.unapply` round-trip.
  5. Mandatory real `VLADataCollatorWithPacking` cross-robot / multi-sample batch check.
  6. Anti-false-green release gates (ON by default):
       - Empty manifest, empty `--robot-filter` match, 0 passed samples, skipped
         collator, or missing real tokenizer/processor ALL exit non-zero.
       - `--allow-dummy-tokenizer` is opt-in for offline unit tests only and explicitly
         marks `release_ready=false`.
"""

from __future__ import annotations

import argparse
import builtins
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
import errno
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any

import numpy as np
import pyarrow.parquet as pq
import torch
import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from compute_norm_stats import DEFAULT_REPO_ROOT, validate_norm_stats_dict  # noqa: E402

_NFS_RETRY_DELAYS = (0.0, 0.05, 0.2, 0.5, 1.0, 2.0)
_NFS_TRANSIENT = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR, errno.EPERM}


def _warm_nfs_dir(directory: Path) -> None:
    """Read-only READDIRPLUS refresh for UGREEN NAS NFSv3 cold-LOOKUP stale mode-0000 cache."""
    resolved = directory
    with suppress(OSError, RuntimeError):
        resolved = directory.resolve()
    with suppress(OSError):
        fd = os.open(resolved, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    with suppress(OSError), os.scandir(resolved) as it:
        for e in it:
            with suppress(OSError):
                e.stat(follow_symlinks=False)


@contextmanager
def _nfs_readonly_open_retry():
    """Retry read-only open/io.open on transient UGREEN NAS NFSv3 cold-LOOKUP EACCES/ESTALE."""
    orig_open = builtins.open
    orig_io_open = io.open

    def _make_wrapped(base_open):
        def _wrapped(file, mode="r", *args, **kwargs):
            if any(ch in mode for ch in ("w", "a", "x", "+")) or isinstance(file, int):
                return base_open(file, mode, *args, **kwargs)
            for attempt, delay in enumerate(_NFS_RETRY_DELAYS):
                if delay:
                    time.sleep(delay)
                try:
                    return base_open(file, mode, *args, **kwargs)
                except OSError as e:
                    if e.errno not in _NFS_TRANSIENT or attempt == len(_NFS_RETRY_DELAYS) - 1:
                        raise
                    p = Path(os.fsdecode(file))
                    with suppress(OSError, RuntimeError):
                        p = p.resolve()
                    _warm_nfs_dir(p.parent.parent)
                    _warm_nfs_dir(p.parent)

        return _wrapped

    builtins.open = _make_wrapped(orig_open)
    io.open = _make_wrapped(orig_io_open)
    try:
        yield
    finally:
        builtins.open = orig_open
        io.open = orig_io_open


def _dataset_num_episodes(ds_path: str) -> int:
    try:
        info = json.loads((Path(ds_path) / "meta/info.json").read_text(encoding="utf-8"))
        return int(info.get("total_episodes", 10**9))
    except Exception:
        return 10**9


def _warm_dataset_dirs(ds_path: Path) -> None:
    """Warm meta, data/chunk-*, and videos/*/chunk-* directories on NFSv3 before LeRobotDataset init."""
    real_ds = ds_path
    with suppress(OSError, RuntimeError):
        real_ds = ds_path.resolve()
    for rel in ["meta", "meta/episodes", "meta/episodes/chunk-000", "data", "data/chunk-000", "videos"]:
        p = real_ds / rel
        if p.is_dir():
            _warm_nfs_dir(p)
    for sub_root in (real_ds / "data", real_ds / "meta/episodes"):
        if sub_root.is_dir():
            with suppress(OSError), os.scandir(sub_root) as it:
                for ch in it:
                    if ch.is_dir():
                        _warm_nfs_dir(Path(ch.path))
    vdir = real_ds / "videos"
    if vdir.is_dir():
        with suppress(OSError), os.scandir(vdir) as it:
            for cam in it:
                if cam.is_dir():
                    _warm_nfs_dir(Path(cam.path))
                    with suppress(OSError), os.scandir(cam.path) as cit:
                        for ch in cit:
                            if ch.is_dir():
                                _warm_nfs_dir(Path(ch.path))


class _SmokeTokenizer:
    """Minimal byte-level fallback tokenizer for explicit `--allow-dummy-tokenizer` offline unit tests ONLY."""

    def apply_chat_template(self, messages, tokenize=False, add_generation_prompt=False):
        text = " ".join(str(m.get("content", "")) for m in messages)
        return f"<|im_start|>user\n{text}<|im_end|>\n"

    def __call__(
        self,
        prompts,
        padding="max_length",
        padding_side="right",
        max_length=72,
        truncation=True,
        return_tensors=None,
    ):
        single = isinstance(prompts, str)
        prompt_list = [prompts] if single else list(prompts)
        encoded = []
        for p in prompt_list:
            b = p.encode("utf-8", errors="ignore")
            if truncation and max_length is not None:
                b = b[:max_length]
            vals = [v + 1 for v in b] if b else [1]
            encoded.append(vals)

        if padding is False or padding == "do_not_pad":
            if return_tensors == "pt":
                max_len = max(len(v) for v in encoded)
                ids = torch.zeros((len(encoded), max_len), dtype=torch.long)
                masks = torch.zeros((len(encoded), max_len), dtype=torch.long)
                for i, vals in enumerate(encoded):
                    ids[i, : len(vals)] = torch.tensor(vals, dtype=torch.long)
                    masks[i, : len(vals)] = 1
                return {"input_ids": ids, "attention_mask": masks}
            if single:
                return {"input_ids": encoded[0], "attention_mask": [1] * len(encoded[0])}
            return {"input_ids": encoded, "attention_mask": [[1] * len(v) for v in encoded]}

        target_len = int(max_length) if max_length is not None else max(len(v) for v in encoded)
        ids = torch.zeros((len(encoded), target_len), dtype=torch.long)
        masks = torch.zeros((len(encoded), target_len), dtype=torch.long)
        for i, vals in enumerate(encoded):
            vals_cut = vals[:target_len]
            n = len(vals_cut)
            ids[i, :n] = torch.tensor(vals_cut, dtype=torch.long)
            masks[i, :n] = 1
        return {"input_ids": ids, "attention_mask": masks}


class _SmokeProcessor:
    """Dummy fallback processor (only permitted with explicit `--allow-dummy-tokenizer`)."""

    def __init__(self) -> None:
        self.image_processor = None
        self.tokenizer = _SmokeTokenizer()


class _TokenizerOnlyProcessor:
    """Wraps a REAL HuggingFace tokenizer with native Tensor image branch (`image_processor=None`)."""

    def __init__(self, tokenizer: Any) -> None:
        self.image_processor = None
        self.tokenizer = tokenizer


def resolve_processor(
    *,
    processor_path: str | None,
    tokenizer_path: str | None,
    train_config: dict[str, Any] | None,
    allow_dummy_tokenizer: bool,
    repo_root: str = DEFAULT_REPO_ROOT,
) -> tuple[Any, bool, str]:
    """Load real processor/tokenizer or fail unless `--allow-dummy-tokenizer` is explicitly set.

    Returns `(processor, is_real_tokenizer, description)`.
    """
    if repo_root and repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    if processor_path:
        pp = Path(processor_path)
        if not pp.exists():
            raise FileNotFoundError(f"--processor-path does not exist: {pp}")
        from lingbotvla.models import build_processor

        processor = build_processor(str(pp))
        if getattr(processor, "tokenizer", None) is None:
            raise ValueError(f"Loaded processor from {pp} does not expose a .tokenizer attribute")
        return processor, True, f"real_processor:{pp}"

    if tokenizer_path:
        tp = Path(tokenizer_path)
        if not tp.exists():
            raise FileNotFoundError(f"--tokenizer-path does not exist: {tp}")
        from transformers import AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained(
            str(tp),
            padding_side="right",
            local_files_only=True,
            trust_remote_code=True,
        )
        return _TokenizerOnlyProcessor(tokenizer), True, f"real_tokenizer:{tp}"

    cfg_tok = (train_config or {}).get("model", {}).get("tokenizer_path")
    if isinstance(cfg_tok, str) and cfg_tok.strip() and Path(cfg_tok).exists():
        from transformers import AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained(
            cfg_tok,
            padding_side="right",
            local_files_only=True,
            trust_remote_code=True,
        )
        return _TokenizerOnlyProcessor(tokenizer), True, f"train_config_tokenizer:{cfg_tok}"

    if allow_dummy_tokenizer:
        return _SmokeProcessor(), False, "dummy_smoke_processor"

    raise RuntimeError(
        "Release mode forbids dummy tokenizer fallback: provide --processor-path or --tokenizer-path "
        "(or set an existing model.tokenizer_path in pretrain.yaml). "
        "Pass --allow-dummy-tokenizer ONLY for offline non-release unit tests (marks release_ready=false)."
    )


def audit_norm_stats_json(norm_p: Path, *, strict_fp64_bounds: bool = False) -> dict[str, Any]:
    payload = json.loads(norm_p.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or "norm_stats" not in payload:
        raise ValueError(f"Invalid norm_stats JSON (missing 'norm_stats'): {norm_p}")
    ns = payload["norm_stats"]
    if strict_fp64_bounds:
        validate_norm_stats_dict(ns, popoviciu_tol=1e-12, source_label=str(norm_p))
    else:
        for k, v in ns.items():
            for stat_k, arr in v.items():
                a = np.asarray(arr, dtype=np.float64)
                if not np.isfinite(a).all():
                    raise ValueError(f"Non-finite in {norm_p}:{k}.{stat_k}")
            mn = np.asarray(v["min"], dtype=np.float64)
            mx = np.asarray(v["max"], dtype=np.float64)
            sd = np.asarray(v["std"], dtype=np.float64)
            if np.any(mn > mx):
                raise ValueError(f"min > max in {norm_p}:{k}")
            if np.any(sd < 0.0):
                raise ValueError(f"negative std in {norm_p}:{k}")
    return payload


def read_dataset_tasks(ds_path: Path) -> list[str]:
    """Read ALL task prompt strings from `meta/tasks.parquet` (v3) or `meta/tasks.jsonl` (v2)."""
    pq_path = ds_path / "meta/tasks.parquet"
    jsonl_path = ds_path / "meta/tasks.jsonl"

    tasks: list[str] = []
    if pq_path.is_file():
        with open(pq_path, "rb") as fp:
            tbl = pq.read_table(fp)
        col_names = list(tbl.column_names)
        if "task" in col_names:
            raw_vals = tbl["task"].to_pylist()
        elif "__index_level_0__" in col_names:
            raw_vals = tbl["__index_level_0__"].to_pylist()
        else:
            df = tbl.to_pandas()
            if df.index.name == "task" or (len(df.index) > 0 and isinstance(df.index[0], str)):
                raw_vals = list(df.index)
            else:
                raise ValueError(f"Could not locate task text column/index in {pq_path}: cols={col_names}")
        for val in raw_vals:
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"Empty or non-string task entry in {pq_path}: {val!r}")
            tasks.append(val)
    elif jsonl_path.is_file():
        for line_no, ln in enumerate(jsonl_path.read_text(encoding="utf-8").splitlines(), 1):
            ln = ln.strip()
            if not ln:
                continue
            obj = json.loads(ln)
            val = obj.get("task")
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"Empty or non-string task entry in {jsonl_path}:{line_no}: {val!r}")
            tasks.append(val)
    else:
        raise FileNotFoundError(f"Missing meta/tasks.parquet and meta/tasks.jsonl in {ds_path}")

    if not tasks:
        raise ValueError(f"Dataset has zero tasks in {ds_path}")
    return tasks


def _format_task_prompt(tokenizer: Any, task_text: str, *, use_qwen3_chat_template: bool) -> str:
    if use_qwen3_chat_template:
        return str(
            tokenizer.apply_chat_template(
                [{"role": "user", "content": task_text}],
                tokenize=False,
                add_generation_prompt=False,
            )
        )
    p = task_text if task_text.startswith("<bos>") else f"<bos>{task_text}"
    return p if p.endswith("\n") else f"{p}\n"


def _count_tokens_untruncated(tokenizer: Any, formatted_prompt: str) -> int:
    try:
        enc = tokenizer([formatted_prompt], padding=False, truncation=False)
        ids = enc["input_ids"]
        if isinstance(ids, torch.Tensor):
            return int(ids.shape[-1])
        return int(len(ids[0]))
    except TypeError:
        if hasattr(tokenizer, "encode"):
            return int(len(tokenizer.encode(formatted_prompt, truncation=False)))
        raise


def audit_deduplicated_tasks(
    entries: Sequence[tuple[str, str]],
    tokenizer: Any,
    tokenizer_max_length: int,
    *,
    use_qwen3_chat_template: bool = True,
) -> dict[str, Any]:
    """Scan ALL manifest subsets' tasks, deduplicate, and measure exact pre-truncation token counts."""
    task_to_subsets: dict[str, list[str]] = {}
    seen_ds: set[str] = set()
    ordered_ds: list[str] = []
    for _, ds_path in entries:
        if ds_path not in seen_ds:
            seen_ds.add(ds_path)
            ordered_ds.append(ds_path)

    for ds_path in ordered_ds:
        tasks = read_dataset_tasks(Path(ds_path))
        for t in tasks:
            subsets = task_to_subsets.setdefault(t, [])
            if not subsets or subsets[-1] != ds_path:
                subsets.append(ds_path)

    max_tok_len = 0
    truncated: list[dict[str, Any]] = []
    for task_text in sorted(task_to_subsets.keys()):
        formatted = _format_task_prompt(tokenizer, task_text, use_qwen3_chat_template=use_qwen3_chat_template)
        tok_len = _count_tokens_untruncated(tokenizer, formatted)
        if tok_len > max_tok_len:
            max_tok_len = tok_len
        if tok_len > tokenizer_max_length:
            truncated.append({
                "task": task_text,
                "token_length": tok_len,
                "excess_tokens": tok_len - tokenizer_max_length,
                "subsets": sorted(set(task_to_subsets[task_text])),
            })

    truncated.sort(key=lambda item: (-item["token_length"], item["task"]))
    return {
        "total_datasets_scanned": len(ordered_ds),
        "total_unique_tasks": len(task_to_subsets),
        "tokenizer_max_length": int(tokenizer_max_length),
        "max_token_length": int(max_tok_len),
        "truncated_count": len(truncated),
        "truncated_tasks": truncated,
    }


def _build_temp_config_with_norm_dir(ryaml: Path, norm_stats_dir: Path, tmp_dir: Path) -> Path:
    cfg = yaml.safe_load(ryaml.read_text(encoding="utf-8"))
    cfg["norm_stats"] = str(norm_stats_dir / f"{ryaml.stem}.json")
    out_yaml = tmp_dir / ryaml.name
    out_yaml.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return out_yaml


@contextmanager
def _ephemeral_hf_cache(base_cache_dir: str | None):
    """Redirect HF Datasets Arrow cache into an ephemeral per-case dir under TMPDIR and delete on exit."""
    import datasets.config as ds_cfg

    if base_cache_dir:
        base = Path(base_cache_dir)
    else:
        base = Path(tempfile.gettempdir()) / "lingbot_l4_hf_cache"
    base.mkdir(parents=True, exist_ok=True)
    case_dir = Path(tempfile.mkdtemp(prefix="case_", dir=str(base)))

    old_env = os.environ.get("HF_DATASETS_CACHE")
    old_cache = ds_cfg.HF_DATASETS_CACHE
    old_dl = ds_cfg.DOWNLOADED_DATASETS_PATH
    old_ex = ds_cfg.EXTRACTED_DATASETS_PATH
    os.environ["HF_DATASETS_CACHE"] = str(case_dir)
    ds_cfg.HF_DATASETS_CACHE = case_dir
    ds_cfg.DOWNLOADED_DATASETS_PATH = case_dir / "downloads"
    ds_cfg.EXTRACTED_DATASETS_PATH = case_dir / "extracted"
    try:
        yield case_dir
    finally:
        if old_env is None:
            os.environ.pop("HF_DATASETS_CACHE", None)
        else:
            os.environ["HF_DATASETS_CACHE"] = old_env
        ds_cfg.HF_DATASETS_CACHE = old_cache
        ds_cfg.DOWNLOADED_DATASETS_PATH = old_dl
        ds_cfg.EXTRACTED_DATASETS_PATH = old_ex
        shutil.rmtree(case_dir, ignore_errors=True)


def parse_txt_manifest_entries(manifest_path: Path) -> list[tuple[str, str]]:
    """Parse `<robot_name> <abs_path>` lines from a LingBot `.txt` manifest."""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest not found: {manifest_path}")
    parsed: list[tuple[str, str]] = []
    for line_no, raw_ln in enumerate(manifest_path.read_text(encoding="utf-8").splitlines(), 1):
        ln = raw_ln.strip()
        if not ln or ln.startswith("#"):
            continue
        parts = ln.split(" ")
        if len(parts) != 2:
            raise ValueError(f"Bad manifest line {manifest_path}:{line_no} (space in path?): {ln!r}")
        rname, ds_path = parts
        if not rname or not ds_path.startswith("/"):
            raise ValueError(
                f"Invalid manifest entry {manifest_path}:{line_no} (path must be absolute): {ln!r}"
            )
        parsed.append((rname, ds_path))
    return parsed


def _select_representative_cases(by_robot: dict[str, list[str]]) -> list[tuple[str, str]]:
    test_cases: list[tuple[str, str]] = []
    for rname, paths in by_robot.items():
        if rname == "galaxea_r1lite_15hz":
            f64 = [p for p in paths if "Arrange_Mineral_Water_Bottles_On_The_Desk_20250721_008" in p]
            boil = [p for p in paths if "Boil_The_Water_20250714_006" in p]
            chosen = list(dict.fromkeys([paths[0]] + boil + f64 + [paths[-1]]))
        elif rname in {"agibot_g2_stationary", "agibot_g2_mobile_world_model"}:
            wp = sorted((p for p in paths if p.endswith("_with_pose")), key=_dataset_num_episodes)
            np_ = sorted((p for p in paths if p.endswith("_no_pose")), key=_dataset_num_episodes)
            chosen = ([wp[0]] if wp else []) + ([np_[0]] if np_ else [])
            if not chosen:
                sp = sorted(paths, key=_dataset_num_episodes)
                chosen = [sp[0], sp[-1]] if len(sp) > 1 else sp
        elif rname == "agibot_g2_mobile_manip":
            demo = sorted((p for p in paths if p.endswith("_demo")), key=_dataset_num_episodes)
            pr = sorted((p for p in paths if p.endswith("_policy_rollout")), key=_dataset_num_episodes)
            chosen = ([demo[0]] if demo else [paths[0]]) + ([pr[0]] if pr else [paths[-1]])
        elif rname in {"agibot_alpha", "agibot_g2_mobile_scene", "agibot_g2_sim"}:
            sp = sorted(paths, key=_dataset_num_episodes)
            chosen = [sp[0], sp[1]] if len(sp) > 1 else sp
        elif len(paths) > 3:
            sp = sorted(paths, key=_dataset_num_episodes)
            chosen = [sp[0], sp[-1]]
        else:
            chosen = [paths[0]]
        for p in chosen:
            test_cases.append((rname, p))
    return test_cases


def run_l4_verification(
    entries: Sequence[tuple[str, str]],
    *,
    pretrain_root: Path,
    repo_root: str = DEFAULT_REPO_ROOT,
    robot_config_root: Path | None = None,
    train_config_path: Path | None = None,
    norm_stats_dir: Path | None = None,
    processor_path: str | None = None,
    tokenizer_path: str | None = None,
    allow_dummy_tokenizer: bool = False,
    cache_dir: str | None = None,
    require_real_json: bool = True,
    strict_fp64_bounds: bool = False,
    chunk_size: int = 50,
    sample_representative: bool = False,
    robot_filter: set[str] | None = None,
    use_qwen3_chat_template: bool = True,
    fail_on_truncated_tasks: bool = False,
    skip_collator: bool = False,
) -> dict[str, Any]:
    """Run the unified real LingBot-VLA 2.0 L4 training pipeline verification kernel."""
    if not entries:
        raise ValueError("Manifest contains 0 entries; refusing false-green pass.")

    if repo_root and repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    from lingbotvla.data.multimodal.data_collator import VLADataCollatorWithPacking
    from lingbotvla.data.vla_data.base_dataset import VLADataset
    from lingbotvla.data.vla_data.utils import FeatureTransform

    root = Path(pretrain_root)
    cfg_root = Path(robot_config_root) if robot_config_root is not None else (root / "robot_configs")
    tcfg_path = Path(train_config_path) if train_config_path is not None else (root / "train_configs/pretrain.yaml")
    if not tcfg_path.is_file():
        raise FileNotFoundError(f"Missing train_config YAML: {tcfg_path}")
    tcfg = yaml.safe_load(tcfg_path.read_text(encoding="utf-8"))

    # Filter entries by robot_filter BEFORE running checks — empty match MUST fail!
    filtered_entries: list[tuple[str, str]] = []
    for rname, ds_path in entries:
        if not ds_path.startswith("/") or any(ch.isspace() for ch in ds_path):
            raise ValueError(f"Invalid dataset path (must be absolute and spaceless): {ds_path!r}")
        if robot_filter is not None and rname not in robot_filter:
            continue
        filtered_entries.append((rname, ds_path))

    if not filtered_entries:
        raise ValueError(
            f"0 manifest entries matched robot_filter={sorted(robot_filter) if robot_filter is not None else None}; "
            "refusing false-green pass."
        )

    processor, is_real_tokenizer, proc_desc = resolve_processor(
        processor_path=processor_path,
        tokenizer_path=tokenizer_path,
        train_config=tcfg,
        allow_dummy_tokenizer=allow_dummy_tokenizer,
        repo_root=repo_root,
    )
    print(f"[PROCESSOR] {proc_desc} (real_tokenizer={is_real_tokenizer})", flush=True)

    dcfg = SimpleNamespace(
        joints=[str(x) for x in tcfg["data"]["joints"]],
        cameras=tcfg["data"]["cameras"],
        norm_type=[str(x) for x in tcfg["data"]["norm_type"]],
        use_future_image=True,
    )
    max_state_dim = int(tcfg["train"]["max_state_dim"])
    max_action_dim = int(tcfg["train"]["max_action_dim"])
    tok_max_len = int(tcfg["train"]["tokenizer_max_length"])
    mcfg = SimpleNamespace(
        max_state_dim=max_state_dim,
        max_action_dim=max_action_dim,
        tokenizer_max_length=tok_max_len,
        use_qwen3_chat_template=use_qwen3_chat_template,
        return_image_grid_thw=getattr(processor, "image_processor", None) is not None,
    )

    # 1. Parallel audit of every matched entry's meta/info.json
    def _check_info(item: tuple[str, str]) -> tuple[str, str, bool]:
        rname, ds_path = item
        info_p = Path(ds_path) / "meta/info.json"
        if not info_p.is_file():
            _warm_nfs_dir(info_p.parent)
        return (rname, ds_path, info_p.is_file())

    by_robot: dict[str, list[str]] = {}
    with ThreadPoolExecutor(max_workers=min(16, max(1, len(filtered_entries)))) as ex:
        for rname, ds_path, ok in ex.map(_check_info, filtered_entries):
            if not ok:
                raise FileNotFoundError(f"Missing meta/info.json: {ds_path}")
            by_robot.setdefault(rname, []).append(ds_path)
    print(
        f"[MANIFEST AUDIT OK] {len(by_robot)} robot_config(s) covering {len(filtered_entries)} valid dataset(s).",
        flush=True,
    )

    # 2. Full deduplicated task-text truncation audit across ALL matched subsets
    with _nfs_readonly_open_retry():
        task_report = audit_deduplicated_tasks(
            filtered_entries,
            processor.tokenizer,
            tok_max_len,
            use_qwen3_chat_template=use_qwen3_chat_template,
        )
    print(
        f"[TASK AUDIT] scanned_datasets={task_report['total_datasets_scanned']} "
        f"unique_tasks={task_report['total_unique_tasks']} "
        f"tokenizer_max_length={task_report['tokenizer_max_length']} "
        f"max_token_length={task_report['max_token_length']} "
        f"truncated_count={task_report['truncated_count']}",
        flush=True,
    )
    for tr_item in task_report["truncated_tasks"][:20]:
        print(
            f"  [TASK TRUNCATED] tokens={tr_item['token_length']}>{tok_max_len} "
            f"(+{tr_item['excess_tokens']}) subsets={tr_item['subsets']} task={tr_item['task']!r}",
            flush=True,
        )

    # 3. Select test cases
    with _nfs_readonly_open_retry():
        if sample_representative:
            test_cases = _select_representative_cases(by_robot)
        else:
            test_cases = list(filtered_entries)

    if not test_cases:
        raise ValueError("Selected 0 test cases; refusing false-green pass.")

    failures: list[dict[str, str]] = []
    collation_pool: list[tuple[str, dict[str, Any]]] = []
    passed_cases = 0
    passed_samples = 0

    with tempfile.TemporaryDirectory(prefix="lingbot_l4_cfg_", dir=tempfile.gettempdir()) as tmp_cfg_str:
        tmp_cfg_dir = Path(tmp_cfg_str)
        with _nfs_readonly_open_retry():
            for rname, ds_path in test_cases:
                orig_ryaml = cfg_root / f"{rname}.yaml"
                print(f"\n[L4 TEST] {rname} <- {ds_path}", flush=True)
                try:
                    if not orig_ryaml.is_file():
                        raise FileNotFoundError(f"Missing robot_config YAML: {orig_ryaml}")
                    rcfg = yaml.safe_load(orig_ryaml.read_text(encoding="utf-8"))
                    if norm_stats_dir is not None:
                        ryaml = _build_temp_config_with_norm_dir(orig_ryaml, Path(norm_stats_dir), tmp_cfg_dir)
                        cfg_root_for_ds = str(tmp_cfg_dir)
                        norm_p = Path(norm_stats_dir) / f"{rname}.json"
                    else:
                        ryaml = orig_ryaml
                        cfg_root_for_ds = str(cfg_root)
                        norm_p = Path(rcfg["norm_stats"])

                    expected_cams = len(rcfg.get("images", []))
                    with _ephemeral_hf_cache(cache_dir):
                        _warm_dataset_dirs(Path(ds_path))
                        if require_real_json and not norm_p.is_file():
                            raise FileNotFoundError(f"Missing real norm_stats JSON: {norm_p}")
                        if norm_p.is_file():
                            audit_norm_stats_json(norm_p, strict_fp64_bounds=strict_fp64_bounds)

                        # 3a) Raw norm path (return_item=True, no image decode)
                        ds_norm = VLADataset(
                            repo_id=ds_path,
                            data_name=rname,
                            dataset_config=dcfg,
                            robot_config_root=cfg_root_for_ds,
                            config=None,
                            processor=None,
                            chunk_size=chunk_size,
                            do_nomalize=False,
                            return_item=True,
                            disabled_image_features=True,
                            use_future_image=False,
                        )
                        item_raw = ds_norm[0]
                        for k in ds_norm.state_features + ds_norm.action_features:
                            assert torch.isfinite(item_raw[k]).all(), f"Non-finite raw sample value in {k}"
                        raw_task = item_raw.get("task")
                        assert isinstance(raw_task, str) and raw_task.strip(), f"Empty/invalid task={raw_task!r}"

                        # 3b) REAL training path via VLADataset.__getitem__ -> FeatureTransform.apply
                        ft = FeatureTransform(
                            str(ryaml),
                            dcfg,
                            mcfg,
                            processor=processor,
                            disabled_image_features=False,
                            do_nomalize=True,
                            chunk_size=chunk_size,
                            return_item_befor_padding=False,
                            use_depth_align=True,
                            use_future_image=True,
                        )
                        ds_tr = VLADataset(
                            repo_id=ds_path,
                            data_name=rname,
                            dataset_config=dcfg,
                            robot_config_root=cfg_root_for_ds,
                            config=mcfg,
                            processor=processor,
                            chunk_size=chunk_size,
                            do_nomalize=True,
                            return_item=False,
                            disabled_image_features=False,
                            feature_transform=ft,
                            use_depth_align=True,
                            use_future_image=True,
                        )
                        n_frames = len(ds_tr)
                        assert n_frames > 0, f"Dataset has 0 frames: {ds_path}"
                        probe_indices = sorted({0, n_frames // 2, max(0, n_frames - 1)})
                        first_sample = None
                        for idx_probe in probe_indices:
                            sample = None
                            for _attempt in range(3):
                                try:
                                    sample = ds_tr[idx_probe]
                                    break
                                except RuntimeError as _e:
                                    if "Permission denied" not in str(_e) or _attempt == 2:
                                        raise
                                    time.sleep(0.2 * (_attempt + 1))
                                    _warm_dataset_dirs(Path(ds_path))
                            assert sample is not None
                            assert sample["state"].shape == (max_state_dim,), f"state shape {sample['state'].shape}"
                            assert sample["actions"].shape == (chunk_size, max_action_dim), (
                                f"actions shape {sample['actions'].shape}"
                            )
                            assert sample["state"].dtype == torch.float32 and sample["actions"].dtype == torch.float32
                            assert torch.isfinite(sample["state"]).all() and torch.isfinite(sample["actions"]).all()
                            assert sample["img_masks"].shape == (len(dcfg.cameras),)
                            assert int(sample["img_masks"].sum()) == expected_cams, (
                                f"img_masks sum {int(sample['img_masks'].sum())} != expected_cams {expected_cams}"
                            )
                            assert sample["lang_tokens"].shape == (tok_max_len,)
                            assert sample["lang_masks"].shape == (tok_max_len,)
                            assert int(sample["lang_masks"].sum()) > 0
                            assert sample["action_is_pad"].shape == (chunk_size,)
                            assert sample["pil_images"].shape[0] == len(dcfg.cameras)
                            assert sample["future_pil_images"].shape[0] == len(dcfg.cameras)
                            for cam_i in range(len(dcfg.cameras)):
                                if bool(sample["img_masks"][cam_i]):
                                    assert int(sample["pil_images"][cam_i].max()) > 0, (
                                        f"Black current image on cam index {cam_i}"
                                    )
                                    assert int(sample["future_pil_images"][cam_i].max()) > 0, (
                                        f"Black future image on cam index {cam_i}"
                                    )
                            if first_sample is None:
                                first_sample = sample
                            passed_samples += 1

                        assert first_sample is not None
                        # 3c) Real FeatureTransform.unapply() round-trip
                        unapplied = ft.unapply({
                            "state": first_sample["state"].clone(),
                            "actions": first_sample["actions"].clone(),
                            "state_joint_mask": first_sample["state_joint_mask"].clone(),
                            "action_joint_mask": first_sample["action_joint_mask"].clone(),
                        })
                        for uk, uv in unapplied.items():
                            if isinstance(uv, torch.Tensor):
                                assert torch.isfinite(uv).all(), f"Non-finite unapplied value in {uk}"

                        if len(collation_pool) < 16 or expected_cams < len(dcfg.cameras) or any(
                            v.get("relative_type") in {"quaternion", "quaternion_world", "quaternion_local"}
                            for entry in rcfg.get("actions", [])
                            if isinstance(entry, dict)
                            for v in entry.values()
                            if isinstance(v, dict)
                        ):
                            collation_pool.append((rname, first_sample))

                        passed_cases += 1
                        print(
                            f"  [PASS real_pipeline] fps={ds_norm.dataset_meta.fps} eps={ds_norm.dataset.num_episodes} "
                            f"frames={n_frames} probes={probe_indices} "
                            f"state_mask={int(first_sample['state_joint_mask'].sum())} "
                            f"action_mask={int(first_sample['action_joint_mask'].sum())} "
                            f"cams={expected_cams}/{len(dcfg.cameras)}",
                            flush=True,
                        )
                        del ds_norm, ds_tr
                except Exception as e:
                    import traceback

                    traceback.print_exc()
                    failures.append({"robot_name": rname, "dataset_path": ds_path, "error": repr(e)})

    # 4. Mandatory real VLADataCollatorWithPacking check (Anti-false-green!)
    collator_executed = False
    collated_batch_size = 0
    if skip_collator:
        failures.append({
            "robot_name": "<collator>",
            "dataset_path": "",
            "error": "Collator execution was skipped; refusing false-green pass.",
        })
    elif passed_samples <= 0 or passed_cases <= 0 or not collation_pool:
        failures.append({
            "robot_name": "<collator>",
            "dataset_path": "",
            "error": f"0 samples available for collation (passed_cases={passed_cases}, passed_samples={passed_samples}).",
        })
    elif not failures:
        try:
            collator = VLADataCollatorWithPacking()
            batch_samples = [s for _, s in collation_pool]
            batch = collator(batch_samples)
            bs = len(batch_samples)
            assert bs > 0
            assert batch["state"].shape == (bs, max_state_dim), f"batch state {batch['state'].shape}"
            assert batch["actions"].shape == (bs, chunk_size, max_action_dim), (
                f"batch actions {batch['actions'].shape}"
            )
            assert batch["img_masks"].shape == (bs, len(dcfg.cameras)), f"batch img_masks {batch['img_masks'].shape}"
            assert batch["lang_tokens"].shape == (bs, tok_max_len)
            assert torch.isfinite(batch["state"]).all() and torch.isfinite(batch["actions"]).all()
            collator_executed = True
            collated_batch_size = bs
            print(
                f"\n[COLLATOR PASS] Collated {bs} sample(s): "
                f"state={tuple(batch['state'].shape)} actions={tuple(batch['actions'].shape)} "
                f"img_masks={tuple(batch['img_masks'].shape)} images={tuple(batch['images'].shape)}",
                flush=True,
            )
        except Exception as e:
            import traceback

            traceback.print_exc()
            failures.append({"robot_name": "<collator>", "dataset_path": "", "error": repr(e)})

    if fail_on_truncated_tasks and task_report["truncated_count"] > 0:
        failures.append({
            "robot_name": "<tasks>",
            "dataset_path": "",
            "error": f"{task_report['truncated_count']} unique task(s) exceed tokenizer_max_length={tok_max_len}",
        })

    ok = (len(failures) == 0) and (passed_cases > 0) and (passed_samples > 0) and collator_executed
    release_ready = bool(ok and is_real_tokenizer)

    report = {
        "ok": ok,
        "release_ready": release_ready,
        "real_tokenizer": is_real_tokenizer,
        "processor": proc_desc,
        "robot_config_count": len(by_robot),
        "manifest_entry_count": len(filtered_entries),
        "tested_cases": len(test_cases),
        "passed_cases": passed_cases,
        "passed_samples": passed_samples,
        "collator_executed": collator_executed,
        "collated_batch_size": collated_batch_size,
        "task_truncation_report": task_report,
        "failures": failures,
    }

    print("\n================ FINAL SUMMARY ================", flush=True)
    print(
        f"ok={str(ok).lower()} release_ready={str(release_ready).lower()} "
        f"real_tokenizer={str(is_real_tokenizer).lower()} "
        f"tested_cases={len(test_cases)} passed_cases={passed_cases} passed_samples={passed_samples} "
        f"collator_executed={str(collator_executed).lower()}({collated_batch_size}) "
        f"failures={len(failures)}",
        flush=True,
    )
    for f in failures:
        print("  FAIL:", f, flush=True)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="End-to-end L4 real training pipeline smoke test for LingBot-VLA 2.0."
    )
    parser.add_argument("--repo-root", default=DEFAULT_REPO_ROOT)
    parser.add_argument("--pretrain-root", default="/mnt/pretrain_datasets")
    parser.add_argument(
        "--manifest",
        default=None,
        help="Optional manifest path (default: <pretrain-root>/manifests/pretrain_all.txt)",
    )
    parser.add_argument("--robot-config-root", default=None, help="Optional robot_configs directory override")
    parser.add_argument("--train-config", default=None, help="Optional train_configs/pretrain.yaml override")
    parser.add_argument(
        "--norm-stats-dir",
        default=None,
        help="Optional override directory for norm_stats JSONs",
    )
    parser.add_argument("--processor-path", default=None, help="Local Qwen3-VL processor directory")
    parser.add_argument("--tokenizer-path", default=None, help="Local real HuggingFace tokenizer directory")
    parser.add_argument(
        "--allow-dummy-tokenizer",
        action="store_true",
        help="Allow fallback byte-level dummy tokenizer for offline unit tests (marks release_ready=false)",
    )
    parser.add_argument("--robot-filter", default=None, help="Comma-separated robot_config names to test")
    parser.add_argument("--all-datasets", action="store_true", help="Test every dataset in manifest (no representative sampling)")
    parser.add_argument(
        "--cache-dir",
        default=None,
        help="Base dir for ephemeral per-dataset HF Arrow cache (default: $TMPDIR/lingbot_l4_hf_cache, auto-cleaned)",
    )
    parser.add_argument("--chunk-size", type=int, default=50)
    parser.add_argument("--require-real-json", action="store_true", default=True)
    parser.add_argument(
        "--strict-fp64-bounds",
        action="store_true",
        help="Enforce strict std==0 on constant dims and std <= (max-min)/2 + 1e-12 on all norm_stats",
    )
    parser.add_argument(
        "--fail-on-truncated-tasks",
        action="store_true",
        help="Fail if any deduplicated task exceeds tokenizer_max_length",
    )
    parser.add_argument(
        "--skip-collator",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--report-json", type=Path, default=None, help="Optional path to save JSON verification report")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(args.pretrain_root)
    manifest_path = Path(args.manifest) if args.manifest else (root / "manifests/pretrain_all.txt")
    robot_filter = (
        {x.strip() for x in args.robot_filter.split(",") if x.strip()} if args.robot_filter is not None else None
    )
    if args.robot_filter is not None and not robot_filter:
        print("ERROR: --robot-filter was provided but empty; refusing false-green pass.", file=sys.stderr)
        return 1

    try:
        entries = parse_txt_manifest_entries(manifest_path)
        report = run_l4_verification(
            entries,
            pretrain_root=root,
            repo_root=args.repo_root,
            robot_config_root=Path(args.robot_config_root) if args.robot_config_root else None,
            train_config_path=Path(args.train_config) if args.train_config else None,
            norm_stats_dir=Path(args.norm_stats_dir) if args.norm_stats_dir else None,
            processor_path=args.processor_path,
            tokenizer_path=args.tokenizer_path,
            allow_dummy_tokenizer=bool(args.allow_dummy_tokenizer),
            cache_dir=args.cache_dir,
            require_real_json=bool(args.require_real_json),
            strict_fp64_bounds=bool(args.strict_fp64_bounds),
            chunk_size=args.chunk_size,
            sample_representative=not bool(args.all_datasets),
            robot_filter=robot_filter,
            fail_on_truncated_tasks=bool(args.fail_on_truncated_tasks),
            skip_collator=bool(args.skip_collator),
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        return 1

    if args.report_json is not None:
        args.report_json.parent.mkdir(parents=True, exist_ok=True)
        args.report_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
