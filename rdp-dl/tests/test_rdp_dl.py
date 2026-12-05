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
from rdp_dl.fs_utils import RECEIPT_FILENAME, VERIFIED_CACHE_FILENAME, safe_rel_parts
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
    resolve_revision,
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

        test_case = self

        class CDNHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                test_case.auth_seen_on_cdn.append(self.headers.get("Authorization"))
                data = test_case.video_bytes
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
                self.wfile.write(data)

        self.cdn_server = ThreadingHTTPServer(("127.0.0.1", 0), CDNHandler)
        self.cdn_port = self.cdn_server.server_address[1]
        self.cdn_thread = threading.Thread(target=self.cdn_server.serve_forever, daemon=True)
        self.cdn_thread.start()

        class MirrorHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                ua = self.headers.get("User-Agent")
                test_case.ua_seen.append(ua)
                # 模拟 Cloudflare 1010 拦截默认 Python-urllib UA
                if self.path.startswith("/api/resolve-cache/") and (not ua or "Python-urllib" in ua):
                    self.send_response(403)
                    self.end_headers()
                    self.wfile.write(b"error code: 1010\n")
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
            self.assertTrue((out_dir / RECEIPT_FILENAME).is_file())
            self.assertFalse((out_dir / VERIFIED_CACHE_FILENAME).exists())

            # 同域 307 保留了 Authorization；跨主机 CDN 严格剥离了 Authorization！
            self.assertTrue(all(v == f"Bearer {token}" for v in self.auth_seen_on_same_origin_307))
            self.assertTrue(len(self.auth_seen_on_cdn) >= 2)
            self.assertTrue(all(v is None for v in self.auth_seen_on_cdn))

            # 离线复核（含全量哈希）
            ok, report = verify_directory(out_dir, check_hash=True)
            self.assertTrue(ok, report)
            self.assertEqual(report["checked_files"], 2)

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

    def test_mirror_redirect_to_official_blocked(self) -> None:
        client = HttpClient(
            proxy_mode="none",
            block_official_redirect_from_mirror=True,
            mirror_host="hf-mirror.com",
        )
        with self.assertRaises(RedirectBlockedError):
            client._validate_target_url("https://huggingface.co/api/datasets/lerobot/pusht", origin_host="hf-mirror.com")

    def test_cmd_subcommand(self) -> None:
        rc = main(["cmd", "lerobot/svla_so101_pickplace", "-o", "/tmp/x", "--systemd"])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
