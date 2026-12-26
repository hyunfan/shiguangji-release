"""Tests for v1.34.0 newly recovered media file tracking, batch accumulation and API exposure."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shiguangji.collect.archive import Collector
from shiguangji.collect.instagram_archive import InstagramCollector
from shiguangji.media.media_inventory import new_media_records
from shiguangji.storage.collection_export import export_collection
from shiguangji.storage.collection_reader import read_summary
from shiguangji.storage.collection_store import Store
from shiguangji.storage.recent_new_files import read_recent_new_files, recent_new_files_count, record_recent_new_files
from shiguangji.tasks.job_state import read_job, write_job
from shiguangji.tasks.task_service import TaskService


def _sample_posts():
    return [
        {
            'id': '100',
            'shortcode': '',
            'created_at': '2024-01-01T10:00:00Z',
            'text': 'first   post  text',
            'media': [
                {'kind': 'image', 'status': 'saved', 'path': 'media/p1.jpg', 'bytes': 12345, 'source': 'live_cdn',
                 'key': 'pbs.twimg.com/media/abc.jpg'},
                {'kind': 'image', 'status': 'saved', 'path': 'media/cover.jpg', 'bytes': 2345, 'source': 'wayback',
                 'key': 'pbs.twimg.com/ext_tw_video_thumb/777/pu/img/cover.jpg'},
            ],
        },
        {
            'id': '200',
            'shortcode': 'IG_CODE',
            'created_at': '2024-02-02T12:00:00Z',
            'text': 'second video post',
            'media': [
                {'kind': 'video', 'status': 'saved', 'path': 'media/v2.mp4', 'bytes': 987654, 'source': 'common_crawl'},
                {'kind': 'image', 'status': 'missing', 'path': 'media/not-saved.jpg'},
            ],
        },
    ]


class NewMediaRecordsTests(unittest.TestCase):
    def test_orders_newest_first_dedupes_and_filters_unsafe_paths(self):
        posts = _sample_posts()
        saved = ['media/p1.jpg', 'media/cover.jpg', 'media/../evil.jpg', 'https://x.com/a.jpg', 'media/v2.mp4', 'media/p1.jpg', 'media/not-saved.jpg']
        records = new_media_records(posts, saved, reused_paths={'media/cover.jpg'})
        self.assertEqual([r['path'] for r in records], ['media/v2.mp4', 'media/cover.jpg', 'media/p1.jpg'])
        self.assertEqual(records[0]['kind'], 'video')
        self.assertEqual(records[0]['shortcode'], 'IG_CODE')
        self.assertEqual(records[0]['source'], 'common_crawl')
        self.assertEqual(records[0]['bytes'], 987654)
        self.assertFalse(records[0]['is_cover'])
        self.assertEqual(records[1]['kind'], 'image')
        self.assertTrue(records[1]['is_cover'])
        self.assertTrue(records[1]['reused'])
        self.assertEqual(records[2]['text'], 'first post text')
        self.assertEqual(records[2]['source'], 'live_cdn')

    def test_job_state_round_trips_and_caps_new_files_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / '.job-state.json'
            items = [{'path': f'media/f{i}.jpg', 'kind': 'image'} for i in range(260)]
            job = {'username': 'alice', 'stage': 'done', 'status': 'complete', 'running': False,
                   'counts': {'posts': 1}, 'logs': [], 'new_files_list': items, 'new_files_total': 260}
            write_job(path, job)
            loaded = read_job(path)
            self.assertEqual(len(loaded['new_files_list']), 200)
            self.assertEqual(loaded['new_files_total'], 260)


class BatchAndFinalizerNewFilesTests(unittest.TestCase):
    def test_single_collector_checkpoint_populates_new_media_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            events = []
            collector = Collector('alice', {'mode': 'repair'}, progress=lambda **k: events.append(k), base=base)
            try:
                media_dir = collector.folder / 'media'
                media_dir.mkdir(exist_ok=True)
                (media_dir / 'new1.jpg').write_bytes(b'\xff\xd8\xff' + b'0' * 100)
                post = {
                    'id': '555', 'username': 'alice', 'url': 'https://x.com/alice/status/555',
                    'created_at': '2024-03-01T00:00:00Z', 'date_source': 'page', 'text': 'hello world',
                    'text_source': 'page', 'content_status': 'full', 'captures': [],
                    'media': [{'key': 'pbs.twimg.com/media/new1.jpg', 'kind': 'image', 'status': 'saved',
                               'path': 'media/new1.jpg', 'bytes': 103, 'source': 'live_cdn', 'urls': ['https://pbs.twimg.com/media/new1.jpg']}],
                }
                collector.store.save_post(post)
                collector.mark_saved(post['media'][0])
                collector.checkpoint('complete')
            finally:
                collector.store.close()
                collector.identities.close()

            manifest = json.loads((base / 'alice' / 'manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(manifest['last_run']['new_media_total'], 1)
            self.assertEqual(len(manifest['last_run']['new_media_files']), 1)
            self.assertEqual(manifest['last_run']['new_media_files'][0]['path'], 'media/new1.jpg')
            self.assertEqual(manifest['last_run']['new_media_files'][0]['post_id'], '555')
            summary = read_summary(base / 'alice')
            self.assertEqual(summary['last_run']['new_media_total'], 1)
            self.assertEqual(summary['last_run']['new_media_files'][0]['source'], 'live_cdn')
            self.assertTrue(any(e.get('new_files_total') == 1 and len(e.get('new_files_list', [])) == 1 for e in events))

    def test_instagram_checkpoint_populates_new_media_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            events = []
            collector = InstagramCollector('instagram--bob', {'mode': 'repair'}, progress=lambda **k: events.append(k), base=base)
            collector.initialize_store()
            try:
                (collector.folder / 'media').mkdir(parents=True, exist_ok=True)
                (collector.folder / 'media' / 'ig1.mp4').write_bytes(b'0' * 256)
                post = {
                    'id': '999', 'shortcode': 'ReelXYZ', 'username': 'bob', 'platform': 'instagram',
                    'url': 'https://www.instagram.com/reel/ReelXYZ/', 'created_at': '2024-04-01T00:00:00Z',
                    'date_source': 'page', 'text': 'ig reel', 'text_source': 'page', 'content_status': 'full', 'captures': [],
                    'media': [{'key': 'scontent/ig1.mp4', 'kind': 'video', 'status': 'saved',
                               'path': 'media/ig1.mp4', 'bytes': 256, 'source': 'wayback', 'urls': ['https://example.com/ig1.mp4']}],
                }
                collector.store.save_post(post)
                collector.budget.saved('media/ig1.mp4')
                manifest = collector.checkpoint('complete', full=False)
            finally:
                collector.store.close()
            self.assertEqual(manifest['last_run']['new_media_total'], 1)
            self.assertEqual(manifest['last_run']['new_media_files'][0]['shortcode'], 'ReelXYZ')
            self.assertTrue(any(e.get('new_files_total') == 1 for e in events))

    def test_multi_batch_accumulates_new_files_and_zero_batch_does_not_wipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            batch_calls = []

            class FakeCollector:
                index_ok = 2
                index_expected = 2

                def __init__(self, handle, options, progress, stop, base):
                    self.progress = progress
                    self.batch_num = len(batch_calls) + 1
                    batch_calls.append(self.batch_num)

                def run(self):
                    if self.batch_num == 1:
                        self.progress(
                            stage='media',
                            counts={'posts': 2, 'media': 3, 'saved': 2, 'parsed': 1, 'captures': 2, 'media_retry_pending': 1},
                            batch={'new_files': 2, 'reused_files': 0, 'requests': 10, 'max_requests': 200, 'stop_code': 'time_limit'},
                            new_files_list=[
                                {'path': 'media/b1_2.jpg', 'kind': 'image', 'post_id': '2'},
                                {'path': 'media/b1_1.jpg', 'kind': 'image', 'post_id': '1'},
                            ],
                            new_files_total=2,
                        )
                        return 'paused'
                    # Second batch finds 0 new files and finishes
                    self.progress(
                        stage='media',
                        counts={'posts': 2, 'media': 3, 'saved': 2, 'parsed': 2, 'captures': 2},
                        batch={'new_files': 0, 'reused_files': 0, 'requests': 5, 'max_requests': 200},
                        new_files_list=[],
                        new_files_total=0,
                    )
                    return 'partial'

            svc = TaskService(base, collector_for=lambda h: FakeCollector, options_for=lambda o: o)
            svc.job.update(running=True, username='alice', run_id='run-1', new_files_list=[], new_files_total=0)
            with patch('shiguangji.tasks.batch_runner.AUTO_REST_SECONDS', 0):
                svc.collect_batches('alice', {'auto_continue': True, 'mode': 'full', '_run_id': 'run-1'})

            self.assertEqual(len(batch_calls), 2)
            self.assertEqual([item['path'] for item in svc.job['new_files_list']], ['media/b1_2.jpg', 'media/b1_1.jpg'])
            self.assertEqual(svc.job['new_files_total'], 2)

    def test_result_finalizer_persists_zero_new_run_and_preserves_on_zip_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = Store(base / 'alice', 'alice')
            try:
                export_collection(store, 'partial', [], full=False,
                                  run_info={'new_media_files': [{'path': 'media/old.jpg', 'kind': 'image', 'post_id': '1'}], 'new_media_total': 1})
            finally:
                store.close()
            svc = TaskService(base, collector_for=lambda h: None, options_for=lambda o: o)
            # zip_only must preserve last collection's new_media_files
            svc.job.update(run_id='zip-1', username='alice', new_files_list=[], new_files_total=0)
            m_zip = svc.finalize_result('alice', 'partial', {'mode': 'zip'}, zip_only=True)
            self.assertEqual(len(m_zip['last_run']['new_media_files']), 1)
            # Subsequent collection run with 0 new files must clear stale list
            svc.job.update(run_id='run-2', username='alice', new_files_list=[], new_files_total=0, batch={}, automatic={})
            m_zero = svc.finalize_result('alice', 'partial', {'mode': 'full'}, zip_only=False)
            self.assertEqual(m_zero['last_run']['new_media_files'], [])
            self.assertEqual(m_zero['last_run']['new_media_total'], 0)

    def test_cross_account_recent_new_files_journal_merges_dedupes_and_skips_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for name in ('alice', 'bob'):
                (base / name).mkdir()
                (base / name / 'manifest.json').write_text('{}', encoding='utf-8')
            record_recent_new_files(base, 'alice', [
                {'path': 'media/a1.jpg', 'kind': 'image', 'post_id': '1', 'bytes': 100, 'source': 'live_cdn'},
                {'path': 'media/../evil.jpg', 'kind': 'image', 'post_id': '9'},
            ], run_id='r1', added_at='2026-12-26T10:00:00Z')
            record_recent_new_files(base, 'bob', [
                {'path': 'media/b1.mp4', 'kind': 'video', 'post_id': '2', 'bytes': 2000, 'source': 'common_crawl'},
            ], run_id='r2', added_at='2026-12-26T10:05:00Z')
            data = read_recent_new_files(base, live_handle='alice', live_items=[
                {'path': 'media/a2.jpg', 'kind': 'image', 'post_id': '3', 'bytes': 300, 'source': 'wayback'},
                {'path': 'media/a1.jpg', 'kind': 'image', 'post_id': '1', 'bytes': 100, 'source': 'live_cdn'},
            ])
            self.assertEqual([(it['handle'], it['path']) for it in data['items']], [
                ('alice', 'media/a2.jpg'), ('alice', 'media/a1.jpg'), ('bob', 'media/b1.mp4')
            ])
            self.assertEqual(data['total'], 3)
            self.assertEqual(recent_new_files_count(base), 2)
            # Deleting bob's collection removes bob from recent new files immediately
            (base / 'bob' / 'manifest.json').unlink()
            after_delete = read_recent_new_files(base)
            self.assertEqual([it['handle'] for it in after_delete['items']], ['alice'])
            self.assertEqual(after_delete['total'], 1)


if __name__ == '__main__':
    unittest.main()
