"""Tests for v1.39.0: expanded mirror/CC discovery, photo archived metadata, thread safety, and Media Hub."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
import zipfile

from shiguangji.collect.mirror_archives import _mirror_html_post, _nitter_timeline_posts
from shiguangji.collect.run_budget import RunBudget
from shiguangji.sources.archived_sources import ArchivedSources, CDX
from shiguangji.sources.commoncrawl_source import COLLECTIONS_URL, CommonCrawlSource
from shiguangji.sources.retry_policy import RetryPolicy
from shiguangji.storage.media_hub import build_media_hub_zip, query_media_hub
from shiguangji.web.files import collection_file


class MirrorArchiveParserTests(unittest.TestCase):
    def test_nitter_timeline_extracts_owned_media_and_excludes_retweets_and_quotes(self):
        html = """
        <div class="timeline-item">
          <a class="tweet-link" href="/alice/status/1001#m">link</a>
          <div class="tweet-content">owned hello</div>
          <a class="still-image" href="/pic/orig/media%2FAbcDef123.jpg">img</a>
          <video><source src="https://video.twimg.com/ext_tw_video/9988/pu/vid/720x1280/clip.mp4"></video>
          <div class="quote">
            <a href="/other/status/2002">quote</a>
            <img src="https://pbs.twimg.com/media/QuotedPic.jpg">
          </div>
        </div>
        <div class="timeline-item">
          <div class="retweet-header">alice retweeted</div>
          <a href="/alice/status/1002">fake</a>
          <img src="https://pbs.twimg.com/media/RetweetPic.jpg">
        </div>
        """
        posts = _nitter_timeline_posts(html, "alice")
        self.assertEqual([p["id"] for p in posts], ["1001"])
        self.assertEqual(posts[0]["text"], "owned hello")
        urls = [u for m in posts[0]["media"] for u in m.get("urls", [])]
        self.assertTrue(any("AbcDef123.jpg" in u for u in urls), urls)
        self.assertTrue(any("clip.mp4" in u for u in urls), urls)
        self.assertFalse(any("QuotedPic" in u for u in urls))
        self.assertFalse(any("RetweetPic" in u for u in urls))

    def test_mirror_html_post_extracts_description_and_images(self):
        html = (
            '<html><head>'
            '<meta property="og:description" content="mirror photo caption">'
            '<meta property="og:image" content="https://pbs.twimg.com/media/MirrorPhoto9.jpg">'
            '</head><body><a href="https://twitter.com/alice/status/12345">post</a></body></html>'
        )
        post = _mirror_html_post(html, "alice", "12345")
        self.assertIsNotNone(post)
        self.assertEqual(post["text"], "mirror photo caption")
        urls = [u for m in post["media"] for u in m.get("urls", [])]
        self.assertTrue(any("MirrorPhoto9.jpg" in u for u in urls), urls)

    def test_archived_sources_recovers_photos_from_xcancel(self):
        xcancel_url = "https://xcancel.com/alice/status/555"
        cdx_row = f"20240501000000 {xcancel_url} text/html 200 digest1"
        replay_url = f"https://web.archive.org/web/20240501000000id_/{xcancel_url}"
        xcancel_html = (
            '<div class="main-tweet">'
            '<a href="/alice/status/555">post</a>'
            '<div class="tweet-content">photo from xcancel</div>'
            '<a href="/pic/orig/media%2FRecoveredPhoto1.jpg">pic</a>'
            '</div>'
        )

        def reader(url, limit):
            if url.startswith(CDX + "?"):
                query = parse_qs(urlsplit(url).query)["url"][0]
                return (cdx_row if query == xcancel_url else ""), {"url": url}
            if url == replay_url:
                return xcancel_html, {"url": url}
            return "", {"url": url}

        src = ArchivedSources(reader, lambda: None, lambda _m: None)
        post = {"id": "555", "username": "alice", "content_reason": ""}
        media_target = {"key": "pbs.twimg.com/media/RecoveredPhoto1.jpg", "kind": "image", "reference_only": False}
        found = src.discover(post, media_target)
        self.assertTrue(any("RecoveredPhoto1.jpg" in item["url"] for item in found), found)
        self.assertEqual(src.summary["status"], "found")


class CommonCrawlAccountPagesTests(unittest.TestCase):
    def test_discover_account_pages_parses_post_ids_and_warc_html(self):
        body_html = b"<html><body><a href='https://twitter.com/alice/status/777888'>ok</a></body></html>"
        http_resp = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: " + str(len(body_html)).encode() + b"\r\n\r\n" + body_html
        warc_payload = (
            b"WARC/1.0\r\nWARC-Type: response\r\nWARC-Target-URI: https://twitter.com/alice/status/777888\r\n"
            + f"Content-Length: {len(http_resp)}\r\n\r\n".encode()
            + http_resp
            + b"\r\n\r\n"
        )
        gz_warc = gzip.compress(warc_payload)
        collinfo = json.dumps([{"id": "CC-MAIN-2024-10"}]).encode()
        cdx_line = json.dumps({
            "url": "https://twitter.com/alice/status/777888",
            "status": "200",
            "timestamp": "20240301120000",
            "filename": "crawl-data/CC-MAIN-2024-10/segments/s1/warc/w1.warc.gz",
            "offset": "0",
            "length": str(len(gz_warc)),
        }).encode()

        def fetcher(url, limit, headers=None):
            if url == COLLECTIONS_URL:
                return collinfo, {"url": url}
            if "index.commoncrawl.org" in url and "twitter.com%2Falice%2Fstatus%2F" in url:
                return cdx_line, {"url": url}
            if "index.commoncrawl.org" in url:
                return b"", {"url": url}
            if "data.commoncrawl.org" in url:
                return gz_warc, {"url": url}
            return b"", {"url": url}

        with tempfile.TemporaryDirectory() as tmp:
            cc = CommonCrawlSource(fetcher, lambda: None, lambda _m: None, max_indexes=1, cache_dir=Path(tmp))
            pids, pages = cc.discover_account_pages("alice", max_indexes=1, max_pages=5)
            self.assertEqual(pids, ["777888"])
            self.assertEqual(len(pages), 1)
            self.assertEqual(pages[0]["post_id"], "777888")
            self.assertIn("777888", pages[0]["body"])


class ThreadSafetyTests(unittest.TestCase):
    def test_run_budget_and_retry_policy_thread_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            budget = RunBudget(minutes=1, max_requests=200)
            policy = RetryPolicy(Path(tmp) / "retry.json")
            errors = []

            def worker(idx):
                try:
                    for step in range(25):
                        budget.before_request()
                        budget.saved(f"media/f{idx}_{step}.jpg")
                        _ = budget.snapshot()
                        url = f"https://host{idx % 4}.example.com/item/{step}"
                        if step % 3 == 0:
                            policy.failure(url, status=503)
                        else:
                            policy.success(url)
                        _ = policy.host_allowed(f"host{idx % 4}.example.com")
                except Exception as exc:
                    errors.append(exc)

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(worker, range(8)))
            self.assertEqual(errors, [])
            self.assertEqual(budget.requests, 200)
            self.assertEqual(len(budget.saved_paths), 200)


class MediaHubTests(unittest.TestCase):
    def _write_collection(self, base: Path, folder_name: str, posts: list[dict], files: dict[str, bytes]):
        folder = base / folder_name
        (folder / "media").mkdir(parents=True, exist_ok=True)
        for rel, content in files.items():
            p = folder / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)
        manifest = {
            "username": folder_name,
            "status": "complete",
            "updated_at": "2026-12-27T00:00:00Z",
            "counts": {"posts": len(posts), "missing_media": 1},
            "posts": posts,
        }
        (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    def test_query_dedupe_cover_folding_filters_and_zip_export(self):
        shared_img = b"\x89PNG\r\n\x1a\n" + b"shared-image-bytes"
        shared_sha = hashlib.sha256(shared_img).hexdigest()
        vid_hi = b"\x00\x00\x00\x18ftypmp42" + b"h" * 500
        vid_lo = b"\x00\x00\x00\x18ftypmp42" + b"l" * 100
        cover_bytes = b"\xff\xd8\xff\xe0cover"
        alone_cover = b"\xff\xd8\xff\xe0alone"

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._write_collection(
                base,
                "alice",
                [
                    {
                        "id": "101",
                        "created_at": "2025-05-01T10:00:00Z",
                        "text": "sunset video post",
                        "media": [
                            {
                                "key": "video.twimg.com/ext_tw_video/777/pu/vid/1280x720/hi.mp4",
                                "kind": "video",
                                "status": "saved",
                                "urls": ["https://video.twimg.com/ext_tw_video/777/pu/vid/1280x720/hi.mp4"],
                                "path": "media/hi.mp4",
                                "bytes": len(vid_hi),
                                "sha256": hashlib.sha256(vid_hi).hexdigest(),
                                "source": "wayback",
                            },
                            {
                                "key": "video.twimg.com/ext_tw_video/777/pu/vid/320x180/lo.mp4",
                                "kind": "video",
                                "status": "saved",
                                "urls": ["https://video.twimg.com/ext_tw_video/777/pu/vid/320x180/lo.mp4"],
                                "path": "media/lo.mp4",
                                "bytes": len(vid_lo),
                                "sha256": hashlib.sha256(vid_lo).hexdigest(),
                                "source": "wayback",
                            },
                            {
                                "key": "pbs.twimg.com/ext_tw_video_thumb/777/pu/img/thumb.jpg",
                                "kind": "image",
                                "status": "saved",
                                "urls": ["https://pbs.twimg.com/ext_tw_video_thumb/777/pu/img/thumb.jpg"],
                                "path": "media/thumb.jpg",
                                "bytes": len(cover_bytes),
                                "sha256": hashlib.sha256(cover_bytes).hexdigest(),
                                "source": "wayback",
                            },
                            {
                                "key": "pbs.twimg.com/ext_tw_video_thumb/888/pu/img/alone.jpg",
                                "kind": "image",
                                "status": "saved",
                                "urls": ["https://pbs.twimg.com/ext_tw_video_thumb/888/pu/img/alone.jpg"],
                                "path": "media/alone.jpg",
                                "bytes": len(alone_cover),
                                "sha256": hashlib.sha256(alone_cover).hexdigest(),
                                "source": "live_cdn",
                            },
                            {
                                "key": "pbs.twimg.com/media/Shared1.png",
                                "kind": "image",
                                "status": "saved",
                                "urls": ["https://pbs.twimg.com/media/Shared1.png"],
                                "path": "media/shared.png",
                                "bytes": len(shared_img),
                                "sha256": shared_sha,
                                "source": "common_crawl",
                            },
                        ],
                    }
                ],
                {
                    "media/hi.mp4": vid_hi,
                    "media/lo.mp4": vid_lo,
                    "media/thumb.jpg": cover_bytes,
                    "media/alone.jpg": alone_cover,
                    "media/shared.png": shared_img,
                },
            )
            self._write_collection(
                base,
                "instagram--bob",
                [
                    {
                        "id": "ig_202",
                        "shortcode": "CxAbCd123",
                        "created_at": "2025-06-01T12:00:00Z",
                        "text": "reposted sunset photo",
                        "media": [
                            {
                                "key": "cdninstagram.com/shared.png",
                                "kind": "image",
                                "status": "saved",
                                "urls": ["https://cdninstagram.com/shared.png"],
                                "path": "media/dup.png",
                                "bytes": len(shared_img),
                                "sha256": shared_sha,
                                "source": "live_cdn",
                            }
                        ],
                    }
                ],
                {"media/dup.png": shared_img},
            )

            # Default dedupe=1: hi.mp4 (with poster=thumb.jpg, lo.mp4 & thumb.jpg folded), alone.jpg, and 1 merged shared.png
            res = query_media_hub(base, {"dedupe": "1"})
            self.assertEqual(res["summary"]["collections"], 2)
            self.assertEqual(res["summary"]["total_media"], 4)
            self.assertEqual(res["summary"]["unique_media"], 3)
            self.assertEqual(res["summary"]["duplicate_items"], 1)
            self.assertEqual(res["total"], 3)
            vid_item = next(it for it in res["items"] if it["kind"] == "video")
            self.assertEqual(vid_item["path"], "media/hi.mp4")
            self.assertEqual(vid_item["poster_path"], "media/thumb.jpg")
            dup_item = next(it for it in res["items"] if it["sha256"] == shared_sha)
            self.assertEqual(dup_item["duplicate_count"], 2)

            # Dedupe off returns all 4 items
            res_no_dedupe = query_media_hub(base, {"dedupe": "0"})
            self.assertEqual(res_no_dedupe["total"], 4)

            # Search & sort largest
            largest = query_media_hub(base, {"sort": "largest", "dedupe": "1"})
            self.assertEqual(largest["items"][0]["path"], "media/hi.mp4")

            ig_only = query_media_hub(base, {"q": "CxAbCd123"})
            self.assertEqual(ig_only["total"], 1)
            self.assertEqual(ig_only["items"][0]["handle"], "instagram--bob")
            self.assertEqual(ig_only["items"][0]["display_username"], "bob")

            # ZIP export of filtered video only
            zip_path, added, total_b = build_media_hub_zip(
                base,
                {"kind": "video"},
                collection_file_fn=collection_file,
                open_media_fn=lambda *_a: (_ for _ in ()).throw(OSError("no cloud")),
            )
            self.assertIsNotNone(zip_path)
            try:
                self.assertEqual(added, 1)
                self.assertEqual(total_b, len(vid_hi))
                with zipfile.ZipFile(zip_path, "r") as zf:
                    self.assertEqual(zf.namelist(), ["alice/hi.mp4"])
            finally:
                zip_path.unlink(missing_ok=True)

    def test_hub_3layer_dedupe_collapses_cross_account_cover_and_photo_sizes(self):
        small_photo = b"\xff\xd8\xff\xe0" + b"s" * 500
        orig_photo = b"\xff\xd8\xff\xe0" + b"o" * 2000
        vid_bytes = b"\x00\x00\x00\x18ftypmp42" + b"v" * 3000
        cover_bytes = b"\xff\xd8\xff\xe0" + b"c" * 300
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Account A has the saved video + small version of PhotoX
            self._write_collection(
                base,
                "acct_a",
                [{
                    "id": "501",
                    "created_at": "2026-01-01T00:00:00Z",
                    "text": "acct a post",
                    "media": [
                        {
                            "key": "video.twimg.com/ext_tw_video/999001/pu/vid/720x1280/v.mp4",
                            "kind": "video",
                            "status": "saved",
                            "urls": ["https://video.twimg.com/ext_tw_video/999001/pu/vid/720x1280/v.mp4"],
                            "path": "media/v.mp4",
                            "bytes": len(vid_bytes),
                            "sha256": hashlib.sha256(vid_bytes).hexdigest(),
                            "source": "wayback",
                        },
                        {
                            "key": "pbs.twimg.com/media/SamePhotoStem99.jpg",
                            "kind": "image",
                            "status": "saved",
                            "urls": ["https://pbs.twimg.com/media/SamePhotoStem99.jpg"],
                            "path": "media/small.jpg",
                            "bytes": len(small_photo),
                            "sha256": hashlib.sha256(small_photo).hexdigest(),
                            "source": "wayback",
                        },
                    ],
                }],
                {"media/v.mp4": vid_bytes, "media/small.jpg": small_photo},
            )
            # Account B has ONLY the orphan cover of video 999001 + orig version of PhotoX
            self._write_collection(
                base,
                "acct_b",
                [{
                    "id": "501",
                    "created_at": "2026-01-01T00:00:00Z",
                    "text": "acct b post",
                    "media": [
                        {
                            "key": "pbs.twimg.com/ext_tw_video_thumb/999001/pu/img/cov.jpg",
                            "kind": "image",
                            "status": "saved",
                            "urls": ["https://pbs.twimg.com/ext_tw_video_thumb/999001/pu/img/cov.jpg"],
                            "path": "media/cov.jpg",
                            "bytes": len(cover_bytes),
                            "sha256": hashlib.sha256(cover_bytes).hexdigest(),
                            "source": "wayback",
                        },
                        {
                            "key": "pbs.twimg.com/media/SamePhotoStem99.jpg",
                            "kind": "image",
                            "status": "saved",
                            "urls": ["https://pbs.twimg.com/media/SamePhotoStem99.jpg?name=orig"],
                            "path": "media/orig.jpg",
                            "bytes": len(orig_photo),
                            "sha256": hashlib.sha256(orig_photo).hexdigest(),
                            "source": "live_cdn",
                        },
                    ],
                }],
                {"media/cov.jpg": cover_bytes, "media/orig.jpg": orig_photo},
            )
            res = query_media_hub(base, {"dedupe": "1"})
            # Must collapse to exactly 2 items: the video (orphan cover suppressed!) + the orig (largest) photo!
            self.assertEqual(res["total"], 2)
            kinds = {it["kind"]: it for it in res["items"]}
            self.assertEqual(kinds["video"]["path"], "media/v.mp4")
            self.assertEqual(kinds["image"]["path"], "media/orig.jpg")
            self.assertEqual(kinds["image"]["duplicate_count"], 2)


if __name__ == "__main__":
    unittest.main()
