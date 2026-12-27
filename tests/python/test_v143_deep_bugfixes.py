"""Regression tests for v1.43.0 deep bug fixes across concurrency, HTTP, storage, and web."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from shiguangji.collect.archive import Collector
from shiguangji.collect.instagram_archive import InstagramCollector
from shiguangji.collect.run_budget import RunLimit
from shiguangji.core.core_errors import ArchiveError, Cancelled
from shiguangji.media.hls_recovery import _SegmentCache
from shiguangji.sources.cancellation import KeepAliveHTTPSHandler, _PooledResponse
from shiguangji.sources.source_http import SourceClient, validate_source_url
from shiguangji.storage.cloud_backup import CloudBackup, copy_verified
from shiguangji.storage.collection_delete import delete_collection
from shiguangji.storage.collection_export import make_zip
from shiguangji.storage.collection_store import Store
from shiguangji.storage.recent_new_files import (
    dedupe_new_files,
    recent_new_files_count,
    record_recent_new_files,
)
from shiguangji.storage.storage_guard import StorageLow
from shiguangji.tasks.task_service import TaskService
from shiguangji.web.files import send_file


class _FakeSegmentHTTP:
    def __init__(self, payload: bytes):
        self.payload = payload

    def check(self):
        return None

    def open(self, url):
        payload = self.payload

        class _Resp:
            headers = {"Content-Length": str(len(payload))}

            def __init__(self):
                self.url = url
                self._buf = io.BytesIO(payload)

            def read(self, n=-1):
                return self._buf.read(n)

            def read1(self, n=-1):
                return self._buf.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return _Resp()


class _SQLiteCollectorStub:
    def __init__(self, folder: Path, handle: str):
        self.folder = folder
        self.store = Store(folder, handle)
        self.client = None

    def setting(self, key, value=None):
        if value is not None:
            self.store.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))
            self.store.db.commit()
            return value
        row = self.store.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else ""


class ConcurrencyAndSQLiteThreadSafetyTests(unittest.TestCase):
    def test_hls_segment_cache_defer_flush_never_touches_sqlite_from_worker_threads(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "alice"
            folder.mkdir()
            collector = _SQLiteCollectorStub(folder, "alice")
            try:
                anchor = "https://video.twimg.com/ext_tw_video/12345/pu/pl/master.m3u8"
                ts_bytes = b"\x47" + b"\x00" * 187
                cache = _SegmentCache(collector, _FakeSegmentHTTP(ts_bytes), anchor)
                urls = [f"https://video.twimg.com/ext_tw_video/12345/pu/vid/seg{i}.ts" for i in range(10)]
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(lambda u: cache.fetch(u, 1024 * 1024, "", defer_flush=True), urls))
                self.assertEqual(len(results), 10)
                self.assertEqual(cache._dirty, 10)
                self.assertEqual(collector.setting("hls_segments"), "")
                cache.flush()
                self.assertEqual(cache._dirty, 0)
                self.assertEqual(collector.setting("hls_segments"), "10")
                ledger = json.loads(cache.ledger_path.read_text(encoding="utf-8"))
                self.assertEqual(len(ledger), 10)
            finally:
                collector.store.close()

    def test_collector_download_media_persists_saved_item_when_sibling_hits_run_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            collector = Collector("alice", {"max_media_mb": 10}, base=Path(tmp))
            folder = collector.folder
            try:
                post = {
                    "id": "1001",
                    "username": "alice",
                    "text": "two photos",
                    "created_at": "2025-01-01T00:00:00Z",
                    "media": [
                        {"kind": "image", "key": "pbs.twimg.com/media/A.jpg", "urls": ["https://pbs.twimg.com/media/A.jpg"], "status": "missing"},
                        {"kind": "image", "key": "pbs.twimg.com/media/B.jpg", "urls": ["https://pbs.twimg.com/media/B.jpg"], "status": "missing"},
                    ],
                    "captures": [],
                }
                collector.store.save_post(post)

                def _fake_download_item(p, m, saved, failed_cache, max_bytes, cdx_cache, failed_videos, *, cache_lock=None):
                    if "A.jpg" in m["key"]:
                        out = folder / "media" / "a.jpg"
                        out.parent.mkdir(parents=True, exist_ok=True)
                        out.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 32)
                        m.update(status="saved", path="media/a.jpg", bytes=36, sha256="a" * 64)
                        return
                    raise RunLimit("time_limit", "reached")

                with patch.object(collector, "download_media_item", side_effect=_fake_download_item):
                    with self.assertRaises(RunLimit):
                        collector.download_media()

                saved_post = collector.store.posts()[0]
                statuses = {m["key"]: m["status"] for m in saved_post["media"]}
                self.assertEqual(statuses["pbs.twimg.com/media/A.jpg"], "saved")
            finally:
                collector.store.close()
                collector.identities.close()

    def test_collector_pages_raises_cancelled_not_deferred_when_stop_is_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            collector = Collector("alice", {"max_pages": 5}, base=Path(tmp))
            try:
                collector.store.db.execute(
                    "INSERT INTO captures(timestamp,original,mimetype,digest,status) VALUES(?,?,?,?,?)",
                    ("20250101000000", "https://twitter.com/alice/status/1", "text/html", "d1", "pending"),
                )
                collector.store.db.commit()
                collector.stop.set()
                with self.assertRaises(Cancelled):
                    collector.pages()
            finally:
                collector.store.close()
                collector.identities.close()


class KeepAlivePooledResponseTests(unittest.TestCase):
    def _make_fake_resp(self, body: bytes):
        class _FakeHTTPResponse:
            def __init__(self, data):
                self._buf = io.BytesIO(data)
                self.headers = {}
                self.status = 200
                self.reason = "OK"
                self.length = len(data)
                self.chunked = False
                self.will_close = False
                self._closed = False

            def isclosed(self):
                return self._closed

            def read(self, amt=None):
                chunk = self._buf.read(amt) if amt is not None else self._buf.read()
                self.length = max(0, self.length - len(chunk))
                if self.length == 0:
                    self._closed = True
                return chunk

            def read1(self, amt=-1):
                return self.read(None if amt < 0 else amt)

            def close(self):
                self._closed = True

        return _FakeHTTPResponse(body)

    def test_unconsumed_keepalive_body_closes_connection_instead_of_pooling(self):
        class _FakeConn:
            def __init__(self):
                self.sock = object()
                self.closed = False

            def close(self):
                self.closed = True
                self.sock = None

        handler = KeepAliveHTTPSHandler()
        key = ("example.com", 443)

        # Case A: partial read then close -> must NOT pool dirty socket
        conn_dirty = _FakeConn()
        pooled_dirty = _PooledResponse(self._make_fake_resp(b"0123456789"), handler, key, conn_dirty)
        self.assertEqual(pooled_dirty.read(4), b"0123")
        pooled_dirty.close()
        self.assertTrue(conn_dirty.closed)
        self.assertEqual(handler._idle.get(key, []), [])

        # Case B: full EOF read then close -> SHOULD return clean socket to pool
        conn_clean = _FakeConn()
        pooled_clean = _PooledResponse(self._make_fake_resp(b"0123456789"), handler, key, conn_clean)
        self.assertEqual(pooled_clean.read(10), b"0123456789")
        self.assertEqual(pooled_clean.read(10), b"")
        pooled_clean.close()
        self.assertFalse(conn_clean.closed)
        self.assertEqual(len(handler._idle.get(key, [])), 1)

        # Case C: zero-length response -> SHOULD return clean socket to pool immediately on close
        conn_empty = _FakeConn()
        pooled_empty = _PooledResponse(self._make_fake_resp(b""), handler, key, conn_empty)
        pooled_empty.close()
        self.assertFalse(conn_empty.closed)
        self.assertEqual(len(handler._idle.get(key, [])), 2)


class InstagramLiveFallbackTests(unittest.TestCase):
    def test_validate_source_url_supports_allow_instagram_and_blocks_m3u8(self):
        ig_url = "https://scontent-lax3-1.cdninstagram.com/v/t51.2885-15/12345_n.jpg"
        with self.assertRaises(ArchiveError):
            validate_source_url(ig_url)
        self.assertEqual(validate_source_url(ig_url, allow_instagram=True), "scontent-lax3-1.cdninstagram.com")
        with self.assertRaises(ArchiveError):
            validate_source_url("https://scontent.cdninstagram.com/v/playlist.m3u8", allow_instagram=True)

    def test_instagram_downloads_uses_live_cdn_and_preserves_not_indexed_on_unvalidated_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            collector = InstagramCollector("instagram--alice", {"multi_source": True, "max_media_mb": 10}, base=Path(tmp))
            collector.initialize_store()
            try:
                jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 32 + b"\xff\xd9"
                ig_url = "https://scontent.cdninstagram.com/v/t51.2885-15/999_n.jpg"
                bad_url = "https://evil.example.com/not-ig.jpg"
                collector.store.save_post({
                    "id": "1",
                    "shortcode": "AbC1",
                    "username": "alice",
                    "platform": "instagram",
                    "text": "ig post",
                    "created_at": "2025-01-01T00:00:00Z",
                    "media": [
                        {"kind": "image", "key": "scontent.cdninstagram.com/v/t51.2885-15/999_n.jpg", "urls": [ig_url], "status": "missing"},
                        {"kind": "image", "key": "evil.example.com/not-ig.jpg", "urls": [bad_url], "status": "missing"},
                    ],
                    "captures": [],
                })

                def _fake_download(self_client, url, target, max_bytes):
                    if url == ig_url:
                        self.assertTrue(self_client.allow_instagram)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(jpeg)
                        return {"file": target, "bytes": len(jpeg), "sha256": hashlib.sha256(jpeg).hexdigest(), "archive_url": url}
                    err = ArchiveError("拒绝非白名单地址")
                    err.request_sent = False
                    raise err

                with patch.object(collector.client, "cdx_pages", return_value=iter([])), \
                     patch.object(SourceClient, "download", _fake_download):
                    collector.downloads()

                post = collector.store.posts()[0]
                by_key = {m["key"]: m for m in post["media"]}
                self.assertEqual(by_key["scontent.cdninstagram.com/v/t51.2885-15/999_n.jpg"]["status"], "saved")
                self.assertEqual(by_key["scontent.cdninstagram.com/v/t51.2885-15/999_n.jpg"]["source"], "live_cdn")
                self.assertEqual(by_key["evil.example.com/not-ig.jpg"]["status"], "missing")
                self.assertEqual(by_key["evil.example.com/not-ig.jpg"]["error_kind"], "not_indexed")
            finally:
                collector.store.close()


class StorageWebAndTaskHardeningTests(unittest.TestCase):
    def test_copy_verified_checks_target_parent_space_not_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_dir = Path(tmp) / "src"
            dst_dir = Path(tmp) / "dst" / "nested"
            src_dir.mkdir()
            src = src_dir / "blob.bin"
            data = b"verified-content"
            src.write_bytes(data)
            sha = hashlib.sha256(data).hexdigest()
            checked_paths = []

            def _record_space(path, needed):
                checked_paths.append(Path(path))

            with patch("shiguangji.storage.cloud_backup.require_space", side_effect=_record_space):
                self.assertTrue(copy_verified(src, dst_dir / "blob.bin", sha, lambda: None))
            self.assertEqual(checked_paths, [dst_dir])

    def test_cloud_backup_execute_kills_child_when_terminate_wait_times_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "collections"
            base.mkdir()
            cloud = CloudBackup(base)
            cloud.stopped.set()

            class _HungChild:
                returncode = None

                def __init__(self):
                    self.terminated = False
                    self.killed = False
                    self.wait_calls = 0

                def poll(self):
                    return None if not self.killed else -9

                def terminate(self):
                    self.terminated = True

                def kill(self):
                    self.killed = True

                def wait(self, timeout=None):
                    self.wait_calls += 1
                    if self.wait_calls == 1:
                        raise subprocess.TimeoutExpired("cmd", timeout)
                    return -9

            child = _HungChild()
            with patch("shiguangji.storage.cloud_backup.subprocess.Popen", return_value=child):
                res = cloud.execute({"enabled": True, "destination": str(Path(tmp) / "remote"), "library_id": "lib-1", "cleanup_local": False}, cloud.generation)
            self.assertFalse(res)
            self.assertTrue(child.terminated)
            self.assertTrue(child.killed)

    def test_make_zip_removes_partial_zip_file_on_write_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            folder = base / "alice"
            folder.mkdir()
            manifest = {"schema": 1, "username": "alice", "posts": [], "counts": {"posts": 0}}
            (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (folder / "media").mkdir()
            (folder / "media" / "pic.jpg").write_bytes(b"\xff\xd8\xff\xd9")

            with patch("zipfile.ZipFile.write", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    make_zip(folder)

            part = base / "alice-合集.zip.part"
            self.assertFalse(part.exists())

    def test_delete_collection_invalidates_recent_new_files_count_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "collections"
            folder = base / "alice"
            (folder / "media").mkdir(parents=True)
            (folder / "manifest.json").write_text(json.dumps({"username": "alice", "posts": []}), encoding="utf-8")
            (folder / "media" / "a.jpg").write_bytes(b"\xff\xd8\xff\xd9")
            record_recent_new_files(base, "alice", [{"path": "media/a.jpg", "kind": "image", "bytes": 4}])
            self.assertEqual(recent_new_files_count(base), 1)
            delete_collection(base, "alice")
            self.assertEqual(recent_new_files_count(base), 0)

    def test_dedupe_new_files_collapses_video_cover_and_duplicate_image(self):
        sha = "c" * 64
        items = [
            {"path": "media/v1.mp4", "kind": "video", "asset_key": "ext_tw_video/101", "bytes": 5000},
            {"path": "media/c1.jpg", "kind": "image", "is_cover": True, "asset_key": "ext_tw_video/101", "bytes": 400},
            {"path": "media/p1.jpg", "kind": "image", "sha256": sha, "bytes": 1200},
            {"path": "media/p2.jpg", "kind": "image", "sha256": sha, "bytes": 1200},
        ]
        deduped = dedupe_new_files("alice", items)
        self.assertEqual([i["path"] for i in deduped], ["media/v1.mp4", "media/p1.jpg"])

    def test_send_file_closes_keepalive_connection_when_file_truncates_mid_stream(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "shrink.jpg"
            target.write_bytes(b"abcdefghij")

            class _FakeHandler:
                def __init__(self):
                    self.headers = {}
                    self.wfile = io.BytesIO()
                    self.close_connection = False

                def send_response(self, code):
                    self.code = code

                def headers_common(self):
                    pass

                def send_header(self, k, v):
                    pass

                def end_headers(self):
                    pass

            handler = _FakeHandler()
            short_stream = io.BytesIO(b"abc")
            with patch.object(Path, "open", return_value=short_stream):
                send_file(handler, target, "image/jpeg")
            self.assertTrue(handler.close_connection)

    def test_task_service_storage_low_remains_paused_even_if_queue_save_raises_oserror(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "collections"
            base.mkdir()
            service = TaskService(base, collector_for=lambda *a, **kw: None, options_for=lambda h, o: o)
            with patch.object(service, "collect_batches", side_effect=StorageLow("磁盘剩余空间不足")), \
                 patch.object(service.task_queue(), "pause", side_effect=OSError("No space left on device")):
                service._worker_body("alice", {"mode": "full"})
            self.assertEqual(service.job["status"], "paused")
            self.assertEqual(service.job["batch"]["stop_code"], "storage_low")
            self.assertEqual(service.task_queue().data["state"], "paused")
            self.assertEqual(service.task_queue().data["reason"], "storage_low")


if __name__ == "__main__":
    unittest.main()
