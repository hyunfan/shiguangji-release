"""Regressions for 1.32.0 extraction completeness, HLS MP4 fallback, and cooldown safety."""
import hashlib
import json
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from shiguangji.collect.archive import Collector
from shiguangji.core.core_errors import ArchiveError
from shiguangji.media import hls_recovery
from shiguangji.media.media_recovery import RecoveryEngine
from shiguangji.platforms.extractor import blank_post, extract, media_item
from shiguangji.platforms.instagram_extract import extract as ig_extract
from shiguangji.sources.archive_http import Client
from shiguangji.sources.archived_sources import ArchivedSources
from shiguangji.sources.commoncrawl_source import CommonCrawlSource
from shiguangji.sources.public_sources import discover as public_discover
from shiguangji.sources.retry_policy import DeferredRequest, RetryPolicy
from shiguangji.sources.source_http import SourceClient, SourceError
from test_archived_sources import Reader as ArchivedReader, replay as arch_replay, row as arch_row
from test_commoncrawl import FakeSource as FakeCCSource, VIDEO, record as cc_record
from test_hls_recovery_flow import BASE as HLS_BASE, MASTER as HLS_MASTER, MEDIA as HLS_MEDIA, TS, Tools, Transport, media as hls_media
from test_media_recovery import FixtureCC, FixtureCollector, FixtureHTTP, no_discovery, post_with

PID = '1500000000000000123'
URL = f'https://twitter.com/alice/status/{PID}'
TS_STR = '20240501000000'


