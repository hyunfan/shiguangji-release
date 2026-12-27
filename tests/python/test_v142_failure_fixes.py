"""Regression tests for v1.42.0: mirror_archives SQLite schema fix, failure isolation, Keep-Alive & HTTP/1.1."""
from __future__ import annotations

import http.client
import io
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from shiguangji.collect.mirror_archives import _discover_wayback_mirrors, discover_mirror_archives
from shiguangji.collect.run_budget import RunLimit
from shiguangji.core.core_errors import ArchiveError, Cancelled
from shiguangji.sources.cancellation import KeepAliveHTTPSHandler
from shiguangji.sources.retry_policy import DeferredRequest, RetryPolicy
from shiguangji.storage.collection_store import Store
from shiguangji.web.handler import LocalHandler, LocalServer


class _FakeMirrorClient:
    def __init__(self, *, cdx_map=None, text_map=None, fail_cdx=None):
        self.cdx_map = cdx_map or {}
        self.text_map = text_map or {}
        self.fail_cdx = fail_cdx
        self.attempts = 3
        self.cdx_calls = []
        self.text_calls = []

    def check(self):
        return None

    def cdx_pages(self, query_url, match="prefix"):
        self.cdx_calls.append(query_url)
        if self.fail_cdx is not None:
            raise self.fail_cdx
        yield self.cdx_map.get(query_url, []), ""

    def text(self, url):
        self.text_calls.append(url)
        return self.text_map.get(url, "")


class _FakeCollector:
    def __init__(self, folder: Path, handle: str, client):
        self.folder = folder
        self.handle = handle
        self.client = client
        self.store = Store(folder, handle)
        self.retry_policy = RetryPolicy(folder / "retry.json")
        self.stop = threading.Event()
        self.budget = None
        self.identity = {"username": handle, "aliases": []}
        self.options = {"multi_source": True, "mode": "full", "common_crawl": False}
        self.logs = []
        self.checkpoints = []

    def setting(self, key, value=None):
        if value is not None:
            self.store.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))
            self.store.db.commit()
            return value
        row = self.store.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else ""

    def log(self, message):
        self.logs.append(message)

    def checkpoint(self, status):
        self.checkpoints.append(status)


