"""Tests for v1.37.0 Common Crawl catalog disk cache, parallel live HLS downloads, and new-files ZIP export."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from shiguangji.media import hls_recovery
from shiguangji.sources.commoncrawl_source import COLLECTIONS_URL, CommonCrawlSource
from shiguangji.storage.recent_new_files import record_recent_new_files
from shiguangji.web import routes_get


class CommonCrawlCacheTests(unittest.TestCase):
    def test_catalog_caches_to_disk_and_skips_second_network_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            calls = []

            def fetch(url, limit, headers=None):
                calls.append(url)
                if url == COLLECTIONS_URL:
                    return json.dumps([{'id': 'CC-MAIN-2024-10'}, {'id': 'CC-MAIN-2024-18'}]).encode(), {'url': url}
                return b'', {'url': url}

            post = {'created_at': '2024-03-01T00:00:00Z', 'captures': []}
            src1 = CommonCrawlSource(fetch, cache_dir=cache_dir)
            idx1 = src1._indexes(post)
            self.assertEqual(calls, [COLLECTIONS_URL])
            self.assertEqual(set(idx1), {'CC-MAIN-2024-10', 'CC-MAIN-2024-18'})
            self.assertTrue((cache_dir / '.cc-collections-cache.json').is_file())

            # Second instance with fresh memory cache must read from disk cache without hitting network
            from shiguangji.sources import commoncrawl_source
            commoncrawl_source._MEM_CATALOG.clear()
            calls2 = []
            src2 = CommonCrawlSource(lambda *a, **k: calls2.append(a) or (b'', {}), cache_dir=cache_dir)
            idx2 = src2._indexes(post)
            self.assertEqual(calls2, [])
            self.assertEqual(idx2, idx1)


class ParallelHlsDownloadTests(unittest.TestCase):
    def test_live_hls_downloads_4_plus_segments_and_flushes_ledger_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            settings = {}

            class DummyCollector:
                def __init__(self):
                    self.folder = folder
                    self.logs = []
                    self.client = self
                def check(self): pass
                def log(self, msg): self.logs.append(msg)
                def setting(self, key, value=None):
                    if value is not None:
                        settings[key] = value
                    return settings.get(key, '')

            class FakeResp:
                def __init__(self, url, payload):
                    self.url = url
                    self.headers = {'Content-Length': str(len(payload))}
                    self._payload = payload
                    self._read = False
                def read(self, n=-1):
                    if self._read:
                        return b''
                    self._read = True
                    return self._payload
                def __enter__(self): return self
                def __exit__(self, *a): return False

            ts_packet = b'\x47' + b'\x00' * 187

            class DummyHttp:
                def check(self): pass
                def open(self, url): return FakeResp(url, ts_packet)

            anchor = 'https://video.twimg.com/ext_tw_video/123456/pl/master.m3u8'
            segments = [(f'https://video.twimg.com/ext_tw_video/123456/pl/seg{i}.ts', 2.0) for i in range(6)]
            playlist = {'segments': segments, 'initial': None, 'duration': 12.0}
            collector = DummyCollector()
            cache = hls_recovery._SegmentCache(collector, DummyHttp(), anchor)
            total, sources, local_playlists, expected = hls_recovery._write_tracks(
                collector, cache, anchor, '', playlist, 10 * 1024 * 1024)
            self.assertEqual(total, 6 * len(ts_packet))
            self.assertEqual(len(sources), 6)
            self.assertEqual(expected, 12.0)
            self.assertEqual(int(settings.get('hls_segments', '0')), 6)
            self.assertTrue((cache.folder / 'segments.json').is_file())
            self.assertTrue(local_playlists[0].is_file())


class DownloadNewFilesZipTests(unittest.TestCase):
    def test_download_new_files_zip_filters_by_mode_kind_and_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for handle, files in [('alice', [('media/a.jpg', b'JPGDATA'), ('media/b.mp4', b'MP4DATA')]),
                                  ('bob', [('media/c.jpg', b'BOBJPG')])]:
                (base / handle / 'media').mkdir(parents=True)
                for rel, content in files:
                    (base / handle / rel).write_bytes(content)
                (base / handle / 'manifest.json').write_text(json.dumps({
                    'username': handle, 'status': 'complete', 'updated_at': '2026-12-26T00:00:00Z',
                    'counts': {'posts': 1, 'saved': len(files)}, 'posts': [],
                    'last_run': {'new_media_files': [
                        {'path': rel, 'kind': 'video' if rel.endswith('.mp4') else 'image'} for rel, _ in files
                    ]},
                }), encoding='utf-8')
            record_recent_new_files(base, 'alice', [
                {'path': 'media/a.jpg', 'kind': 'image'}, {'path': 'media/b.mp4', 'kind': 'video'}
            ])
            record_recent_new_files(base, 'bob', [{'path': 'media/c.jpg', 'kind': 'image'}])

            import threading
            class DummyTasks:
                def __init__(self):
                    self.base = base
                    self.lock = threading.RLock()
                    self.job = {'running': False, 'username': '', 'new_files_list': []}

            class DummyEnv:
                TASKS = DummyTasks()

            captured = {}

            class DummyHandler:
                def __init__(self, path):
                    self.path = path
                def json(self, payload, status=200):
                    return {'json': payload, 'status': status}
                def file(self, path, attachment=None, mime=None):
                    with zipfile.ZipFile(path, 'r') as zf:
                        captured['names'] = sorted(zf.namelist())
                        captured['data'] = {n: zf.read(n) for n in zf.namelist()}
                    captured['attachment'] = attachment
                    return {'ok': True}

            # Single-account filtered to videos only
            res = routes_get.download_new_files(DummyHandler('/api/download-new-files?mode=single&handle=alice&kind=video'), DummyEnv, '/api/download-new-files')
            self.assertEqual(res, {'ok': True})
            self.assertEqual(captured['attachment'], 'alice-new-files.zip')
            self.assertEqual(captured['names'], ['b.mp4'])
            self.assertEqual(captured['data']['b.mp4'], b'MP4DATA')

            # Cross-account recent filtered to images only
            res2 = routes_get.download_new_files(DummyHandler('/api/download-new-files?mode=recent&kind=image'), DummyEnv, '/api/download-new-files')
            self.assertEqual(res2, {'ok': True})
            self.assertEqual(captured['attachment'], 'shiguangji-recent-new-files.zip')
            self.assertEqual(captured['names'], ['alice/a.jpg', 'bob/c.jpg'])


if __name__ == '__main__':
    unittest.main()