class ExtractionCompletenessTests(unittest.TestCase):
    def test_html_background_image_extracts_playable_thumb_and_excludes_quote_and_avatar(self):
        html = f'''<html><body>
        <div class="tweet" data-tweet-id="{PID}" data-screen-name="alice">
          <p class="tweet-text">Video post</p>
          <div class="PlayableMedia-player" style="padding-bottom:100%; background-image:url('https://pbs.twimg.com/ext_tw_video_thumb/777/pu/img/cover.jpg')"></div>
          <div style='background-image: url("https://pbs.twimg.com/media/BgPhoto?format=jpg&name=large")'></div>
          <div style="background-image:url('https://pbs.twimg.com/profile_images/1/avatar.jpg')"></div>
          <div class="QuoteTweet">
            <div class="PlayableMedia-player" style="background-image:url('https://pbs.twimg.com/ext_tw_video_thumb/888/pu/img/quoted.jpg')"></div>
          </div>
        </div></body></html>'''
        posts = extract(html, 'https://twitter.com/alice', TS_STR, 'alice')
        p = next(x for x in posts if x['id'] == PID)
        keys = {m['key'] for m in p['media']}
        self.assertEqual(keys, {
            'pbs.twimg.com/ext_tw_video_thumb/777/pu/img/cover.jpg',
            'pbs.twimg.com/media/BgPhoto.jpg',
        })

    def test_indexed_meta_tags_and_unified_card_extract_only_owned_media(self):
        meta_html = (
            '<meta name="twitter:image0" content="https://pbs.twimg.com/media/M0.jpg">'
            '<meta name="twitter:image1" content="https://pbs.twimg.com/media/M1.jpg">'
            '<meta property="og:image:secure_url" content="https://pbs.twimg.com/media/M2.jpg">'
        )
        p = next(x for x in extract(meta_html, URL, TS_STR, 'alice') if x['id'] == PID)
        self.assertEqual({m['key'] for m in p['media']}, {
            'pbs.twimg.com/media/M0.jpg', 'pbs.twimg.com/media/M1.jpg', 'pbs.twimg.com/media/M2.jpg',
        })

        unified = {
            'media_entities': {
                '1': {
                    'media_url_https': 'https://pbs.twimg.com/ext_tw_video_thumb/555/pu/img/card.jpg',
                    'video_info': {'variants': [
                        {'bitrate': 256000, 'url': 'https://video.twimg.com/ext_tw_video/555/pu/vid/320x180/low.mp4'},
                        {'bitrate': 900000, 'url': 'https://video.twimg.com/ext_tw_video/555/pu/vid/1280x720/hi.mp4'},
                    ]},
                },
                '2': {
                    'source_status_id_str': '9999999',
                    'media_url_https': 'https://pbs.twimg.com/media/ForeignCard.jpg',
                },
            }
        }
        payload = {
            'rest_id': PID,
            'core': {'user_results': {'result': {'legacy': {'screen_name': 'alice'}}}},
            'legacy': {'full_text': 'Card post'},
            'card': {'legacy': {'binding_values': [
                {'key': 'unified_card', 'value': {'string_value': json.dumps(unified)}},
                {'key': 'photo_image_full_size_original', 'value': {'image_value': {'url': 'https://pbs.twimg.com/media/CardPhoto.jpg'}}},
            ]}},
        }
        p2 = next(x for x in extract(json.dumps(payload), URL, TS_STR, 'alice') if x['id'] == PID)
        keys = [m['key'] for m in p2['media']]
        self.assertIn('video.twimg.com/ext_tw_video/555/pu/vid/1280x720/hi.mp4', keys)
        self.assertIn('pbs.twimg.com/media/CardPhoto.jpg', keys)
        self.assertNotIn('pbs.twimg.com/media/ForeignCard.jpg', keys)

        # Retweet must never adopt card media.
        payload['legacy']['retweeted_status_id_str'] = '9999999'
        p_rt = next(x for x in extract(json.dumps(payload), URL, TS_STR, 'alice') if x['id'] == PID)
        self.assertEqual(p_rt['media'], [])

    def test_api_v2_entities_url_media_key_extracted_when_attachments_omits_it(self):
        payload = {
            'data': {
                'id': PID, 'author_id': '10', 'text': 'Photo via url entity',
                'attachments': {},
                'entities': {'urls': [
                    {'expanded_url': f'https://twitter.com/alice/status/{PID}/photo/1', 'media_key': '3_100'},
                    {'expanded_url': 'https://twitter.com/bob/status/999/photo/1', 'media_key': '3_200'},
                ]},
            },
            'includes': {
                'users': [{'id': '10', 'username': 'alice', 'protected': False}],
                'media': [
                    {'media_key': '3_100', 'type': 'photo', 'url': 'https://pbs.twimg.com/media/OwnEntity.jpg'},
                    {'media_key': '3_200', 'type': 'photo', 'url': 'https://pbs.twimg.com/media/OtherEntity.jpg'},
                ],
            },
        }
        p = next(x for x in extract(json.dumps(payload), URL, TS_STR, 'alice') if x['id'] == PID)
        self.assertEqual([m['key'] for m in p['media']], ['pbs.twimg.com/media/OwnEntity.jpg'])

    def test_instagram_sorts_highest_resolution_first_and_reads_extra_metas(self):
        payload = {
            'shortcode': 'AbC123',
            'owner': {'username': 'alice'},
            'display_resources': [
                {'src': 'https://scontent.cdninstagram.com/v/small.jpg', 'config_width': 320, 'config_height': 320},
                {'src': 'https://scontent.cdninstagram.com/v/large.jpg', 'config_width': 1080, 'config_height': 1080},
            ],
        }
        posts, _ = ig_extract(json.dumps(payload), 'https://www.instagram.com/p/AbC123/', TS_STR, 'alice')
        self.assertEqual(posts[0]['media'][0]['key'], 'scontent.cdninstagram.com/v/large.jpg')
        html = ('<meta property="instapp:owner_user_name" content="alice">'
                '<meta name="twitter:image" content="https://scontent.cdninstagram.com/v/meta_hi.jpg">')
        posts2, _ = ig_extract(html, 'https://www.instagram.com/p/XyZ789/', TS_STR, 'alice')
        self.assertEqual(posts2[0]['media'][0]['key'], 'scontent.cdninstagram.com/v/meta_hi.jpg')


