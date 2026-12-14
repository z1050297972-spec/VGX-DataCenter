#!/usr/bin/env python3
"""Strict end-to-end LingBot-VLA 2.0 L4 verification for a single robot_config group.

Delegates directly to the unified real training pipeline kernel in `smoke_test.py`
(`VLADataset.__getitem__` -> `FeatureTransform.apply` & `unapply` ->
`VLADataCollatorWithPacking` + full deduplicated task truncation audit + anti-false-green
release gates), testing EVERY dataset matched for `--robot-name` in `--manifest`
(supports both LingBot `.txt` manifests and RDP 8601 `PassedManifestExport` `.json`).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from compute_norm_stats import DEFAULT_REPO_ROOT  # noqa: E402
from rdp_manifest import load_dataset_paths  # noqa: E402
from smoke_test import run_l4_verification  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Strict L4 LingBot-VLA 2.0 verifier for one robot_config group (unified real pipeline kernel)."
    )
    parser.add_argument("--robot-name", required=True)
    parser.add_argument(
        "--manifest",
        required=True,
        type=Path,
        help="LingBot .txt manifest OR RDP 8601 /models PassedManifestExport .json",
    )
    parser.add_argument("--dataset-id", action="append", default=[], help="Optional dataset_id filter for RDP JSON")
    parser.add_argument("--robot-type", action="append", default=[], help="Optional subset robot_type filter for RDP JSON")
    parser.add_argument("--robot-model", action="append", default=[], help="Optional dataset robot_model filter for RDP JSON")
    parser.add_argument("--pass-only", action="store_true", help="For RDP JSON, keep only verdict='pass' subsets")
    parser.add_argument("--only-ready", action="store_true", help="For RDP JSON, keep only pipeline_decision='ready' datasets")
    parser.add_argument("--exclude-stale", action="store_true", help="For RDP JSON, exclude freshness!='fresh' datasets")
    parser.add_argument("--fail-on-stale", action="store_true", help="For RDP JSON, abort if any matching dataset is not 'fresh'")
    parser.add_argument("--repo-root", default=DEFAULT_REPO_ROOT)
    parser.add_argument("--pretrain-root", default="/mnt/pretrain_datasets")
    parser.add_argument("--robot-config-root", default=None, help="Optional robot_configs directory override")
    parser.add_argument("--train-config", default=None, help="Optional train_configs/pretrain.yaml override")
    parser.add_argument("--norm-stats-dir", default=None, help="Optional override directory for norm_stats JSONs")
    parser.add_argument("--processor-path", default=None, help="Local Qwen3-VL processor directory")
    parser.add_argument("--tokenizer-path", default=None, help="Local real HuggingFace tokenizer directory")
    parser.add_argument(
        "--allow-dummy-tokenizer",
        action="store_true",
        help="Allow fallback byte-level dummy tokenizer for offline unit tests (marks release_ready=false)",
    )
    parser.add_argument(
        "--cache-dir",
        default=None,
        help="Base dir for ephemeral per-dataset HF Arrow cache (default: $TMPDIR/lingbot_l4_hf_cache, auto-cleaned)",
    )
    parser.add_argument("--chunk-size", type=int, default=50)
    parser.add_argument(
        "--strict-fp64-bounds",
        action="store_true",
        help="Enforce strict std==0 on constant dims and std <= (max-min)/2 + 1e-12 on norm_stats",
    )
    parser.add_argument(
        "--fail-on-truncated-tasks",
        action="store_true",
        help="Fail if any deduplicated task exceeds tokenizer_max_length",
    )
    parser.add_argument("--report-json", type=Path, default=None, help="Optional path to save JSON verification report")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    ds_ids = {x.strip() for x in args.dataset_id if x.strip()} or None
    rtypes = {x.strip() for x in args.robot_type if x.strip()} or None
    rmodels = {x.strip() for x in args.robot_model if x.strip()} or None

    try:
        ds_paths = load_dataset_paths(
            args.manifest,
            robot_name=args.robot_name,
            dataset_ids=ds_ids,
            include_warn=not args.pass_only,
            robot_types=rtypes,
            robot_models=rmodels,
            only_ready=args.only_ready,
            exclude_stale=args.exclude_stale,
            fail_on_stale=args.fail_on_stale,
        )
        if not ds_paths:
            raise ValueError(f"No datasets matched for robot_name={args.robot_name!r} in {args.manifest}")

        entries = [(args.robot_name, p) for p in ds_paths]
        report = run_l4_verification(
            entries,
            pretrain_root=Path(args.pretrain_root),
            repo_root=args.repo_root,
            robot_config_root=Path(args.robot_config_root) if args.robot_config_root else None,
            train_config_path=Path(args.train_config) if args.train_config else None,
            norm_stats_dir=Path(args.norm_stats_dir) if args.norm_stats_dir else None,
            processor_path=args.processor_path,
            tokenizer_path=args.tokenizer_path,
            allow_dummy_tokenizer=bool(args.allow_dummy_tokenizer),
            cache_dir=args.cache_dir,
            require_real_json=True,
            strict_fp64_bounds=bool(args.strict_fp64_bounds),
            chunk_size=args.chunk_size,
            sample_representative=False,
            fail_on_truncated_tasks=bool(args.fail_on_truncated_tasks),
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        return 1

    if args.report_json is not None:
        args.report_json.parent.mkdir(parents=True, exist_ok=True)
        args.report_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if report["ok"]:
        print(
            f"[ALL VERIFIED OK] robot_name={args.robot_name} ({len(ds_paths)} dataset(s)) "
            f"release_ready={str(report['release_ready']).lower()}",
            flush=True,
        )
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
