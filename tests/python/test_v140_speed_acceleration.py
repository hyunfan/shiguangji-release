"""Tests for v1.40.0 speed accelerations: proxy keep-alive pooling, per-host pacing, bulk identity, disk hub cache, parallel pipelines, and HTTP/1.1 gzip/ETag."""
from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.request import Request

from shiguangji.collect.archive import Collector
from shiguangji.media.media_recovery import RecoveryEngine
from shiguangji.platforms.account_identity import Catalog, _SNAP_CACHE, snapshots_bulk
from shiguangji.platforms.extractor import blank_post, media_item
from shiguangji.sources.archive_http import Client
from shiguangji.sources.cancellation import KeepAliveHTTPSHandler, build_http_opener
from shiguangji.sources.source_http import SourceClient
from shiguangji.storage.media_hub import (
    DISK_INDEX_NAME,
    _COLLECTION_CACHE,
    _DISK_LOADED,
    _SNAPSHOT_CACHE,
    invalidate_media_hub,
    query_media_hub,
)
from test_media_fixtures import PNG


class TransportAccelerationTests(unittest.TestCase):
    def test_keep_alive_handler_recognizes_http_proxy_tunnel_key(self):
        handler = KeepAliveHTTPSHandler()
        req = Request("https://pbs.twimg.com/media/abc.jpg?name=orig")
        req.set_proxy("127.0.0.1:7890", "https")
        req._tunnel_host = "pbs.twimg.com"
        key, selector = handler._pool_key_and_selector(req)
        self.assertEqual(key, ("127.0.0.1", 7890, "pbs.twimg.com", 443))
        self.assertEqual(selector, "/media/abc.jpg?name=orig")
        # Direct HTTPS request keeps 2-tuple key
        direct_req = Request("https://web.archive.org/cdx/search/cdx?url=x")
        dkey, dsel = handler._pool_key_and_selector(direct_req)
        self.assertEqual(dkey, ("web.archive.org", 443))
        self.assertEqual(dsel, "/cdx/search/cdx?url=x")
        # Opener with http:// proxy includes KeepAliveHTTPSHandler
        opener = build_http_opener(KeepAliveHTTPSHandler(), "http://127.0.0.1:7890")
        self.assertTrue(any(isinstance(h, KeepAliveHTTPSHandler) for h in opener.handlers))

    def test_source_client_per_host_independent_pacing_and_adaptive_backoff(self):
        sc = SourceClient(delay=0.8)
        self.assertLessEqual(sc._base_delay_for("pbs.twimg.com"), 0.05)
        self.assertLessEqual(sc._base_delay_for("video.twimg.com"), 0.05)
        self.assertLessEqual(sc._base_delay_for("api.fxtwitter.com"), 0.25)
        self.assertGreaterEqual(sc._base_delay_for("index.commoncrawl.org"), 0.5)
        # Reserving a slot on fxtwitter must not delay pbs.twimg.com
        self.assertEqual(sc._reserve_slot("api.fxtwitter.com"), 0.0)
        self.assertEqual(sc._reserve_slot("pbs.twimg.com"), 0.0)
        # Transient failure backs off only that host; success decays back
        sc._note_host_result("pbs.twimg.com", False)
        backed = sc._host_delay["pbs.twimg.com"]
        self.assertGreater(backed, sc._base_delay_for("pbs.twimg.com"))
        sc._note_host_result("pbs.twimg.com", True)
        self.assertLess(sc._host_delay["pbs.twimg.com"], backed)
        # delay=0 keeps zero wait for unit tests
        zero = SourceClient(delay=0)
        self.assertEqual(zero._reserve_slot("pbs.twimg.com"), 0.0)
        self.assertEqual(zero._reserve_slot("pbs.twimg.com"), 0.0)

    def test_archive_client_adaptive_pacing(self):
        c = Client(delay=1.2)
        self.assertLessEqual(c._adaptive_delay, 0.35)
        c._note_result(False)
        self.assertGreaterEqual(c._adaptive_delay, 1.2)
        high = c._adaptive_delay
        c._note_result(True)
        self.assertLess(c._adaptive_delay, high)
        c0 = Client(delay=0)
        self.assertEqual(c0._reserve_slot(), 0.0)


class BulkIdentityTests(unittest.TestCase):
    def test_snapshots_bulk_matches_catalog_snapshot_exactly(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cat = Catalog(base)
            try:
                cat.record_pairs("alice", "s1.txt", [("1001", "alice", "json"), ("1001", "oldalice", "json")], "20200101000000", "https://twitter.com/alice")
                cat.record_pairs("bob", "s2.txt", [("2002", "bob", "json"), ("2002", "sharedname", "json"), ("3003", "sharedname", "json")], "20210101000000", "https://twitter.com/bob")
                cat.choice("alice", "candname", "candidate")
                cat.choice("bob", "sharedname", "excluded")
                with cat.db:
                    cat.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)",
                                   ("alias_search:alice", json.dumps({"state": "completed", "checked_items": 5})))
                handles = ["alice", "bob", "ghost"]
                expected = {h: cat.snapshot(h) for h in handles}
            finally:
                cat.close()
            _SNAP_CACHE.clear()
            actual = snapshots_bulk(base, handles)
            self.assertEqual(actual, expected)
            # Second call hits cache identically
            actual2 = snapshots_bulk(base, handles)
            self.assertEqual(actual2, expected)