class CacheRepairAndDiscoveryTests(unittest.TestCase):
    def test_repair_cache_reconciles_sibling_videos_and_upgrades_legacy_unsupported_hls(self):
        with tempfile.TemporaryDirectory() as d:
            c = Collector('alice', {'mode': 'repair'}, base=Path(d))
            try:
                media_dir = c.folder / 'media' / '2024' / '05'
                media_dir.mkdir(parents=True)
                mp4_file = media_dir / 'saved.mp4'
                mp4_file.write_bytes(VIDEO)
                saved_mp4 = media_item('https://video.twimg.com/ext_tw_video/123/pu/vid/1280x720/hi.mp4')
                saved_mp4.update(status='saved', path='media/2024/05/saved.mp4', bytes=len(VIDEO),
                                 sha256=hashlib.sha256(VIDEO).hexdigest(), source='wayback')
                sibling_low = media_item('https://video.twimg.com/ext_tw_video/123/pu/vid/320x180/lo.mp4')
                sibling_hls = media_item('https://video.twimg.com/ext_tw_video/123/pu/pl/list.m3u8')
                legacy_hls = media_item('https://video.twimg.com/ext_tw_video/456/pu/pl/old.m3u8')
                legacy_hls.update(status='link_only', error_kind='unsupported_hls',
                                  error='此版本仍不拼接 HLS 分片。',
                                  recovery_checks=[{'source': 'hls', 'status': 'unsupported'}],
                                  recovery_checked_at='2026-01-01T00:00:00Z')
                p = blank_post(PID, 'alice')
                p['media'] = [saved_mp4, sibling_low, sibling_hls, legacy_hls]
                c.store.save_post(p)
                c.repair_cache()
                updated = c.store.posts()[0]['media']
                self.assertEqual(updated[1]['status'], 'saved')
                self.assertTrue(updated[1].get('reused_variant'))
                self.assertEqual(updated[2]['status'], 'saved')
                self.assertEqual(updated[2]['kind'], 'video')
                self.assertEqual(updated[3]['error_kind'], 'hls_pending')
                self.assertEqual(updated[3]['recovery_checks'], [])
                self.assertNotIn('recovery_checked_at', updated[3])
                self.assertEqual(c.run_info['reused_siblings'], 2)
                self.assertEqual(c.run_info['upgraded_hls'], 1)
            finally:
                c.store.close()
                c.identities.close()

    def test_discover_video_files_searches_mp4_even_when_post_only_has_hls_and_thumb(self):
        mp4 = 'https://video.twimg.com/ext_tw_video/777/pu/vid/720x720/found.mp4'
        class DummyClient:
            def check(self): pass
            def cdx(self, prefix, match='exact'):
                if prefix == 'video.twimg.com/ext_tw_video/777/':
                    yield [{'timestamp': TS_STR, 'original': mp4}]
                else:
                    yield []
        with tempfile.TemporaryDirectory() as d:
            c = Collector('alice', {}, base=Path(d), client=DummyClient())
            try:
                p = blank_post(PID, 'alice')
                p['media'] = [
                    media_item('https://pbs.twimg.com/ext_tw_video_thumb/777/pu/img/thumb.jpg'),
                    media_item('https://video.twimg.com/ext_tw_video/777/pu/pl/video.m3u8'),
                ]
                c.store.save_post(p)
                c.discover_video_files(p)
                self.assertTrue(any(m['kind'] == 'video' and mp4 in m['urls'] for m in p['media']))
            finally:
                c.store.close()
                c.identities.close()

    def test_image_variant_rank_prefers_orig_over_small_and_thumb(self):
        rows = [
            {'timestamp': '20240502000000', 'original': 'https://pbs.twimg.com/media/A?format=jpg&name=small'},
            {'timestamp': '20240501000000', 'original': 'https://pbs.twimg.com/media/A?format=jpg&name=orig'},
            {'timestamp': '20240503000000', 'original': 'https://pbs.twimg.com/media/A?format=jpg&name=large'},
        ]
        ordered = sorted(rows, key=Collector._image_variant_rank, reverse=True)
        self.assertIn('name=orig', ordered[0]['original'])
        self.assertIn('name=large', ordered[1]['original'])
        self.assertIn('name=small', ordered[2]['original'])


