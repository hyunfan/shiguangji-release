"""Tests for v1.38.0 video-cover pairing and deduplication."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

from shiguangji.media.media_inventory import media_asset_key, new_media_records
from shiguangji.storage.recent_new_files import read_recent_saved_media


class VideoCoverPairingTests(unittest.TestCase):
    def test_media_asset_key_matches_all_three_x_video_and_cover_families(self):
        pairs = [
            (
                {'kind': 'video', 'key': 'video.twimg.com/ext_tw_video/1885012893038456833/pu/vid/avc1/720x1280/a.mp4'},
                {'kind': 'image', 'key': 'pbs.twimg.com/ext_tw_video_thumb/1885012893038456833/pu/img/b.jpg'},
                'ext_tw_video/1885012893038456833',
            ),
            (
                {'kind': 'video', 'key': 'video.twimg.com/amplify_video/1871541793478877184/vid/720x1280/a.mp4'},
                {'kind': 'image', 'key': 'pbs.twimg.com/amplify_video_thumb/1871541793478877184/img/b.jpg'},
                'amplify_video/1871541793478877184',
            ),
            (
                {'kind': 'video', 'key': 'video.twimg.com/tweet_video/GYu-NUwbUAAOUew.mp4'},
                {'kind': 'image', 'key': 'pbs.twimg.com/tweet_video_thumb/GYu-NUwbUAAOUew.jpg'},
                'tweet_video/GYu-NUwbUAAOUew',
            ),
        ]
        for vid, cov, expected in pairs:
            self.assertEqual(media_asset_key(vid), expected)
            self.assertEqual(media_asset_key(cov), expected)
        self.assertEqual(media_asset_key({'kind': 'image', 'key': 'pbs.twimg.com/media/ordinary.jpg'}), '')

    def test_new_media_records_includes_shared_asset_key(self):
        posts = [{
            'id': '100', 'created_at': '2025-01-01T00:00:00Z', 'text': 'vid',
            'media': [
                {'kind': 'video', 'status': 'saved', 'path': 'media/v.mp4', 'bytes': 5000,
                 'key': 'video.twimg.com/ext_tw_video/999/pu/vid/720x1280/v.mp4'},
                {'kind': 'image', 'status': 'saved', 'path': 'media/c.jpg', 'bytes': 500,
                 'key': 'pbs.twimg.com/ext_tw_video_thumb/999/pu/img/c.jpg'},
            ],
        }]
        recs = new_media_records(posts, ['media/c.jpg', 'media/v.mp4'])
        self.assertEqual(recs[0]['asset_key'], 'ext_tw_video/999')
        self.assertEqual(recs[1]['asset_key'], 'ext_tw_video/999')
        self.assertTrue(recs[1]['is_cover'])

    def test_recent_saved_media_hides_paired_cover_and_low_res_variant_while_keeping_unpaired_cover_and_photo(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            folder = base / 'alice'
            (folder / 'media').mkdir(parents=True)
            files = {
                'media/vid_hd.mp4': b'1' * 4000,
                'media/vid_sd.mp4': b'2' * 1500,
                'media/vid_cover.jpg': b'3' * 500,
                'media/real_photo.jpg': b'4' * 800,
                'media/orphan_cover.jpg': b'5' * 600,
            }
            for idx, (rel, content) in enumerate(files.items()):
                p = folder / rel
                p.write_bytes(content)
                t = 1700000000 + idx * 10
                os.utime(p, (t, t))
            (folder / 'manifest.json').write_text(json.dumps({
                'username': 'alice',
                'posts': [
                    {
                        'id': '1', 'text': 'post with video + photo', 'created_at': '2025-01-01T00:00:00Z',
                        'media': [
                            {'kind': 'video', 'status': 'saved', 'path': 'media/vid_hd.mp4', 'bytes': 4000,
                             'key': 'video.twimg.com/ext_tw_video/777/pu/vid/720x1280/hd.mp4'},
                            {'kind': 'video', 'status': 'saved', 'path': 'media/vid_sd.mp4', 'bytes': 1500,
                             'key': 'video.twimg.com/ext_tw_video/777/pu/vid/480x852/sd.mp4'},
                            {'kind': 'image', 'status': 'saved', 'path': 'media/vid_cover.jpg', 'bytes': 500,
                             'key': 'pbs.twimg.com/ext_tw_video_thumb/777/pu/img/c.jpg'},
                            {'kind': 'image', 'status': 'saved', 'path': 'media/real_photo.jpg', 'bytes': 800,
                             'key': 'pbs.twimg.com/media/GijpPB_WMAEwwU9.jpg'},
                        ],
                    },
                    {
                        'id': '2', 'text': 'missing video cover only', 'created_at': '2025-01-02T00:00:00Z',
                        'media': [
                            {'kind': 'video', 'status': 'missing', 'path': '',
                             'key': 'video.twimg.com/ext_tw_video/888/pu/vid/720x1280/m.mp4'},
                            {'kind': 'image', 'status': 'saved', 'path': 'media/orphan_cover.jpg', 'bytes': 600,
                             'key': 'pbs.twimg.com/ext_tw_video_thumb/888/pu/img/o.jpg'},
                        ],
                    },
                ],
            }), encoding='utf-8')
            res = read_recent_saved_media(base, limit=10)
            paths = [it['path'] for it in res['items']]
            self.assertEqual(set(paths), {'media/vid_hd.mp4', 'media/real_photo.jpg', 'media/orphan_cover.jpg'})
            vid_item = next(it for it in res['items'] if it['path'] == 'media/vid_hd.mp4')
            self.assertEqual(vid_item['poster_path'], 'media/vid_cover.jpg')
            orphan_item = next(it for it in res['items'] if it['path'] == 'media/orphan_cover.jpg')
            self.assertTrue(orphan_item['is_cover'])


if __name__ == '__main__':
    unittest.main()