class MediaHubDiskIndexTests(unittest.TestCase):
    def test_disk_index_persists_reloads_and_invalidates_on_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            folder = base / "alice"
            (folder / "media").mkdir(parents=True)
            (folder / "media" / "p1.png").write_bytes(PNG)
            manifest = {
                "username": "alice",
                "status": "complete",
                "updated_at": "2026-12-27T00:00:00Z",
                "counts": {"posts": 1, "missing_media": 0},
                "posts": [{
                    "id": "10",
                    "created_at": "2026-01-01T00:00:00Z",
                    "text": "first",
                    "media": [{
                        "key": "pbs.twimg.com/media/P1.png",
                        "kind": "image",
                        "status": "saved",
                        "urls": ["https://pbs.twimg.com/media/P1.png"],
                        "path": "media/p1.png",
                        "bytes": len(PNG),
                        "sha256": hashlib.sha256(PNG).hexdigest(),
                        "source": "wayback",
                    }],
                }],
            }
            mpath = folder / "manifest.json"
            mpath.write_text(json.dumps(manifest), encoding="utf-8")

            r1 = query_media_hub(base)
            self.assertEqual(r1["summary"]["total_media"], 1)
            self.assertTrue((base / DISK_INDEX_NAME).is_file())

            # Simulate cold process start loading from .media-hub-index.json
            _COLLECTION_CACHE.clear()
            _DISK_LOADED.clear()
            _SNAPSHOT_CACHE.clear()
            r2 = query_media_hub(base)
            self.assertEqual(r2["summary"]["total_media"], 1)

            # Mutate manifest + invalidate -> immediately reflects 2nd file
            (folder / "media" / "p2.png").write_bytes(PNG + b"extra")
            manifest["posts"][0]["media"].append({
                "key": "pbs.twimg.com/media/P2.png",
                "kind": "image",
                "status": "saved",
                "urls": ["https://pbs.twimg.com/media/P2.png"],
                "path": "media/p2.png",
                "bytes": len(PNG) + 5,
                "sha256": hashlib.sha256(PNG + b"extra").hexdigest(),
                "source": "live_cdn",
            })
            mpath.write_text(json.dumps(manifest), encoding="utf-8")
            invalidate_media_hub(base)
            r3 = query_media_hub(base)
            self.assertEqual(r3["summary"]["total_media"], 2)


class ParallelPipelineTests(unittest.TestCase):
    def test_cross_post_parallel_pass1_recovers_all_posts(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            c = Collector("alice", {"multi_source": True, "common_crawl": False, "public_mirrors": False}, base=base)
            try:
                posts = []
                for idx in range(6):
                    p = blank_post(str(500 + idx), "alice")
                    p["media"] = [media_item(f"https://pbs.twimg.com/media/Par{idx}.png")]
                    posts.append(p)
                c.store.put_posts(posts)

                active_threads = set()
                lock = threading.Lock()

                class ParallelFakeHttp:
                    _parallel_safe = True
                    requests = 0

                    def check(self):
                        pass

                    def fetch(self, *args, **kwargs):
                        return b"", {}

                    def download(self, url, dest, max_bytes):
                        with lock:
                            active_threads.add(threading.current_thread().ident)
                            self.requests += 1
                        time.sleep(0.02)
                        out = dest.with_suffix(".png")
                        out.parent.mkdir(parents=True, exist_ok=True)
                        out.write_bytes(PNG)
                        return {"file": out, "bytes": len(PNG), "sha256": hashlib.sha256(PNG).hexdigest(), "archive_url": url}

                engine = RecoveryEngine(c, http=ParallelFakeHttp())
                engine.run()
                self.assertEqual(engine.stats["recovered"], 6)
                self.assertGreaterEqual(len(active_threads), 2)
                saved_posts = c.store.posts()
                self.assertEqual(sum(m["status"] == "saved" for p in saved_posts for m in p["media"]), 6)
            finally:
                c.store.close()
                c.identities.close()


class Http11GzipAndEtagTests(unittest.TestCase):
    def test_server_supports_gzip_json_and_file_etag_304(self):
        import http.client
        import app as app_mod
        from shiguangji.web.handler import LocalServer

        with tempfile.TemporaryDirectory() as tmp:
            old_base = app_mod.TASKS.base
            app_mod.TASKS.base = Path(tmp)
            server = LocalServer(("127.0.0.1", 0), app_mod.Handler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                # 1) Request static file, check ETag & 304 over same keep-alive HTTP/1.1 connection
                conn.request("GET", "/static/style.css", headers={"Host": f"127.0.0.1:{port}"})
                r1 = conn.getresponse()
                body1 = r1.read()
                self.assertEqual(r1.status, 200)
                etag = r1.getheader("ETag")
                self.assertTrue(etag)
                self.assertGreater(len(body1), 100)

                conn.request("GET", "/static/style.css", headers={"Host": f"127.0.0.1:{port}", "If-None-Match": etag})
                r2 = conn.getresponse()
                body2 = r2.read()
                self.assertEqual(r2.status, 304)
                self.assertEqual(body2, b"")

                # 2) Large JSON response (>= 8KB) with Accept-Encoding: gzip returns gzipped JSON
                for idx in range(30):
                    folder = Path(tmp) / f"user{idx:02d}"
                    folder.mkdir()
                    (folder / "manifest.json").write_text(json.dumps({
                        "username": f"user{idx:02d}", "status": "complete",
                        "updated_at": "2026-12-27T00:00:00Z",
                        "counts": {"posts": 1, "media": 0, "saved": 0, "missing": 0}, "posts": [],
                    }), encoding="utf-8")
                conn.request("GET", "/api/collections", headers={"Host": f"127.0.0.1:{port}", "Accept-Encoding": "gzip"})
                r3 = conn.getresponse()
                raw3 = r3.read()
                self.assertEqual(r3.status, 200)
                self.assertEqual(r3.getheader("Content-Encoding"), "gzip")
                parsed = json.loads(gzip.decompress(raw3).decode("utf-8"))
                self.assertEqual(len(parsed), 30)
                conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                app_mod.TASKS.base = old_base


if __name__ == "__main__":
    unittest.main()