class CooldownAndRetryResilienceTests(unittest.TestCase):
    def test_single_flaky_url_retries_do_not_instantly_trip_host_breaker(self):
        with tempfile.TemporaryDirectory() as d:
            policy = RetryPolicy(Path(d) / 'retry.json', clock=lambda: 1000)
            client = Client(delay=0, attempts=3)
            client.retry_policy = policy
            client.wait = Mock()
            client.opener = Mock()
            client.opener.open.side_effect = URLError('transient eof')
            with self.assertRaises(ArchiveError):
                client.open('https://web.archive.org/web/20240101000000id_/https://twitter.com/alice/status/1')
            # 3 attempts on 1 URL must count as 1 host strike, NOT 3 (no 15-min host ban).
            self.assertTrue(policy.host_allowed('web.archive.org'))
            self.assertEqual(policy.data['hosts']['web.archive.org']['count'], 1)

            # Common Crawl gets a 5-strike host threshold.
            for n in range(4):
                policy.failure(f'https://index.commoncrawl.org/CC-MAIN-2025-01-index?url=x{n}', 504)
            self.assertTrue(policy.host_allowed('index.commoncrawl.org'))
            policy.failure('https://index.commoncrawl.org/CC-MAIN-2025-01-index?url=x4', 504)
            self.assertFalse(policy.host_allowed('index.commoncrawl.org'))

    def test_pages_and_download_media_stop_cleanly_on_wayback_cooldown_without_poisoning(self):
        with tempfile.TemporaryDirectory() as d:
            class CooldownClient:
                def check(self): pass
                def text(self, url): raise DeferredRequest(2000)
                def download(self, url, dest, max_bytes): raise AssertionError('should not run in cooldown')
                def cdx(self, *a, **k): raise AssertionError('should not run in cooldown')
            c = Collector('alice', {}, base=Path(d), client=CooldownClient())
            try:
                for n in range(3):
                    c.retry_policy.failure(f'https://web.archive.org/{n}', 503)
                self.assertFalse(c.retry_policy.host_allowed('web.archive.org'))
                # Force two pending captures and two pending posts.
                c.store.db.execute("INSERT INTO captures VALUES('20240101000000','https://twitter.com/alice/status/1','text/html','A','pending','')")
                c.store.db.execute("INSERT INTO captures VALUES('20240102000000','https://twitter.com/alice/status/2','text/html','B','pending','')")
                c.store.db.commit()
                p1 = blank_post('100', 'alice'); p1['media'] = [media_item('https://pbs.twimg.com/media/A.jpg')]
                p2 = blank_post('200', 'alice'); p2['media'] = [media_item('https://pbs.twimg.com/media/B.jpg')]
                c.store.save_post(p1); c.store.save_post(p2)
                c.pages()
                statuses = [r[0] for r in c.store.db.execute("SELECT status FROM captures").fetchall()]
                self.assertEqual(statuses, ['pending', 'pending'])
                c.download_media()
                self.assertEqual(c.setting('batch_cursor_media'), '')
                self.assertEqual([m['status'] for p in c.store.posts() for m in p['media']], ['pending', 'pending'])
            finally:
                c.store.close()
                c.identities.close()

    def test_source_client_retries_common_crawl_three_times_and_records_single_policy_strike(self):
        with tempfile.TemporaryDirectory() as d:
            policy = RetryPolicy(Path(d) / 'retry.json', clock=lambda: 1000)
            client = SourceClient(delay=0)
            client.retry_policy = policy
            client.wait = Mock()
            client.opener = Mock()
            client.opener.open.side_effect = HTTPError(
                'https://index.commoncrawl.org/CC-MAIN-2025-30-index?url=a', 504, 'Timeout', Message(), None)
            with self.assertRaises(SourceError):
                client.open('https://index.commoncrawl.org/CC-MAIN-2025-30-index?url=a')
            self.assertEqual(client.requests, 3)
            self.assertEqual(policy.data['hosts']['index.commoncrawl.org']['count'], 1)
            self.assertTrue(policy.host_allowed('index.commoncrawl.org'))


