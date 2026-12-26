"""Regressions for 1.33.0 windowed 2-pass scheduling, HLS split, and link-only archive recovery."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from shiguangji.collect.archive import Collector
from shiguangji.collect.post_recovery import recent_check, recover_posts
from shiguangji.core.archive_support import now
from shiguangji.core.core_errors import ArchiveError
from shiguangji.media import hls_recovery
from shiguangji.media.media_recovery import RecoveryEngine
from shiguangji.platforms.extractor import blank_post, media_item
from shiguangji.sources.archived_sources import ArchivedSources
from shiguangji.sources.retry_policy import DeferredRequest, RetryPolicy
from shiguangji.sources.source_http import SourceClient, SourceError
from test_archived_sources import Reader as ArchivedReader, replay as arch_replay, row as arch_row
from test_commoncrawl import VIDEO
from test_hls_recovery_flow import BASE as HLS_BASE, MASTER as HLS_MASTER, TS, Tools, Transport, media as hls_media
from test_media_recovery import FixtureCC, FixtureCollector, FixtureHTTP, MemoryStore, no_discovery, post_with

PID = '1500000000000000333'


class RetryAndCrossBitrateTests(unittest.TestCase):
    def test_cached_404_preserves_status_on_deferred_request_while_host_cooldown_stays_zero(self):
        with tempfile.TemporaryDirectory() as d:
            policy = RetryPolicy(Path(d) / 'retry.json', clock=lambda: 1000)
            url = 'https://video.twimg.com/ext_tw_video/123/pu/vid/480x852/a.mp4'
            policy.failure(url, 404)
            with self.assertRaises(DeferredRequest) as caught:
                policy.check(url)
            self.assertEqual(caught.exception.status, 404)

            client = SourceClient(delay=0)
            client.retry_policy = policy
            client.opener = Mock()
            with self.assertRaises(SourceError) as err:
                client.open(url)
            self.assertEqual(err.exception.status, 404)
            self.assertFalse(err.exception.request_sent)
            client.opener.open.assert_not_called()

            for n in range(3):
                policy.failure(f'https://web.archive.org/{n}', 503)
            with self.assertRaises(DeferredRequest) as host_err:
                policy.check('https://web.archive.org/fresh')
            self.assertEqual(host_err.exception.status, 0)

    def test_sibling_video_bitrates_share_attempted_urls_without_false_network_error(self):
        hi = 'https://video.twimg.com/amplify_video/555/vid/avc1/720x1280/hi.mp4'
        lo = 'https://video.twimg.com/amplify_video/555/vid/avc1/480x852/lo.mp4'
        post = post_with(media_item(hi))
        post['media'].append(media_item(lo))
        with tempfile.TemporaryDirectory() as folder:
            raw = Path(folder) / 'raw'
            raw.mkdir()
            (raw / 'snap.txt').write_text(f'{hi} {lo}', encoding='utf-8')
            collector = FixtureCollector(folder, post)
            http = FixtureHTTP(collector.stop)
            engine = RecoveryEngine(collector, http=http, discover=no_discovery, common_crawl=FixtureCC())
            engine.run()
            self.assertEqual(http.urls, [hi, lo])
            for m in collector.store.rows[0]['media']:
                lc = next(c for c in m['recovery_checks'] if c['source'] == 'live_cdn')
                self.assertEqual(lc['status'], 'not_found')
                self.assertNotEqual(m.get('recovery_error_kind'), 'network')

    def test_fxtwitter_confirmed_404_prevents_syndication_403_and_vx_html_infinite_retry(self):
        stamp = now()
        def discover(p, *args, **kwargs):
            p['source_checks'] = {
                'syndication': {'status': 'unavailable', 'error': 'HTTP 403', 'checked_at': stamp},
                'fxtwitter': {'status': 'not_found', 'error': 'HTTP 404', 'checked_at': stamp},
                'vxtwitter': {'status': 'unavailable', 'error': 'metadata_not_json', 'checked_at': stamp},
            }
            return []
        with tempfile.TemporaryDirectory() as folder:
            collector = FixtureCollector(folder, post_with())
            engine = RecoveryEngine(collector, http=FixtureHTTP(collector.stop), discover=discover, common_crawl=FixtureCC())
            engine.run()
            post = collector.store.rows[0]
            post['public_text_checked_at'] = stamp
            self.assertNotEqual(post['media'][0].get('recovery_error_kind'), 'network')
            self.assertTrue(engine.check_cached(post, post['media'][0]))
            self.assertTrue(recent_check(post))


class HlsSplitAndWindowedPassTests(unittest.TestCase):
    def test_hls_pass1_skips_wayback_and_pass2_recovers_from_wayback_hls(self):
        stamp = '20240601000000'
        wb_replay = lambda u: f'https://web.archive.org/web/{stamp}id_/{u}'
        events = []
        http = Transport({})
        archive = Transport({
            wb_replay(HLS_MASTER): hls_media('s0.ts', 's1.ts'),
            wb_replay(HLS_BASE + 's0.ts'): TS,
            wb_replay(HLS_BASE + 's1.ts'): TS,
        }, cdx=[{'timestamp': stamp}])
        orig_cdx = archive.cdx
        def tracked_cdx(url, *args, **kwargs):
            events.append(('wayback_cdx', url))
            return orig_cdx(url)
        archive.cdx = tracked_cdx

        with tempfile.TemporaryDirectory() as d:
            settings = {}
            p1 = post_with(media_item(HLS_MASTER))
            p1['id'] = '1000000000000000001'
            fast_vid = 'https://video.twimg.com/ext_tw_video/888/pu/vid/640x360/ok.mp4'
            p2 = post_with(media_item(fast_vid))
            p2['id'] = '1000000000000000002'
            collector = FixtureCollector(d, p1)
            collector.store = MemoryStore([p1, p2])
            collector.client = archive
            collector.setting = lambda k, v=None: settings.setdefault(k, v) if v is not None else settings.get(k)

            fhttp = FixtureHTTP(collector.stop, {fast_vid: VIDEO})
            orig_download = fhttp.download
            def tracked_download(url, dest, max_bytes):
                if url == fast_vid:
                    events.append(('fast_p2', url))
                return orig_download(url, dest, max_bytes)
            fhttp.download = tracked_download
            fhttp.open = http.open

            # Use fhttp for fast_vid while HLS live fails with 404.
            def hybrid_open(url):
                if url == fast_vid:
                    return FixtureHTTP(collector.stop, {fast_vid: VIDEO}).open(url)
                return http.open(url)
            fhttp.open = hybrid_open

            engine = RecoveryEngine(collector, http=fhttp, discover=no_discovery, common_crawl=FixtureCC())
            engine.archived_config = Mock(return_value=[])
            engine.archived_metadata = Mock(return_value=[])
            engine.archive_media = Mock(return_value=False)

            with patch.object(hls_recovery, 'binary', side_effect=lambda name: name), \
                    patch.object(hls_recovery, 'run_tool', side_effect=Tools(4.0, True)), \
                    patch.object(hls_recovery, 'file_valid', return_value=True):
                engine.run()

            self.assertIn(('fast_p2', fast_vid), events)
            self.assertTrue(any(e[0] == 'wayback_cdx' for e in events))
            # Fast live post #2 MUST complete BEFORE any Wayback CDX for post #1's HLS!
            first_wb = next(i for i, e in enumerate(events) if e[0] == 'wayback_cdx')
            self.assertLess(events.index(('fast_p2', fast_vid)), first_wb)
            self.assertEqual(collector.store.rows[0]['media'][0]['status'], 'saved')
            self.assertEqual(collector.store.rows[0]['media'][0]['source'], 'hls_wayback')

    def test_windowed_scheduling_runs_pass2_after_first_24_posts_instead_of_starving(self):
        posts = []
        for idx in range(30):
            p = post_with(media_item(f'https://pbs.twimg.com/media/W{idx}.jpg'))
            p['id'] = str(1000000000000000000 + idx)
            posts.append(p)
        events = []
        with tempfile.TemporaryDirectory() as folder:
            collector = FixtureCollector(folder, posts[0])
            collector.store = MemoryStore(posts)
            engine = RecoveryEngine(collector, http=FixtureHTTP(collector.stop), discover=no_discovery, common_crawl=FixtureCC())
            orig_direct = engine.direct
            def tracked_direct(post, item, cands, attempted=None):
                events.append(('p1', int(post['id']) - 1000000000000000000))
                return orig_direct(post, item, cands, attempted)
            def tracked_archive(post, item):
                events.append(('p2', int(post['id']) - 1000000000000000000))
                return False
            engine.direct = tracked_direct
            engine.archive_media = tracked_archive
            engine.run()
            # Post 0's Pass 2 must execute BEFORE Post 25's Pass 1!
            self.assertLess(events.index(('p2', 0)), events.index(('p1', 25)))


class LinkOnlyArchiveAndDownloadDedupeTests(unittest.TestCase):
    def test_link_only_post_recovers_text_and_media_from_wayback_archived_embed(self):
        img = 'https://pbs.twimg.com/media/ArchivedOnly.jpg'
        vid = 'https://video.twimg.com/ext_tw_video/321/pu/vid/640x360/a.mp4'
        fx_url = f'https://api.fxtwitter.com/alice/status/{PID}'
        fx_body = json.dumps({'code': 200, 'tweet': {
            'id': PID, 'author': {'screen_name': 'alice'}, 'text': 'Recovered from Wayback fxtwitter',
            'media': {'photos': [{'url': img}], 'videos': [{'url': vid}]},
        }})
        reader = ArchivedReader({fx_url: arch_row(fx_url)}, {arch_replay(fx_url): fx_body})
        text, items = ArchivedSources(reader).discover_post({'id': PID, 'username': 'alice', 'content_reason': ''})
        self.assertEqual(text, 'Recovered from Wayback fxtwitter')
        self.assertEqual({m['key'] for m in items}, {'pbs.twimg.com/media/ArchivedOnly.jpg', 'video.twimg.com/ext_tw_video/321/pu/vid/640x360/a.mp4'})

        # End-to-end through recover_posts when live sources return nothing.
        with tempfile.TemporaryDirectory() as d:
            class ClientWithMeta:
                def check(self): pass
                def text_with_meta(self, url, limit=None):
                    return reader(url, limit)
            c = Collector('alice', {'multi_source': True}, base=Path(d), client=ClientWithMeta())
            try:
                c.store.save_post(blank_post(PID, 'alice'))
                with patch('shiguangji.collect.post_recovery.discover', return_value=[]):
                    recover_posts(c)
                saved = c.store.posts()[0]
                self.assertEqual(saved['text'], 'Recovered from Wayback fxtwitter')
                self.assertEqual(len(saved['media']), 2)
            finally:
                c.store.close()
                c.identities.close()

    def test_download_media_deduplicates_not_indexed_video_bitrates_and_caps_503_streak(self):
        hi = 'https://video.twimg.com/amplify_video/901/vid/avc1/720x1280/hi.mp4'
        lo = 'https://video.twimg.com/amplify_video/901/vid/avc1/320x568/lo.mp4'
        calls = []
        class EmptyArchive:
            def check(self): pass
            def cdx(self, url, match='exact'):
                calls.append(('cdx', url))
                yield []
            def download(self, url, dest, max_bytes):
                calls.append(('dl', url))
                raise ArchiveError('missing', status=404)
        with tempfile.TemporaryDirectory() as d:
            c = Collector('alice', {}, base=Path(d), client=EmptyArchive())
            try:
                p = blank_post(PID, 'alice')
                p['captures'] = [{'timestamp': '20240501000000', 'url': p['url']}]
                p['media'] = [media_item(hi), media_item(lo)]
                c.store.save_post(p)
                c.download_media()
                # Only hi should have hit CDX/download; lo reuses the confirmed not_indexed result for amplify_video/901!
                self.assertEqual(sum(1 for k, u in calls if k == 'dl' and '320x568' in u), 0)
                self.assertEqual([m['error_kind'] for m in c.store.posts()[0]['media']], ['not_indexed', 'not_indexed'])
            finally:
                c.store.close()
                c.identities.close()

        # Verify 3 consecutive transient network errors stop CDX download loop early instead of trying all 12.
        net_calls = []
        class FlakyArchive:
            def check(self): pass
            def cdx(self, url, match='exact'):
                yield [{'timestamp': f'202405{day:02d}000000', 'original': f'https://pbs.twimg.com/media/Flaky?format=jpg&name=orig&v={day}'} for day in range(1, 13)]
            def download(self, url, dest, max_bytes):
                net_calls.append(url)
                raise ArchiveError('HTTP 503', status=503)
        with tempfile.TemporaryDirectory() as d:
            c = Collector('alice', {}, base=Path(d), client=FlakyArchive())
            try:
                p = blank_post(PID, 'alice')
                p['media'] = [media_item('https://pbs.twimg.com/media/Flaky.jpg')]
                c.store.save_post(p)
                c.download_media()
                self.assertEqual(len(net_calls), 3)
            finally:
                c.store.close()
                c.identities.close()


if __name__ == '__main__':
    unittest.main()
