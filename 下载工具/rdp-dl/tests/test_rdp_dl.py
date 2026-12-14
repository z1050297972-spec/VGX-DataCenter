"""rdp-dl 全链路单测与本地模拟 HTTP 集成测试。"""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import tempfile
import unittest

from rdp_dl.cli import main
from rdp_dl.downloader import DownloadOptions, run_download, verify_directory
from rdp_dl.fs_utils import MANIFEST_FILENAME, RECEIPT_FILENAME, VERIFIED_CACHE_FILENAME, safe_rel_parts
from rdp_dl.http_client import HttpClient, RedirectBlockedError
from rdp_dl.hub import (
    FilterSpec,
    HubFile,
    RepoRevision,
    detect_lerobot_metadata,
    filter_files,
    list_repo_files,
    local_rel_path,
    parse_repo_input,
    probe_gated_file_access,
    resolve_revision,
    resolve_token,
)


def _git_blob_sha1(data: bytes) -> str:
    h = hashlib.sha1(usedforsecurity=False)
    h.update(f"blob {len(data)}\0".encode("ascii"))
    h.update(data)
    return h.hexdigest()


class TestHubParsingAndFiltering(unittest.TestCase):
    def test_parse_repo_inputs(self) -> None:
        r1 = parse_repo_input("lerobot/svla_so101_pickplace")
        self.assertEqual((r1.repo_type, r1.repo_id, r1.url_subdir), ("dataset", "lerobot/svla_so101_pickplace", None))

        r2 = parse_repo_input("https://huggingface.co/datasets/MINT-SJTU/RW-RL-Dataset/tree/main/r1lite_tissue_box_replace")
        self.assertEqual(r2.repo_type, "dataset")
        self.assertEqual(r2.repo_id, "MINT-SJTU/RW-RL-Dataset")
        self.assertEqual(r2.url_revision, "main")
        self.assertEqual(r2.url_subdir, "r1lite_tissue_box_replace")

        r3 = parse_repo_input("https://hf-mirror.com/Qwen/Qwen2.5-0.5B")
        self.assertEqual((r3.repo_type, r3.repo_id), ("model", "Qwen/Qwen2.5-0.5B"))

        with self.assertRaises(ValueError):
            parse_repo_input("../bad/repo")

    def test_filter_subdirs_cameras_v3_v2_nested(self) -> None:
        sha = "a" * 40
        files = (
            HubFile("full/meta/info.json", 10, sha, None),
            HubFile("full/data/chunk-000/ep0.parquet", 20, sha, "b" * 64),
            HubFile("full/videos/chunk-000/front/ep0.mp4", 30, sha, "b" * 64),
            HubFile("full/videos/chunk-000/exo/ep0.mp4", 40, sha, "b" * 64),
            HubFile("sample/meta/info.json", 10, sha, None),
        )
        spec = FilterSpec(
            subdirs=("full",),
            strip_subdir=True,
            exclude_cameras=("exo",),
        )
        selected = filter_files(files, spec)
        self.assertEqual([f.path for f in selected], [
            "full/meta/info.json",
            "full/data/chunk-000/ep0.parquet",
            "full/videos/chunk-000/front/ep0.mp4",
        ])
        self.assertEqual(local_rel_path(selected[0].path, spec), "meta/info.json")

        spec_no_vid = FilterSpec(subdirs=("full",), exclude_video=True)
        self.assertEqual(len(filter_files(files, spec_no_vid)), 2)

    def test_safe_rel_parts_blocks_traversal(self) -> None:
        for bad in ("/etc/passwd", "../a", "a/../../b", "a\\b", ""):
            with self.assertRaises(ValueError):
                safe_rel_parts(bad)


class TestMockHubEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.commit = "1234567890abcdef1234567890abcdef12345678"
        self.info_bytes = json.dumps(
            {
                "codebase_version": "v3.0",
                "robot_type": "so100_follower",
                "total_episodes": 2,
                "total_frames": 60,
                "fps": 30,
                "features": {
                    "observation.images.top": {"dtype": "video"},
                    "observation.images.side": {"dtype": "video"},
                },
            }
        ).encode("utf-8")
        self.video_bytes = b"FAKE_MP4_DATA_" * 4096
        self.video_sha256 = hashlib.sha256(self.video_bytes).hexdigest()
        self.info_sha1 = _git_blob_sha1(self.info_bytes)

        self.auth_seen_on_same_origin_307: list[str | None] = []
        self.auth_seen_on_cdn: list[str | None] = []
        self.ua_seen: list[str | None] = []
        self.corrupt_once = True
        self.gated_403_hits = 0
        self.transient_503_left = 0
        self.cdn_403_once = False
        self.slow_once = False
        self.slow_range_resumed = False

        test_case = self

        class CDNHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                test_case.auth_seen_on_cdn.append(self.headers.get("Authorization"))
                data = test_case.video_bytes
                if test_case.transient_503_left > 0:
                    test_case.transient_503_left -= 1
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b"transient upstream error")
                    return
                if test_case.cdn_403_once:
                    test_case.cdn_403_once = False
                    self.send_response(403)
                    self.end_headers()
                    self.wfile.write(b"<Error><Code>MissingKey</Code><Message>Missing Key-Pair-Id</Message></Error>")
                    return
                # 首次故意返回截断或篡改字节以验证校验失败自动重下
                if test_case.corrupt_once:
                    test_case.corrupt_once = False
                    bad = b"X" * len(data)
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(bad)))
                    self.end_headers()
                    self.wfile.write(bad)
                    return

                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    start = int(rng.split("=", 1)[1].split("-", 1)[0])
                    if start > 0:
                        test_case.slow_range_resumed = True
                    part = data[start:]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                    self.send_header("Content-Length", str(len(part)))
                    self.end_headers()
                    self.wfile.write(part)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if test_case.slow_once:
                    test_case.slow_once = False
                    import time as _t
                    for i in range(0, len(data), 1024):
                        try:
                            self.wfile.write(data[i : i + 1024])
                            self.wfile.flush()
                            _t.sleep(0.15)
                        except OSError:
                            return
                    return
                self.wfile.write(data)

        self.cdn_server = ThreadingHTTPServer(("127.0.0.1", 0), CDNHandler)
        self.cdn_port = self.cdn_server.server_address[1]
        self.cdn_thread = threading.Thread(target=self.cdn_server.serve_forever, daemon=True)
        self.cdn_thread.start()

        class MirrorHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_HEAD(self) -> None:
                if "/datasets/org/gated-deny/" in self.path:
                    self.send_response(403)
                    self.end_headers()
                    return
                if "/datasets/org/gated-ok/" in self.path:
                    if self.headers.get("Authorization") == "Bearer hf_valid":
                        self.send_response(200)
                    else:
                        self.send_response(401)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()

            def do_GET(self) -> None:
                ua = self.headers.get("User-Agent")
                test_case.ua_seen.append(ua)
                # 模拟 Cloudflare 1010 拦截默认 Python-urllib UA
                if self.path.startswith("/api/resolve-cache/") and (not ua or "Python-urllib" in ua):
                    self.send_response(403)
                    self.end_headers()
                    self.wfile.write(b"error code: 1010\n")
                    return

                if self.path == "/api/datasets/org/gated-deny/revision/main":
                    body = json.dumps(
                        {"sha": test_case.commit, "gated": "manual", "private": False, "disabled": False}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path.startswith("/datasets/org/gated-deny/resolve/"):
                    test_case.gated_403_hits += 1
                    self.send_response(403)
                    self.end_headers()
                    self.wfile.write(b"Access to dataset org/gated-deny is restricted")
                    return

                if self.path == "/api/datasets/org/private-demo/revision/main":
                    if self.headers.get("Authorization") != "Bearer hf_secret_test_token":
                        self.send_response(401)
                        self.end_headers()
                        return
                    body = json.dumps(
                        {"sha": test_case.commit, "gated": False, "private": True, "disabled": False}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path == f"/datasets/org/private-demo/resolve/{test_case.commit}/meta/info.json":
                    self.send_response(307)
                    self.send_header("Location", "/api/resolve-cache/meta/info.json")
                    self.end_headers()
                    return

                if self.path == "/api/datasets/org/demo/revision/main":
                    body = json.dumps(
                        {"sha": test_case.commit, "gated": False, "private": False, "disabled": False}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path.startswith(f"/api/datasets/org/demo/tree/{test_case.commit}"):
                    tree = [
                        {
                            "type": "file",
                            "path": "meta/info.json",
                            "size": len(test_case.info_bytes),
                            "oid": test_case.info_sha1,
                        },
                        {
                            "type": "file",
                            "path": "videos/observation.images.top/chunk-000/file-000.mp4",
                            "size": len(test_case.video_bytes),
                            "oid": "c" * 40,
                            "lfs": {"oid": test_case.video_sha256},
                        },
                    ]
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps(tree).encode("utf-8"))
                    return

                if self.path == f"/datasets/org/demo/resolve/{test_case.commit}/meta/info.json":
                    # 同域 307 跳转到 /api/resolve-cache/...
                    self.send_response(307)
                    self.send_header("Location", "/api/resolve-cache/meta/info.json")
                    self.end_headers()
                    return

                if self.path == "/api/resolve-cache/meta/info.json":
                    test_case.auth_seen_on_same_origin_307.append(self.headers.get("Authorization"))
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(test_case.info_bytes)))
                    self.end_headers()
                    self.wfile.write(test_case.info_bytes)
                    return

                if self.path.endswith("file-000.mp4"):
                    # 跨主机 302 到 CDN（使用 localhost 模拟不同 netloc）
                    self.send_response(302)
                    self.send_header("Location", f"http://localhost:{test_case.cdn_port}/blob/file-000.mp4")
                    self.end_headers()
                    return

                self.send_response(404)
                self.end_headers()

        self.mirror_server = ThreadingHTTPServer(("127.0.0.1", 0), MirrorHandler)
        self.mirror_port = self.mirror_server.server_address[1]
        self.mirror_thread = threading.Thread(target=self.mirror_server.serve_forever, daemon=True)
        self.mirror_thread.start()
        self.endpoint = f"http://127.0.0.1:{self.mirror_port}"

    def tearDown(self) -> None:
        self.mirror_server.shutdown()
        self.mirror_server.server_close()
        self.cdn_server.shutdown()
        self.cdn_server.server_close()

    def test_download_307_auth_retry_resume_receipt_and_verify(self) -> None:
        client = HttpClient(proxy_mode="none", allow_insecure_local_http=True, timeout_s=5.0)
        token = "hf_secret_test_token"
        rev = resolve_revision(client, self.endpoint, "dataset", "org/demo", "main", token=token)
        self.assertEqual(rev.commit, self.commit)
        files = list_repo_files(client, self.endpoint, "dataset", "org/demo", rev.commit, token=token)
        self.assertEqual(len(files), 2)

        # 确认 meta/info.json 经 307 + 显式 UA 成功解析
        metas, paths = detect_lerobot_metadata(
            client, self.endpoint, "dataset", "org/demo", rev.commit, files, token=token
        )
        self.assertEqual(paths, ["meta/info.json"])
        self.assertEqual(len(metas), 1)
        self.assertEqual(metas[0].cameras, ("observation.images.top", "observation.images.side"))

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "demo"
            # 预埋半截 .part 测试 Range 续传（前 1024 字节正确）
            part_file = out_dir / "videos/observation.images.top/chunk-000/file-000.mp4.part"
            part_file.parent.mkdir(parents=True, exist_ok=True)
            part_file.write_bytes(self.video_bytes[:1024])

            summary = run_download(
                client,
                files,
                DownloadOptions(
                    endpoint=self.endpoint,
                    repo_type="dataset",
                    repo_id="org/demo",
                    revision_input="main",
                    revision=rev,
                    output_dir=out_dir,
                    filters=FilterSpec(),
                    workers=2,
                    max_tries=4,
                    token=token,
                    progress_interval_s=10.0,
                ),
                meta_summaries=metas,
            )
            self.assertEqual(summary.downloaded_files, 2)
            self.assertEqual(summary.failed_files, [])
            self.assertIsNotNone(summary.receipt_path)
            receipt_file = out_dir / RECEIPT_FILENAME
            manifest_file = out_dir / MANIFEST_FILENAME
            self.assertTrue(receipt_file.is_file())
            self.assertTrue(manifest_file.is_file())
            self.assertFalse((out_dir / VERIFIED_CACHE_FILENAME).exists())

            # P1: 拆分回执 < 4 KiB，保持 schema_version=1 兼容 RDP 8601，不含内联 files，引用 .download_files.jsonl
            self.assertLess(receipt_file.stat().st_size, 4096)
            receipt_data = json.loads(receipt_file.read_text(encoding="utf-8"))
            self.assertEqual(receipt_data["schema_version"], 1)
            self.assertEqual(receipt_data["manifest_file"], MANIFEST_FILENAME)
            self.assertNotIn("files", receipt_data)

            # P0: 公开仓 (gated=False, private=False) 默认匿名下载，不向镜像站/CDN 发送 Authorization
            self.assertTrue(len(self.auth_seen_on_same_origin_307) >= 2)
            self.assertEqual(self.auth_seen_on_same_origin_307[-1], None)
            self.assertTrue(len(self.auth_seen_on_cdn) >= 2)
            self.assertTrue(all(v is None for v in self.auth_seen_on_cdn))

            # 离线复核新版拆分回执（含全量哈希）
            ok, report = verify_directory(out_dir, check_hash=True)
            self.assertTrue(ok, report)
            self.assertEqual(report["checked_files"], 2)

            # 兼容验证旧版 v1 内联 files 回执
            v1_payload = dict(receipt_data)
            v1_payload.pop("manifest_file", None)
            v1_payload["schema_version"] = 1
            v1_payload["files"] = [json.loads(ln) for ln in manifest_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            receipt_file.write_text(json.dumps(v1_payload), encoding="utf-8")
            manifest_file.unlink()
            ok_v1, report_v1 = verify_directory(out_dir, check_hash=True)
            self.assertTrue(ok_v1, report_v1)
            self.assertEqual(report_v1["checked_files"], 2)

            # 私有仓同域 307 保留 Authorization；跨主机 CDN 严格剥离
            self.auth_seen_on_same_origin_307.clear()
            priv_rev = resolve_revision(client, self.endpoint, "dataset", "org/private-demo", "main", token=token)
            self.assertTrue(priv_rev.private)
            priv_out = Path(tmp) / "priv"
            priv_files = (HubFile("meta/info.json", len(self.info_bytes), self.info_sha1, None),)
            priv_sum = run_download(
                client,
                priv_files,
                DownloadOptions(
                    endpoint=self.endpoint,
                    repo_type="dataset",
                    repo_id="org/private-demo",
                    revision_input="main",
                    revision=priv_rev,
                    output_dir=priv_out,
                    filters=FilterSpec(),
                    workers=1,
                    token=token,
                ),
            )
            self.assertEqual(priv_sum.downloaded_files, 1)
            self.assertEqual(self.auth_seen_on_same_origin_307, [f"Bearer {token}"])

            # 二次下载应 100% 跳过
            summary2 = run_download(
                client,
                files,
                DownloadOptions(
                    endpoint=self.endpoint,
                    repo_type="dataset",
                    repo_id="org/demo",
                    revision_input="main",
                    revision=rev,
                    output_dir=out_dir,
                    filters=FilterSpec(),
                    workers=2,
                    token=token,
                ),
            )
            self.assertEqual(summary2.skipped_files, 2)
            self.assertEqual(summary2.downloaded_files, 0)

    def test_token_file_empty_and_no_token_never_fallback(self) -> None:
        import os
        old = os.environ.get("HF_TOKEN")
        os.environ["HF_TOKEN"] = "hf_should_not_be_used"
        try:
            self.assertIsNone(resolve_token(no_token=True))
            self.assertIsNone(resolve_token("/dev/null"))
            with tempfile.NamedTemporaryFile("w", delete=False) as tf:
                empty_path = tf.name
            try:
                self.assertIsNone(resolve_token(empty_path))
            finally:
                Path(empty_path).unlink(missing_ok=True)
            with self.assertRaises(FileNotFoundError):
                resolve_token("/tmp/rdp_dl_definitely_nonexistent_token_file_12345")
        finally:
            if old is None:
                os.environ.pop("HF_TOKEN", None)
            else:
                os.environ["HF_TOKEN"] = old

    def test_mirror_redirect_to_official_and_us_aws_cdn_blocked(self) -> None:
        client = HttpClient(
            proxy_mode="none",
            block_official_redirect_from_mirror=True,
            mirror_host="hf-mirror.com",
        )
        with self.assertRaises(RedirectBlockedError):
            client._validate_target_url("https://huggingface.co/api/datasets/lerobot/pusht", origin_host="hf-mirror.com")
        # 公开匿名下载被镜像重定向至 us.aws.cdn.hf.co 必须阻断
        with self.assertRaises(RedirectBlockedError):
            client._validate_target_url(
                "https://us.aws.cdn.hf.co/repos/abc/file.parquet", origin_host="hf-mirror.com", had_token=False
            )
        # 受限仓携带 Token 时允许通过（仅告警，不误杀 gated 仓）
        client._validate_target_url(
            "https://us.aws.cdn.hf.co/repos/abc/file.parquet", origin_host="hf-mirror.com", had_token=True
        )

    def test_gated_403_fail_fast_and_inspect_head_probe(self) -> None:
        client = HttpClient(proxy_mode="none", allow_insecure_local_http=True, timeout_s=5.0)
        rev = resolve_revision(
            client, self.endpoint, "dataset", "org/gated-deny", "main", token="hf_unapproved", allow_gated_without_token=True
        )
        files = (
            HubFile("a.bin", 10, "a" * 40, None),
            HubFile("b.bin", 10, "b" * 40, None),
        )
        probe_deny = probe_gated_file_access(
            client, self.endpoint, "dataset", "org/gated-deny", rev.commit, files, token="hf_unapproved", gated=rev.gated
        )
        self.assertFalse(probe_deny["ok"])
        self.assertEqual(probe_deny["status"], 403)
        probe_ok = probe_gated_file_access(
            client, self.endpoint, "dataset", "org/gated-ok", rev.commit, files, token="hf_valid", gated="auto"
        )
        self.assertTrue(probe_ok["ok"])
        self.assertEqual(probe_ok["status"], 200)

        self.gated_403_hits = 0
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_download(
                client,
                files,
                DownloadOptions(
                    endpoint=self.endpoint,
                    repo_type="dataset",
                    repo_id="org/gated-deny",
                    revision_input="main",
                    revision=rev,
                    output_dir=Path(tmp) / "gated",
                    filters=FilterSpec(),
                    workers=1,
                    max_tries=6,
                    token="hf_unapproved",
                ),
            )
            self.assertTrue(summary.interrupted)
            self.assertEqual(self.gated_403_hits, 1)
            self.assertEqual(len(summary.failed_files), 1)

    def test_cdn_403_missing_key_retries_without_stopping(self) -> None:
        client = HttpClient(proxy_mode="none", allow_insecure_local_http=True, timeout_s=5.0)
        rev = RepoRevision(commit=self.commit, gated=False, private=False, disabled=False)
        vid_file = (HubFile("videos/observation.images.top/chunk-000/file-000.mp4", len(self.video_bytes), "c" * 40, self.video_sha256),)
        self.corrupt_once = False
        self.cdn_403_once = True
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_download(
                client,
                vid_file,
                DownloadOptions(
                    endpoint=self.endpoint,
                    repo_type="dataset",
                    repo_id="org/demo",
                    revision_input="main",
                    revision=rev,
                    output_dir=Path(tmp) / "cdn403",
                    filters=FilterSpec(),
                    workers=1,
                    max_tries=3,
                ),
            )
            self.assertFalse(summary.interrupted)
            self.assertEqual(summary.downloaded_files, 1)
            self.assertEqual(summary.failed_files, [])

    def test_catchup_round_and_low_speed_range_reconnect(self) -> None:
        client = HttpClient(proxy_mode="none", allow_insecure_local_http=True, timeout_s=5.0)
        rev = RepoRevision(commit=self.commit, gated=False, private=False, disabled=False)
        vid_file = (HubFile("videos/observation.images.top/chunk-000/file-000.mp4", len(self.video_bytes), "c" * 40, self.video_sha256),)

        # 1) 测试尾轮自动补拉：前 1 次（主轮 max_tries=1）503 失败，尾轮自动补拉成功
        self.corrupt_once = False
        self.transient_503_left = 1
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_download(
                client,
                vid_file,
                DownloadOptions(
                    endpoint=self.endpoint,
                    repo_type="dataset",
                    repo_id="org/demo",
                    revision_input="main",
                    revision=rev,
                    output_dir=Path(tmp) / "catchup",
                    filters=FilterSpec(),
                    workers=1,
                    max_tries=1,
                    catchup_round=True,
                ),
            )
            self.assertEqual(summary.downloaded_files, 1)
            self.assertEqual(summary.failed_files, [])

        # 2) 测试低速断连 + Range 续传
        self.corrupt_once = False
        self.transient_503_left = 0
        self.slow_once = True
        self.slow_range_resumed = False
        with tempfile.TemporaryDirectory() as tmp:
            summary2 = run_download(
                client,
                vid_file,
                DownloadOptions(
                    endpoint=self.endpoint,
                    repo_type="dataset",
                    repo_id="org/demo",
                    revision_input="main",
                    revision=rev,
                    output_dir=Path(tmp) / "slow",
                    filters=FilterSpec(),
                    workers=1,
                    max_tries=2,
                    stall_window_s=1.0,
                    min_speed_bytes_per_s=1024 * 1024,
                ),
            )
            self.assertEqual(summary2.downloaded_files, 1)
            self.assertEqual(summary2.failed_files, [])
            self.assertTrue(self.slow_range_resumed)

    def test_keepalive_connection_reuse(self) -> None:
        connect_count = 0
        req_count = 0

        class KeepAliveHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                pass

            def setup(self) -> None:
                nonlocal connect_count
                connect_count += 1
                super().setup()

            def do_GET(self) -> None:
                nonlocal req_count
                req_count += 1
                if self.path == "/redir":
                    body = b"moved"
                    self.send_response(302)
                    self.send_header("Location", "/payload")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = b"hello-keepalive"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            client = HttpClient(proxy_mode="none", allow_insecure_local_http=True, timeout_s=5.0)
            for _ in range(5):
                r = client.request_bytes("GET", f"http://127.0.0.1:{port}/redir")
                self.assertEqual(r.status, 200)
                self.assertEqual(r.body, b"hello-keepalive")
            # 5 次含 302 跳转的请求（共 10 次 HTTP 请求）应全部复用同一个 TCP 长连接！
            self.assertEqual(req_count, 10)
            self.assertEqual(connect_count, 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_host_ip_pinning_and_keepalive(self) -> None:
        import os

        seen_hosts: list[str] = []
        connect_count = 0

        class PinHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                pass

            def setup(self) -> None:
                nonlocal connect_count
                connect_count += 1
                super().setup()

            def do_GET(self) -> None:
                seen_hosts.append(self.headers.get("Host", ""))
                body = b"pinned-ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), PinHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        old = os.environ.get("RDP_DL_HOST_IPS")
        os.environ["RDP_DL_HOST_IPS"] = "localhost=127.0.0.1"
        try:
            client = HttpClient(proxy_mode="none", allow_insecure_local_http=True, timeout_s=5.0)
            for _ in range(3):
                r = client.request_bytes("GET", f"http://localhost:{port}/ping")
                self.assertEqual(r.status, 200)
                self.assertEqual(r.body, b"pinned-ok")
            self.assertEqual(connect_count, 1)
            self.assertTrue(all(h.startswith("localhost") for h in seen_hosts))
        finally:
            if old is None:
                os.environ.pop("RDP_DL_HOST_IPS", None)
            else:
                os.environ["RDP_DL_HOST_IPS"] = old
            srv.shutdown()
            srv.server_close()

    def test_cmd_subcommand(self) -> None:
        rc = main(["cmd", "lerobot/svla_so101_pickplace", "-o", "/tmp/x", "--no-token", "--systemd"])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