class MultiSourceAndHlsFallbackTests(unittest.TestCase):
    def test_hls_falls_back_to_wayback_and_common_crawl_mp4_when_m3u8_unavailable(self):
        m3u8 = 'https://video.twimg.com/ext_tw_video/123/pu/pl/missing.m3u8?tag=12'
        mp4 = 'https://video.twimg.com/ext_tw_video/123/pu/vid/720x720/recovered.mp4'
        post = post_with(media_item(m3u8))
        fake_cc = FakeCCSource(cc_record(data=VIDEO, target=mp4), url=mp4)
        cc_source = CommonCrawlSource(fake_cc.fetch)
        with tempfile.TemporaryDirectory() as folder:
            collector = FixtureCollector(folder, post)
            engine = RecoveryEngine(collector, http=FixtureHTTP(collector.stop), discover=no_discovery, common_crawl=cc_source)
            with patch('shiguangji.media.hls_recovery.recover', side_effect=ArchiveError('HTTP 404', status=404)):
                engine.run()
            item = collector.store.rows[0]['media'][0]
            self.assertEqual(item['status'], 'saved')
            self.assertEqual(item['kind'], 'video')
            self.assertEqual(item['source'], 'common_crawl')
            self.assertEqual((Path(folder) / item['path']).read_bytes(), VIDEO)

    def test_hls_cooldown_error_marks_network_retryable_and_not_cached_as_unresolved(self):
        m3u8 = 'https://video.twimg.com/ext_tw_video/123/pu/pl/list.m3u8'
        post = post_with(media_item(m3u8))
        with tempfile.TemporaryDirectory() as folder:
            collector = FixtureCollector(folder, post)
            engine = RecoveryEngine(collector, http=FixtureHTTP(collector.stop), discover=no_discovery, common_crawl=FixtureCC())
            with patch('shiguangji.media.hls_recovery.recover', side_effect=DeferredRequest(9999999999)):
                engine.run()
            item = collector.store.rows[0]['media'][0]
            self.assertEqual(item['recovery_error_kind'], 'network')
            self.assertFalse(engine.check_cached(collector.store.rows[0], item))

    def test_hls_recover_strips_cmaf_query_and_falls_back_from_broken_live_segments_to_wayback(self):
        cmaf_url = HLS_BASE + 'master.m3u8?tag=12&container=cmaf'
        plain_url = HLS_BASE + 'master.m3u8?tag=12'
        stamp = '20240501000000'
        wb_replay = lambda u: f'https://web.archive.org/web/{stamp}id_/{u}'
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            settings = {}
            # Case 1: live master playlist succeeds, but live segments 404 -> falls back to Wayback!
            http = Transport({HLS_MASTER: HLS_MEDIA})
            archive = Transport({
                wb_replay(HLS_MASTER): hls_media('s0.ts', 's1.ts'),
                wb_replay(HLS_BASE + 's0.ts'): TS,
                wb_replay(HLS_BASE + 's1.ts'): TS,
            }, cdx=[{'timestamp': stamp}])
            collector = Mock(folder=root, client=archive, setting=lambda k, v=None: settings.setdefault(k, v) if v is not None else settings.get(k), log=lambda _: None)
            with patch.object(hls_recovery, 'binary', side_effect=lambda name: name), \
                    patch.object(hls_recovery, 'run_tool', side_effect=Tools(4.0, True)), \
                    patch.object(hls_recovery, 'file_valid', return_value=True):
                result = hls_recovery.recover(collector, http, {'id': '1'}, {'urls': [HLS_MASTER]}, root / 'media' / 'v.bin', 10 * 1024 ** 2)
            self.assertEqual(result['hls']['scope'], 'wayback')

            # Case 2: CMAF playlist has unsupported BYTERANGE -> strips container=cmaf and succeeds!
            byterange = '#EXTM3U\n#EXT-X-BYTERANGE:100@0\n#EXTINF:2,\ns0.ts\n#EXT-X-ENDLIST\n'
            http2 = Transport({cmaf_url: byterange, plain_url: hls_media('s0.ts'), HLS_BASE + 's0.ts': TS})
            with patch.object(hls_recovery, 'binary', side_effect=lambda name: name), \
                    patch.object(hls_recovery, 'run_tool', side_effect=Tools(2.0, True)), \
                    patch.object(hls_recovery, 'file_valid', return_value=True):
                result2 = hls_recovery.recover(collector, http2, {'id': '2'}, {'urls': [cmaf_url]}, root / 'media' / 'v2.bin', 10 * 1024 ** 2)
            self.assertEqual(result2['hls']['playlist'], plain_url)

    def test_archived_sources_recovers_wayback_fxtwitter_vxtwitter_and_statuses_show(self):
        vid = 'https://video.twimg.com/ext_tw_video/123/pu/vid/640x360/good.mp4'
        post = {'id': PID, 'username': 'alice', 'content_reason': ''}
        target = {'key': 'video.twimg.com/ext_tw_video/123/', 'kind': 'video', 'reference_only': True}

        fx_url = f'https://api.fxtwitter.com/alice/status/{PID}'
        fx_body = json.dumps({'code': 200, 'tweet': {'id': PID, 'author': {'screen_name': 'alice'}, 'media': {'videos': [{'url': vid}]}}})
        reader = ArchivedReader({fx_url: arch_row(fx_url)}, {arch_replay(fx_url): fx_body})
        self.assertEqual([x['url'] for x in ArchivedSources(reader).discover(post, target)], [vid])

        vx_url = f'https://api.vxtwitter.com/alice/status/{PID}'
        vx_body = json.dumps({'tweetID': PID, 'user_screen_name': 'alice', 'mediaURLs': [vid]})
        reader2 = ArchivedReader({vx_url: arch_row(vx_url)}, {arch_replay(vx_url): vx_body})
        self.assertEqual([x['url'] for x in ArchivedSources(reader2).discover(post, target)], [vid])

        show_url = f'https://api.twitter.com/1.1/statuses/show.json?id={PID}'
        show_body = json.dumps({'id_str': PID, 'user': {'screen_name': 'alice'},
                                'extended_entities': {'media': [{'video_info': {'variants': [{'url': vid, 'bitrate': 500}]}}]}})
        reader3 = ArchivedReader({show_url: arch_row(show_url)}, {arch_replay(show_url): show_body})
        self.assertEqual([x['url'] for x in ArchivedSources(reader3).discover(post, target)], [vid])

    def test_live_cdn_prunes_403_variants_and_strips_video_query_fallback(self):
        img = media_item('https://pbs.twimg.com/media/ForbiddenImg.jpg')
        post = post_with(img)
        with tempfile.TemporaryDirectory() as folder:
            collector = FixtureCollector(folder, post)
            err403 = SourceError('pbs.twimg.com 请求失败：HTTP 403', 403)
            class Always403HTTP(FixtureHTTP):
                def open(self, url):
                    self.requests += 1
                    self.urls.append(url)
                    raise err403
            http = Always403HTTP(collector.stop)
            engine = RecoveryEngine(collector, http=http, discover=no_discovery, common_crawl=FixtureCC())
            engine.run()
            # Must prune after 2x 403 on the same stem instead of hammering 11 variants.
            self.assertEqual(http.requests, 2)
            item = collector.store.rows[0]['media'][0]
            lc = next(c for c in item['recovery_checks'] if c['source'] == 'live_cdn')
            self.assertEqual(lc['status'], 'access_denied')
            self.assertNotEqual(item.get('recovery_error_kind'), 'network')

            # Video with stale ?tag=12 falls back to query-free URL.
            tagged = 'https://video.twimg.com/ext_tw_video/999/pu/vid/640x360/a.mp4?tag=12'
            plain = tagged.split('?', 1)[0]
            post2 = post_with(media_item(tagged))
            collector2 = FixtureCollector(folder, post2)
            http2 = FixtureHTTP(collector2.stop, {plain: VIDEO})
            RecoveryEngine(collector2, http=http2, discover=no_discovery, common_crawl=FixtureCC()).run()
            self.assertEqual(collector2.store.rows[0]['media'][0]['status'], 'saved')
            self.assertEqual(http2.urls, [tagged, plain])

    def test_recover_text_still_checks_mirrors_when_primary_has_text_but_no_media(self):
        video = 'https://video.twimg.com/ext_tw_video/123/pu/vid/640x360/m.mp4'
        post = blank_post(PID, 'alice')
        calls = []
        def fetch(url, limit, headers=None):
            calls.append(url)
            if 'syndication' in url:
                return json.dumps({'id_str': PID, 'user': {'screen_name': 'alice'}, 'text': 'Watch clip https://t.co/abc123'}).encode(), {'url': url, 'content_type': 'application/json'}
            if 'fxtwitter' in url:
                return json.dumps({'code': 200, 'tweet': {'id': PID, 'author': {'screen_name': 'alice'}, 'text': 'Watch clip https://t.co/abc123', 'media': {'videos': [{'url': video}]}}}).encode(), {'url': url, 'content_type': 'application/json'}
            return b'{}', {'url': url, 'content_type': 'application/json'}
        items = public_discover(post, fetch, lambda: None, lambda _: None, enable_mirrors=True, recover_text=True)
        self.assertEqual(post['text'], 'Watch clip https://t.co/abc123')
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['urls'][0], video)
        self.assertEqual(len(calls), 2)


if __name__ == '__main__':
    unittest.main()