class MirrorArchivesSQLiteAndIsolationTests(unittest.TestCase):
    def test_discover_wayback_mirrors_uses_real_queries_updated_column_and_caches_24h(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "alice"
            folder.mkdir()
            orig_url = "https://api.fxtwitter.com/alice/status/9001"
            replay_url = f"https://web.archive.org/web/20250101000000id_/{orig_url}"
            fx_json = (
                '{"tweet":{"id_str":"9001","text":"mirror recovered",'
                '"author":{"screen_name":"alice"},'
                '"media":{"all":[{"type":"photo","url":"https://pbs.twimg.com/media/MirPic1.jpg"}]}}}'
            )
            client = _FakeMirrorClient(
                cdx_map={
                    "api.fxtwitter.com/alice/status/": [
                        {"timestamp": "20250101000000", "original": orig_url, "mimetype": "application/json", "statuscode": "200", "digest": "d1"}
                    ]
                },
                text_map={replay_url: fx_json},
            )
            collector = _FakeCollector(folder, "alice", client)
            try:
                discover_mirror_archives(collector)
                posts = {p["id"]: p for p in collector.store.posts()}
                self.assertIn("9001", posts)
                self.assertEqual(posts["9001"]["text"], "mirror recovered")
                self.assertTrue(any("MirPic1.jpg" in u for m in posts["9001"]["media"] for u in m["urls"]))
                first_call_count = len(client.cdx_calls)
                self.assertEqual(first_call_count, 7)

                # Second run within 24h must reuse queries.updated and make 0 new CDX calls
                discover_mirror_archives(collector)
                self.assertEqual(len(client.cdx_calls), first_call_count)
            finally:
                collector.store.close()

    def test_wayback_mirror_aborts_after_two_consecutive_network_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "bob"
            folder.mkdir()
            client = _FakeMirrorClient(fail_cdx=ArchiveError("timeout"))
            collector = _FakeCollector(folder, "bob", client)
            try:
                _discover_wayback_mirrors(collector, ["bob"])
                self.assertEqual(len(client.cdx_calls), 2)
            finally:
                collector.store.close()

    def test_wayback_mirror_aborts_immediately_on_deferred_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "carol"
            folder.mkdir()
            client = _FakeMirrorClient(fail_cdx=DeferredRequest(9999999999))
            collector = _FakeCollector(folder, "carol", client)
            try:
                _discover_wayback_mirrors(collector, ["carol"])
                self.assertEqual(len(client.cdx_calls), 1)
            finally:
                collector.store.close()

    def test_discover_mirror_archives_isolates_unexpected_errors_but_propagates_control_signals(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "dave"
            folder.mkdir()
            collector = _FakeCollector(folder, "dave", _FakeMirrorClient())
            try:
                with patch("shiguangji.collect.mirror_archives._discover_wayback_mirrors", side_effect=RuntimeError("boom")):
                    discover_mirror_archives(collector)
                self.assertTrue(any("boom" in line for line in collector.logs))

                for ctrl in (Cancelled(), RunLimit("budget", "hit")):
                    with patch("shiguangji.collect.mirror_archives._discover_wayback_mirrors", side_effect=ctrl):
                        with self.assertRaises(type(ctrl)):
                            discover_mirror_archives(collector)
            finally:
                collector.store.close()


class KeepAliveAndHandlerHardeningTests(unittest.TestCase):
    def test_keepalive_reused_connection_refreshes_socket_timeout(self):
        class _FakeSock:
            def __init__(self):
                self.timeouts = []

            def settimeout(self, t):
                self.timeouts.append(t)

        class _FakeConn:
            def __init__(self):
                self.sock = _FakeSock()
                self.timeout = 5

            def close(self):
                self.sock = None

        handler = KeepAliveHTTPSHandler()
        conn = _FakeConn()
        key = ("example.com", 443)
        handler._put(key, conn)
        got, reused = handler._get(key, 35)
        self.assertTrue(reused)
        self.assertIs(got, conn)
        self.assertEqual(conn.timeout, 35)
        self.assertEqual(conn.sock.timeouts, [35])

    def test_keepalive_retries_on_http_exception_from_stale_connection(self):
        handler = KeepAliveHTTPSHandler()
        calls = []

        class _FakeResp:
            status = 200
            reason = "OK"
            headers = {}
            will_close = True

            def isclosed(self):
                return True

            def read(self, amt=None):
                return b"ok"

            def close(self):
                pass

        class _StaleConn:
            sock = object()
            timeout = 20

            def request(self, *a, **kw):
                calls.append("stale")
                raise http.client.CannotSendRequest("stale")

            def close(self):
                self.sock = None

        class _FreshConn:
            sock = object()
            timeout = 20

            def request(self, *a, **kw):
                calls.append("fresh")

            def getresponse(self):
                return _FakeResp()

            def close(self):
                self.sock = None

        conns = [(_StaleConn(), True), (_FreshConn(), False)]
        handler._get = lambda _k, _t: conns.pop(0)
        from urllib.request import Request
        req = Request("https://example.com/test")
        req.timeout = 20
        info = handler.https_open(req)
        self.assertEqual(info.status, 200)
        self.assertEqual(calls, ["stale", "fresh"])
        info.close()

    def test_local_server_suppresses_disconnect_tracebacks(self):
        srv = object.__new__(LocalServer)
        buf = io.StringIO()
        with patch("sys.stderr", buf):
            try:
                raise ConnectionAbortedError(10053, "aborted")
            except ConnectionAbortedError:
                srv.handle_error(None, ("127.0.0.1", 12345))
        self.assertEqual(buf.getvalue(), "")
        self.assertEqual(LocalHandler.timeout, 30)


if __name__ == "__main__":
    unittest.main()
