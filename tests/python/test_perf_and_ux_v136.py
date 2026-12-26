"""Tests for v1.36.0 performance, dead-account circuit breaker, recent saved media, disk usage, and open folder."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shiguangji.collect.archive import Collector
from shiguangji.core.core_errors import ArchiveError
from shiguangji.media.media_recovery import RecoveryEngine
from shiguangji.platforms.account_identity import Catalog
from shiguangji.sources.public_sources import discover
from shiguangji.storage.collection_store import Store
from shiguangji.storage.recent_new_files import read_recent_saved_media
from shiguangji.storage.storage_service import StorageService
from shiguangji.web import routes_post

PID = '1467033705218666496'
TS = '20240101000000'


class PerformanceAndRecoveryV136Tests(unittest.TestCase):
    def test_identity_scan_caches_unchanged_folders_and_rescan_on_new_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            catalog = Catalog(base)
            store = Store(base / 'alice', 'alice')
            try:
                url1 = 'https://twitter.com/alice/status/1'
                name1 = hashlib.sha256((TS + url1).encode()).hexdigest()[:24] + '.txt'
                (store.folder / 'raw').mkdir(exist_ok=True)
                (store.folder / 'raw' / name1).write_text(
                    '<article data-screen-name="alice" data-user-id="123" data-tweet-id="1"></article>', encoding='utf-8')
                store.db.execute('INSERT INTO captures VALUES(?,?,?,?,?,?)', (TS, url1, 'text/html', '-', 'done', ''))
                store.db.commit()

                first = catalog.scan()
                self.assertEqual(first, {'processed': 1, 'remaining': 0})
                with patch('shiguangji.platforms.account_identity.sqlite3.connect', side_effect=AssertionError('should skip unchanged folder')):
                    second = catalog.scan()
                self.assertEqual(second, {'processed': 0, 'remaining': 0})
                url2 = 'https://twitter.com/alice/status/2'
                name2 = hashlib.sha256((TS + url2).encode()).hexdigest()[:24] + '.txt'
                (store.folder / 'raw' / name2).write_text(
                    '<article data-screen-name="oldalice" data-user-id="123" data-tweet-id="2"></article>', encoding='utf-8')
                store.db.execute('INSERT INTO captures VALUES(?,?,?,?,?,?)', (TS, url2, 'text/html', '-', 'done', ''))
                store.db.commit()
                third = catalog.scan()
                self.assertEqual(third, {'processed': 1, 'remaining': 0})
                self.assertEqual(catalog.snapshot('alice')['aliases'][0]['username'], 'oldalice')
            finally:
                store.close()
                catalog.close()

    def test_public_sources_fast_stop_short_circuits_on_fxtwitter_404_and_hit(self):
        post = {'id': PID, 'username': 'alice', 'content_reason': ''}
        calls = []

        def fetch_404(url, limit, headers=None):
            calls.append(url)
            return json.dumps({'code': 404}).encode(), {'url': url, 'content_type': 'application/json'}

        result = discover(post, fetch_404, lambda: None, lambda _: None, enable_mirrors=True, fast_stop=True)
        self.assertEqual(result, [])
        self.assertEqual(len(calls), 1)
        self.assertIn('api.fxtwitter.com', calls[0])

        hit_calls = []

        def fetch_hit(url, limit, headers=None):
            hit_calls.append(url)
            payload = {'code': 200, 'tweet': {'id': PID, 'author': {'screen_name': 'alice'},
                                              'media': {'photos': [{'url': 'https://pbs.twimg.com/media/fast.jpg'}]}}}
            return json.dumps(payload).encode(), {'url': url, 'content_type': 'application/json'}

        found = discover({'id': PID, 'username': 'alice', 'content_reason': ''}, fetch_hit, lambda: None, lambda _: None,
                         enable_mirrors=True, fast_stop=True)
        self.assertEqual(len(found), 1)
        self.assertEqual(len(hit_calls), 1)
        self.assertIn('api.fxtwitter.com', hit_calls[0])

    def test_dead_account_circuit_breaker_skips_live_mirrors_after_8_misses(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            collector = Collector('ghost', {'mode': 'rescue', 'public_mirrors': True, 'common_crawl': False}, base=base)
            try:
                for idx in range(10):
                    pid = str(10000 + idx)
                    collector.store.save_post({
                        'id': pid, 'username': 'ghost', 'url': f'https://x.com/ghost/status/{pid}',
                        'created_at': '2024-01-01T00:00:00Z', 'date_source': 'page', 'text': 'hi',
                        'text_source': 'page', 'content_status': 'full', 'captures': [],
                        'media': [{'key': f'pbs.twimg.com/media/p{idx}.jpg', 'kind': 'image', 'status': 'missing',
                                   'path': '', 'urls': [f'https://pbs.twimg.com/media/p{idx}.jpg']}],
                    })
                discover_calls = []

                def fake_discover(post, fetch, check, log, enable_mirrors=False):
                    discover_calls.append(post['id'])
                    post.setdefault('source_checks', {})['fxtwitter'] = {'source': 'fxtwitter', 'status': 'not_found'}
                    return []

                class DummyHttp:
                    requests = 0
                    def check(self): pass
                    def fetch(self, *a, **k): raise ArchiveError('404')
                    def download(self, *a, **k):
                        err = ArchiveError('404')
                        err.status = 404
                        raise err

                class DummyCC:
                    def lookup(self, *a, **k): return []

                class DummyArchived:
                    def discover_post(self, *a, **k): return [], ''
                    def media_candidates(self, *a, **k): return []

                engine = RecoveryEngine(collector, http=DummyHttp(), discover=fake_discover,
                                        common_crawl=DummyCC(), archived_sources=DummyArchived())
                engine.archived_config = lambda p, m: []
                engine.archived_metadata = lambda p, m: []
                engine.archive_media = lambda p, m: False
                engine.cc_recover = lambda p, m: False
                engine.run()
                self.assertEqual(len(discover_calls), 8)
                self.assertTrue(engine.live_mirror_disabled)
            finally:
                collector.store.close()
                collector.identities.close()

    def test_secondary_cdx_host_uses_single_attempt_and_preserves_wayback_host_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            observed = []

            class FakeClient:
                attempts = 3
                def check(self): pass
                def cdx_pages(self, url, match='prefix', resume=''):
                    observed.append((url, self.attempts))
                    if url.startswith('m.x.com/'):
                        collector.retry_policy.data.setdefault('hosts', {})['web.archive.org'] = {'count': 3, 'until': 9999999999}
                        raise ArchiveError('HTTP Error 503')
                    return iter([([], '')])

            collector = Collector('alice', {'mode': 'full'}, base=base, client=FakeClient())
            try:
                collector.index()
                by_host = dict(observed)
                self.assertEqual(by_host['twitter.com/alice'], 3)
                self.assertEqual(by_host['x.com/alice'], 3)
                self.assertEqual(by_host['m.x.com/alice'], 1)
                self.assertEqual(collector.client.attempts, 3)
                self.assertNotIn('web.archive.org', collector.retry_policy.data.get('hosts', {}))
            finally:
                collector.store.close()
                collector.identities.close()


class RecentSavedDiskUsageAndOpenFolderTests(unittest.TestCase):
    def test_recent_saved_media_orders_by_mtime_and_enriches_from_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for handle, fname, content, offset, pid, text in [
                ('alice', 'old.jpg', b'1234', -200, '101', 'alice old'),
                ('bob', 'newest.mp4', b'12345678', 0, '202', 'bob clip'),
            ]:
                folder = base / handle
                (folder / 'media').mkdir(parents=True)
                fpath = folder / 'media' / fname
                fpath.write_bytes(content)
                t = 1700000000 + offset
                os.utime(fpath, (t, t))
                (folder / 'manifest.json').write_text(json.dumps({
                    'username': handle,
                    'posts': [{'id': pid, 'text': text, 'created_at': '2024-05-01T00:00:00Z',
                               'media': [{'path': 'media/' + fname, 'source': 'live_cdn'}]}],
                }), encoding='utf-8')
            res = read_recent_saved_media(base, limit=10)
            self.assertEqual(res['total'], 2)
            self.assertEqual([it['handle'] for it in res['items']], ['bob', 'alice'])
            self.assertEqual(res['items'][0]['kind'], 'video')
            self.assertEqual(res['items'][0]['post_id'], '202')
            self.assertEqual(res['items'][0]['text'], 'bob clip')
            self.assertEqual(res['items'][1]['kind'], 'image')

    def test_storage_service_disk_usage_reports_breakdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'collections'
            (base / 'alice' / 'media').mkdir(parents=True)
            (base / 'alice' / 'raw').mkdir(parents=True)
            (base / 'alice' / 'media' / 'a.jpg').write_bytes(b'x' * 500)
            (base / 'alice' / 'raw' / 'r.txt.gz').write_bytes(b'y' * 200)
            (base / 'alice-合集.zip').write_bytes(b'z' * 300)
            backups = base.parent / 'collections-backups'
            backups.mkdir()
            (backups / 'obj').write_bytes(b'b' * 400)
            svc = StorageService(base)
            usage = svc.disk_usage()
            self.assertEqual(usage['media_bytes'], 500)
            self.assertEqual(usage['raw_bytes'], 200)
            self.assertEqual(usage['zip_bytes'], 300)
            self.assertEqual(usage['collections_bytes'], 1000)
            self.assertEqual(usage['backup_bytes'], 400)
            self.assertEqual(usage['total_bytes'], 1400)
            self.assertEqual(usage['files'], 4)

    def test_open_folder_validates_target_and_opens_media_subdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / 'alice' / 'media').mkdir(parents=True)
            opened = []

            class DummyEnv:
                class TASKS:
                    pass
            DummyEnv.TASKS.base = base

            with patch.object(routes_post.os, 'name', 'nt'), patch.object(routes_post.os, 'startfile', opened.append, create=True):
                payload, code = routes_post.open_folder(DummyEnv, {'username': 'alice', 'media': True})
                self.assertEqual(code, 200)
                self.assertTrue(payload['ok'])
                self.assertEqual(Path(opened[0]).resolve(), (base / 'alice' / 'media').resolve())
                with self.assertRaises(ValueError):
                    routes_post.open_folder(DummyEnv, {'username': 'missing_user'})


if __name__ == '__main__':
    unittest.main()
