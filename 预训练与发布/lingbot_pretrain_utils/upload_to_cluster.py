#!/usr/bin/env python3
"""Parallel resumable SSH/rsync uploader for /mnt/pretrain_datasets.

Supports splitting the 503 subsets cleanly across TWO machines in parallel:
  1. Local machine (--part local): uploads tiny configs/manifests + 246 local datasets (/mnt/dataset1, /mnt/dataset2)
  2. NAS directly (--part nas):    uploads 257 NAS datasets directly from /volume1/rdp-dataset (avoids Wi-Fi round-trip!)
  3. Or everything from local (--part all): includes NFSv3 cold-cache warm-up retries.

When run under /mnt/pretrain_datasets (where datasets/ exists), the script also cross-checks
against the live symlinks in datasets/ so any deleted symlink is never uploaded by mistake.

Recommended first step: set up passwordless SSH (`ssh-copy-id`) so parallel workers do not prompt for passwords.

Examples:
  # 1) Quick connectivity + speed test from this machine (uploads 1 small dataset):
  python3 /mnt/pretrain_datasets/scripts/upload_to_cluster.py \
      --dest user@cluster:/cluster/pretrain_datasets --part local --test

  # 2) Full local upload (Wi-Fi recommended: --workers 3 or 4):
  python3 /mnt/pretrain_datasets/scripts/upload_to_cluster.py \
      --dest user@cluster:/cluster/pretrain_datasets --part local --workers 4

  # 3) Run directly on UGREEN NAS (copy this script + upload_manifest.tsv to NAS first):
  python3 upload_to_cluster.py \
      --dest user@cluster:/cluster/pretrain_datasets --part nas --nas-root /volume1/rdp-dataset --workers 6
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import threading
import time

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from build_release import UPLOAD_MANIFEST_HEADER  # noqa: E402

DEFAULT_NAS_MOUNT = "/mnt/nas_platform"
META_ITEMS = ["README.md", "manifests", "robot_configs", "norm_stats", "scripts", "patches"]
OPT_IN_TRAIN_CONFIG_ITEMS = ["train_configs"]
_LOCK = threading.Lock()


def _warm_nfs_tree(root: Path) -> None:
    """Read-only READDIRPLUS warm-up for UGREEN NAS NFSv3 cold-LOOKUP stale mode-0000 cache (recursive)."""
    resolved_root = root
    with suppress(OSError, RuntimeError):
        resolved_root = root.resolve()
    if not resolved_root.exists():
        return
    for cur, _, _ in os.walk(resolved_root):
        with suppress(OSError):
            fd = os.open(cur, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            finally:
                os.close(fd)
        with suppress(OSError), os.scandir(cur) as it:
            for e in it:
                with suppress(OSError):
                    e.stat(follow_symlinks=False)


def parse_dest(dest: str) -> tuple[str, str]:
    if ":" not in dest:
        raise ValueError(f"--dest must be in 'user@host:/remote/path' format, got: {dest!r}")
    remote, remote_dir = dest.split(":", 1)
    remote_dir = remote_dir.rstrip("/")
    if not remote or not remote_dir:
        raise ValueError(f"Invalid --dest: {dest!r}")
    return remote, remote_dir


def build_ssh_cmd(port: int | None, ssh_key: str | None, extra_ssh_opts: list[str]) -> list[str]:
    cmd = [
        "ssh",
        "-T",
        "-c",
        "aes128-gcm@openssh.com",
        "-o",
        "Compression=no",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=6",
    ]
    if port is not None:
        cmd.extend(["-p", str(port)])
    if ssh_key:
        cmd.extend(["-i", ssh_key])
    for opt in extra_ssh_opts:
        cmd.extend(["-o", opt])
    return cmd


def scan_datasets_symlinks(pretrain_root: Path) -> set[str] | None:
    """Return relative paths ('datasets/...') of live symlinks if datasets/ exists locally."""
    ds_dir = pretrain_root / "datasets"
    if not ds_dir.is_dir():
        return None
    found: set[str] = set()
    for root, dirs, files in os.walk(ds_dir, followlinks=False):
        root_p = Path(root)
        for d in list(dirs):
            p = root_p / d
            if p.is_symlink():
                found.add(p.relative_to(pretrain_root).as_posix())
                dirs.remove(d)
        for f in files:
            p = root_p / f
            if p.is_symlink():
                found.add(p.relative_to(pretrain_root).as_posix())
    return found


def sync_upload_manifest(pretrain_root: Path, tsv_path: Path) -> int:
    """Regenerate upload_manifest.tsv following single-source release manifest conventions.

    Enforces pairwise disjoint `manifests/by_source/*.txt` (no cross-group summary files),
    cross-checks `manifests/release_manifest.json` when present, and writes atomically.
    """
    pretrain_all = pretrain_root / "manifests/pretrain_all.txt"
    if not pretrain_all.is_file():
        raise FileNotFoundError(f"manifests/pretrain_all.txt not found at {pretrain_all}")

    by_source: dict[str, str] = {}
    by_source_dir = pretrain_root / "manifests/by_source"
    if by_source_dir.is_dir():
        for p in sorted(by_source_dir.glob("*.txt")):
            for ln in p.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("#"):
                    continue
                _, ds_path = ln.split(" ", 1)
                if ds_path in by_source:
                    raise RuntimeError(
                        f"Overlapping by_source entry for {ds_path!r} in both "
                        f"{by_source[ds_path]}.txt and {p.name} (cross-group summary tables are forbidden)"
                    )
                by_source[ds_path] = p.stem

    release_by_rel: dict[str, tuple[str, str]] = {}
    release_manifest_path = pretrain_root / "manifests/release_manifest.json"
    if release_manifest_path.is_file():
        rm_obj = json.loads(release_manifest_path.read_text(encoding="utf-8"))
        for entry in rm_obj.get("entries", []):
            release_by_rel[str(entry["target_rel"])] = (
                str(entry["source_group"]),
                str(entry["robot_config"]),
            )

    rows: list[tuple[str, str, str, str]] = []
    missing: list[str] = []
    manifest_rels: set[str] = set()
    nas_prefix = DEFAULT_NAS_MOUNT.rstrip("/") + "/"
    local_cnt = 0
    nas_cnt = 0

    for ln in pretrain_all.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        rcfg, ds_path = ln.split(" ", 1)
        p = Path(ds_path)
        if not (p.is_symlink() or p.exists()):
            missing.append(ds_path)
            continue
        rel = p.relative_to(pretrain_root).as_posix()
        real = os.path.realpath(ds_path)
        if rel in release_by_rel:
            rm_grp, rm_rcfg = release_by_rel[rel]
            if rm_rcfg != rcfg:
                raise RuntimeError(
                    f"robot_config mismatch for {rel!r}: pretrain_all.txt={rcfg!r} vs release_manifest.json={rm_rcfg!r}"
                )
            grp = rm_grp
        else:
            grp = by_source.get(ds_path, rcfg)
        rows.append((real, rel, grp, rcfg))
        manifest_rels.add(rel)
        if real.startswith(nas_prefix):
            nas_cnt += 1
        else:
            local_cnt += 1

    if missing:
        raise RuntimeError(
            f"{len(missing)} path(s) in manifests/pretrain_all.txt do not exist in datasets/: "
            + ", ".join(missing[:5])
        )

    rows.sort(key=lambda item: item[1].encode("utf-8"))
    out_lines = [UPLOAD_MANIFEST_HEADER] + [f"{real}\t{rel}\t{grp}\t{rcfg}" for real, rel, grp, rcfg in rows]
    tsv_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = tsv_path.with_name(f".{tsv_path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
        os.replace(tmp_path, tsv_path)
    except Exception:
        with suppress(OSError):
            tmp_path.unlink()
        raise

    total = len(rows)
    print(f"[SYNC-MANIFEST] Wrote {total} entries (local={local_cnt}, nas={nas_cnt}) -> {tsv_path}")

    live_links = scan_datasets_symlinks(pretrain_root)
    if live_links is not None:
        unlisted = sorted(live_links - manifest_rels)
        if unlisted:
            print(
                f"[WARN] {len(unlisted)} symlink(s) in {pretrain_root / 'datasets'} are not in pretrain_all.txt: "
                + ", ".join(unlisted[:5])
                + (" ..." if len(unlisted) > 5 else "")
            )
    return total


def load_manifest(
    tsv_path: Path,
    part: str,
    nas_root: str,
    group_filter: set[str] | None,
) -> list[tuple[Path, str, str, str]]:
    """Return list of (local_src_path, target_rel_path, source_group, robot_config)."""
    nas_prefix = DEFAULT_NAS_MOUNT.rstrip("/") + "/"
    nas_replacement = nas_root.rstrip("/") + "/"
    rows: list[tuple[Path, str, str, str]] = []

    for line in tsv_path.read_text(encoding="utf-8").splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        src_str, rel_path, group, rcfg = line.split("\t")
        is_nas = src_str.startswith(nas_prefix)
        if part == "local" and is_nas:
            continue
        if part == "nas" and not is_nas:
            continue
        if group_filter and group not in group_filter:
            continue
        if part == "nas":
            src_str = nas_replacement + src_str[len(nas_prefix) :]
        rows.append((Path(src_str), rel_path, group, rcfg))
    return rows


def ensure_remote_dirs(
    ssh_cmd: list[str],
    remote: str,
    remote_root: str,
    rel_paths: list[str],
    dry_run: bool,
) -> None:
    dirs = sorted({remote_root} | {f"{remote_root}/{rel}" for rel in rel_paths})
    if dry_run:
        print(f"[DRY-RUN] Would create {len(dirs)} remote directories under {remote}:{remote_root}")
        return
    # Pass directory list over stdin to avoid ARG_MAX limits on 500+ paths
    mkdir_script = "xargs -0 mkdir -p"
    payload = "\0".join(dirs).encode("utf-8")
    proc = subprocess.run(
        ssh_cmd + [remote, mkdir_script],
        input=payload,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Failed to create remote dirs on {remote}: {proc.stderr.decode('utf-8', 'replace').strip()}"
        )


def parse_rsync_speed(stdout: str) -> str:
    m_sent = re.search(r"Total transferred file size:\s*([^\n]+)", stdout)
    m_rate = re.search(r"sent\s+[\d.,A-Za-z]+\s+bytes\s+.*?([\d.,]+\s*[KMGTP]?\s*bytes/sec)", stdout)
    parts = []
    if m_sent:
        parts.append(f"size={m_sent.group(1).strip()}")
    if m_rate:
        parts.append(f"rate={m_rate.group(1).strip()}")
    return ", ".join(parts) if parts else "ok"


def upload_metadata(
    pretrain_root: Path,
    ssh_str: str,
    remote: str,
    remote_root: str,
    dry_run: bool,
    *,
    include_train_configs: bool = False,
) -> None:
    base_cmd = [
        "rsync",
        "-rltD",
        "--no-perms",
        "--omit-dir-times",
        "--partial",
        "--human-readable",
        "--exclude=__pycache__",
        "--exclude=.upload_done_*.txt",
        "-e",
        ssh_str,
    ]
    if not include_train_configs:
        base_cmd.append("--exclude=train_configs")
    if dry_run:
        base_cmd.append("--dry-run")

    existing = [str(pretrain_root / item) for item in META_ITEMS if (pretrain_root / item).exists()]
    opt_in_tc = (
        [str(pretrain_root / item) for item in OPT_IN_TRAIN_CONFIG_ITEMS if (pretrain_root / item).exists()]
        if include_train_configs
        else []
    )
    if not existing and not opt_in_tc:
        print("[WARN] No metadata directories found next to script; skipping metadata sync.")
        return

    if existing:
        print(f"[META] Syncing {len(existing)} config/manifest items (train_configs excluded by default) -> {remote}:{remote_root}/ ...")
        res = subprocess.run(base_cmd + existing + [f"{remote}:{remote_root}/"], text=True, capture_output=True)
        if res.returncode != 0:
            raise RuntimeError(f"Metadata sync failed:\n{res.stderr.strip()}")

    if opt_in_tc:
        # Only synced when --include-train-configs is explicitly passed; still uses --ignore-existing
        print(
            f"[META] Syncing {len(opt_in_tc)} opt-in train_configs item(s) (--ignore-existing) -> {remote}:{remote_root}/ ..."
        )
        res = subprocess.run(
            base_cmd + ["--ignore-existing"] + opt_in_tc + [f"{remote}:{remote_root}/"],
            text=True,
            capture_output=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Opt-in train_configs metadata sync failed:\n{res.stderr.strip()}")

    print("[META] Done.")


def upload_one(
    idx: int,
    total: int,
    src: Path,
    rel_path: str,
    group: str,
    ssh_str: str,
    remote: str,
    remote_root: str,
    retries: int,
    dry_run: bool,
    bwlimit: str | None,
    resume_file: Path | None,
) -> tuple[bool, str, float, str]:
    t0 = time.monotonic()
    if not src.exists():
        return False, rel_path, 0.0, f"Source path not found: {src}"

    cmd = [
        "rsync",
        "-rltDL",
        "--no-perms",
        "--omit-dir-times",
        "--partial",
        "--human-readable",
        "--stats",
        "-e",
        ssh_str,
    ]
    if bwlimit:
        cmd.append(f"--bwlimit={bwlimit}")
    if dry_run:
        cmd.append("--dry-run")
    cmd.extend([str(src).rstrip("/") + "/", f"{remote}:{remote_root}/{rel_path}/"])

    last_err = ""
    is_nas_src = str(src).startswith(DEFAULT_NAS_MOUNT)
    for attempt in range(1, retries + 1):
        if is_nas_src:
            _warm_nfs_tree(src)
        stop_warm = threading.Event()
        warm_thr = None
        if is_nas_src:
            def _keep_warm():
                while not stop_warm.wait(25.0):
                    _warm_nfs_tree(src)
            warm_thr = threading.Thread(target=_keep_warm, daemon=True)
            warm_thr.start()
        try:
            res = subprocess.run(cmd, text=True, capture_output=True)
        finally:
            stop_warm.set()
            if warm_thr is not None:
                warm_thr.join(timeout=5.0)
        if res.returncode == 0:
            elapsed = time.monotonic() - t0
            summary = parse_rsync_speed(res.stdout)
            if resume_file and not dry_run:
                with _LOCK:
                    with resume_file.open("a", encoding="utf-8") as fp:
                        fp.write(f"{rel_path}\n")
            return True, rel_path, elapsed, f"{group} | {summary}"
        last_err = (res.stderr or res.stdout).strip().splitlines()[-3:]
        last_err = " | ".join(last_err)
        if attempt < retries:
            time.sleep(min(5 * attempt, 15))

    elapsed = time.monotonic() - t0
    return False, rel_path, elapsed, last_err


def main() -> None:
    script_dir = Path(__file__).resolve().parent
    pretrain_root = script_dir.parent

    parser = argparse.ArgumentParser(description="Parallel resumable rsync uploader for LingBot-VLA-V2 datasets.")
    parser.add_argument("--dest", default=None, help="Target SSH path, e.g. user@cluster:/data/pretrain_datasets")
    parser.add_argument(
        "--part",
        choices=["local", "nas", "all"],
        default="local",
        help="local: dataset1+dataset2+configs (246); nas: NAS 257 subsets; all: everything (503)",
    )
    parser.add_argument(
        "--nas-root",
        default="/volume1/rdp-dataset",
        help="Actual root path on NAS when using --part nas (default: /volume1/rdp-dataset)",
    )
    parser.add_argument(
        "--manifest",
        default=str(script_dir / "upload_manifest.tsv"),
        help="Path to upload_manifest.tsv (default: next to this script)",
    )
    parser.add_argument(
        "--sync-manifest",
        action="store_true",
        help="Regenerate upload_manifest.tsv from manifests/pretrain_all.txt + datasets/ before uploading (or standalone without --dest)",
    )
    parser.add_argument(
        "--meta-only",
        action="store_true",
        help="Only sync manifests/robot_configs/norm_stats/scripts/patches/README (excludes train_configs by default)",
    )
    parser.add_argument(
        "--include-train-configs",
        action="store_true",
        help="Explicitly include train_configs/ in metadata rsync (with --ignore-existing); excluded by default",
    )
    parser.add_argument("--workers", type=int, default=4, help="Parallel rsync workers (Wi-Fi: 3-4, wired/NAS: 4-8)")
    parser.add_argument("--port", type=int, default=None, help="SSH port (default: use ~/.ssh/config or 22)")
    parser.add_argument("--ssh-key", default=None, help="Optional SSH private key path")
    parser.add_argument("--ssh-opt", action="append", default=[], help="Extra ssh -o options (repeatable)")
    parser.add_argument("--bwlimit", default=None, help="Optional per-worker rsync --bwlimit, e.g. 20m")
    parser.add_argument("--retries", type=int, default=3, help="Retries per dataset subset (default: 3)")
    parser.add_argument("--filter", default=None, help="Comma-separated source_group filter, e.g. wanda,robocoin")
    parser.add_argument("--test", action="store_true", help="Upload only 1 small subset to verify SSH & measure speed")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be transferred without copying data")
    parser.add_argument(
        "--resume-file",
        default=None,
        help="File recording completed subsets (default: <script_dir>/.upload_done_<part>.txt; pass '' to disable)",
    )
    args = parser.parse_args()

    tsv_path = Path(args.manifest)
    if args.sync_manifest:
        sync_upload_manifest(pretrain_root, tsv_path)
        if not args.dest:
            return

    if not args.dest:
        parser.error("--dest is required (unless running --sync-manifest standalone)")

    remote, remote_root = parse_dest(args.dest)
    ssh_cmd = build_ssh_cmd(args.port, args.ssh_key, args.ssh_opt)
    ssh_str = " ".join(shlex.quote(c) for c in ssh_cmd)

    if args.meta_only:
        ensure_remote_dirs(ssh_cmd, remote, remote_root, [], args.dry_run)
        upload_metadata(
            pretrain_root,
            ssh_str,
            remote,
            remote_root,
            args.dry_run,
            include_train_configs=args.include_train_configs,
        )
        if not args.dry_run:
            print(f"\nRemember to run on cluster if manifests/configs changed:\n  python3 {remote_root}/scripts/rewrite_root.py")
        return

    if not tsv_path.is_file():
        sys.exit(f"ERROR: upload_manifest.tsv not found at {tsv_path}")

    group_filter = {g.strip() for g in args.filter.split(",") if g.strip()} if args.filter else None
    rows = load_manifest(tsv_path, args.part, args.nas_root, group_filter)

    active_links = scan_datasets_symlinks(pretrain_root)
    if active_links is not None:
        all_manifest_rels = {r[1] for r in load_manifest(tsv_path, "all", args.nas_root, None)}
        dropped = [r[1] for r in rows if r[1] not in active_links]
        if dropped:
            print(
                f"[SYNC] Skipped {len(dropped)} manifest entry(s) absent from {pretrain_root / 'datasets'}: "
                + ", ".join(dropped[:5])
                + (" ..." if len(dropped) > 5 else "")
            )
            rows = [r for r in rows if r[1] in active_links]
        extra_links = sorted(active_links - all_manifest_rels)
        if extra_links:
            print(
                f"[WARN] {len(extra_links)} symlink(s) in {pretrain_root / 'datasets'} are NOT in upload_manifest.tsv: "
                + ", ".join(extra_links[:5])
                + (" ..." if len(extra_links) > 5 else "")
            )

    if not rows:
        sys.exit("No datasets matched the selected --part / --filter.")

    if args.test:
        preferred = ["mobile_so100", "galaxea_30hz", "robomind", "robocoin", "wanda"]
        chosen = None
        for g in preferred:
            matches = [r for r in rows if r[2] == g]
            if matches:
                chosen = matches[0]
                break
        rows = [chosen or rows[0]]
        print(f"[TEST MODE] Selected 1 small subset: {rows[0][1]} (src={rows[0][0]})")

    resume_file: Path | None = None
    done_set: set[str] = set()
    if not args.test and args.resume_file != "":
        resume_file = Path(args.resume_file) if args.resume_file else script_dir / f".upload_done_{args.part}.txt"
        if resume_file.is_file():
            done_set = {ln.strip() for ln in resume_file.read_text(encoding="utf-8").splitlines() if ln.strip()}

    pending = [r for r in rows if r[1] not in done_set]
    print(
        f"Part={args.part} | Target={remote}:{remote_root} | Total={len(rows)} | "
        f"Skipped(done)={len(rows) - len(pending)} | Pending={len(pending)} | Workers={args.workers}"
    )

    ensure_remote_dirs(ssh_cmd, remote, remote_root, [r[1] for r in pending], args.dry_run)

    if args.part in {"local", "all"}:
        upload_metadata(
            pretrain_root,
            ssh_str,
            remote,
            remote_root,
            args.dry_run,
            include_train_configs=args.include_train_configs,
        )

    if not pending:
        print("All selected subsets are already marked done. Nothing left to upload.")
        return

    t_start = time.monotonic()
    ok_count = 0
    failures: list[tuple[str, str]] = []

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {
            pool.submit(
                upload_one,
                i,
                len(pending),
                src,
                rel,
                grp,
                ssh_str,
                remote,
                remote_root,
                args.retries,
                args.dry_run,
                args.bwlimit,
                resume_file,
            ): rel
            for i, (src, rel, grp, _) in enumerate(pending, 1)
        }
        for done_i, fut in enumerate(as_completed(futs), 1):
            ok, rel, elapsed, info = fut.result()
            if ok:
                ok_count += 1
                print(f"[{done_i:3d}/{len(pending)}] OK   ({elapsed:6.1f}s) {rel}  [{info}]", flush=True)
            else:
                failures.append((rel, info))
                print(f"[{done_i:3d}/{len(pending)}] FAIL ({elapsed:6.1f}s) {rel}  [{info}]", flush=True)

    total_s = time.monotonic() - t_start
    print(f"\n=== SUMMARY ({total_s:.1f}s) ===")
    print(f"Succeeded: {ok_count}/{len(pending)} | Failed: {len(failures)}")
    if failures:
        print("Failed subsets (re-run the exact same command to resume):")
        for rel, err in failures:
            print(f"  - {rel}: {err}")
        sys.exit(1)

    if not args.dry_run and not args.test:
        print(
            "\nNext step on cluster (run once after both local and NAS uploads finish):\n"
            f"  python3 {remote_root}/scripts/rewrite_root.py"
        )


if __name__ == "__main__":
    main()
