"""Discover posts and media from Wayback public mirror/Nitter snapshots and Common Crawl pages.

All discovery stays strictly inside public archives (web.archive.org & Common Crawl)
and enforces explicit author/post-ID verification; quoted tweets and foreign authors
are always excluded.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from shiguangji.core.archive_support import age_seconds, now, replay
from shiguangji.core.core_errors import ArchiveError
from shiguangji.platforms.account_identity import search_handles
from shiguangji.platforms.extractor import Document, blank_post, extract, media_item, merge_post, post_id
from shiguangji.sources.archived_sources import (
    _extract_post_snapshot,
    _html_restricted,
    _mirror_html_media,
    _own_nodes,
    decoded_media_urls,
)
from shiguangji.sources.commoncrawl_source import CommonCrawlSource
from shiguangji.sources.source_http import SourceClient

WAYBACK_MIRROR_TARGETS = (
    ("api.fxtwitter.com", "/status/", "fxtwitter"),
    ("api.vxtwitter.com", "/status/", "vxtwitter"),
    ("nitter.net", "", "nitter"),
    ("xcancel.com", "", "nitter"),
    ("fxtwitter.com", "/status/", "mirror_html"),
    ("vxtwitter.com", "/status/", "mirror_html"),
    ("fixupx.com", "/status/", "mirror_html"),
)
MAX_MIRROR_FETCHES_PER_BATCH = 20
_RE_STATUS = re.compile(r"/([a-z0-9_]{1,15})/status(?:es)?/([0-9]{1,25})(?:/|\?|$)", re.I)


def _nitter_timeline_posts(raw, handle):
    """Extract owned posts (text + photos + videos) from a Nitter/XCancel timeline or status page."""
    if _html_restricted(raw):
        return []
    doc = Document(raw)
    containers = [n for n in doc.root.walk() if n.has_class("main-tweet") or n.has_class("timeline-item")]
    posts = {}
    for container in containers[:80]:
        if any(n.has_class("retweet-header") for n in _own_nodes(container)):
            continue
        nodes = list(_own_nodes(container))
        pid = ""
        for node in nodes:
            href = node.attrs.get("href", "").split("#", 1)[0]
            if not href:
                continue
            normalized = ("https://twitter.com" + href) if href.startswith("/") else re.sub(
                r"^https?://(?:nitter\.net|xcancel\.com|nitter\.poast\.org)/", "https://twitter.com/", href, flags=re.I)
            if cand := post_id(normalized, handle):
                pid = cand
                break
        if not pid:
            continue
        text_nodes = [n for n in nodes if n.has_class("tweet-content")]
        text = " ".join(" ".join(n.text().split()) for n in text_nodes).strip()
        attr_blob = " ".join(str(v) for n in nodes for v in n.attrs.values())
        urls = decoded_media_urls(attr_blob, include_images=True)
        media = [it for u in urls if (it := media_item(u))]
        if not text and not media:
            continue
        p = blank_post(pid, handle)
        if text:
            p["text"], p["text_source"] = text, "html"
        p["media"] = media
        posts[pid] = merge_post(posts[pid], p) if pid in posts else p
    return list(posts.values())


def _mirror_html_post(raw, handle, pid):
    if _html_restricted(raw):
        return None
    doc = Document(raw)
    desc = ""
    for node in doc.root.walk():
        if node.tag == "meta":
            key = (node.attrs.get("property") or node.attrs.get("name") or "").lower()
            content = (node.attrs.get("content") or "").strip()
            if key in {"og:description", "twitter:description"} and content and not desc:
                desc = content
    urls = _mirror_html_media(raw, pid, handle, include_images=True)
    media = [it for u in urls if (it := media_item(u))]
    if not desc and not media:
        return None
    p = blank_post(pid, handle)
    if desc:
        p["text"], p["text_source"] = desc, "metadata"
    p["media"] = media
    return p


def _load_seen(collector, key):
    raw = collector.setting(key)
    try:
        data = json.loads(raw) if raw else []
        return set(data) if isinstance(data, list) else set()
    except (ValueError, TypeError):
        return set()


def _save_seen(collector, key, seen):
    collector.setting(key, json.dumps(sorted(seen)[-2000:]))


def _discover_wayback_mirrors(collector, handles):
    if not hasattr(collector.client, "cdx_pages") or not hasattr(collector.client, "text"):
        return 0, 0
    if not collector.retry_policy.host_allowed("web.archive.org"):
        return 0, 0
    seen_captures = _load_seen(collector, "mirror_seen_v1")
    fetched = new_posts = new_media = consecutive_errors = 0
    saved_attempts = getattr(collector.client, "attempts", None)
    stop_mirrors = False
    for handle in handles[:3]:
        if stop_mirrors:
            break
        for host, suffix, kind in WAYBACK_MIRROR_TARGETS:
            collector.client.check()
            if not collector.retry_policy.host_allowed("web.archive.org"):
                stop_mirrors = True
                break
            query_url = f"{host}/{handle}{suffix}"
            prev = collector.store.db.execute("SELECT updated,error FROM queries WHERE url=?", (query_url,)).fetchone()
            if prev and not prev[1]:
                try:
                    if 0 <= age_seconds(prev[0]) < 86400:
                        continue
                except (ValueError, TypeError):
                    pass
            hosts_map = getattr(collector.retry_policy, "data", {}).get("hosts")
            saved_host_state = dict(hosts_map["web.archive.org"]) if isinstance(hosts_map, dict) and "web.archive.org" in hosts_map else (False if isinstance(hosts_map, dict) else None)
            if isinstance(saved_attempts, int) and saved_attempts > 1:
                collector.client.attempts = 1
            records = []
            try:
                for page, _ in collector.client.cdx_pages(query_url, "prefix"):
                    records.extend(page)
                    if len(records) >= 500:
                        break
                collector.store.db.execute("INSERT OR REPLACE INTO queries VALUES(?,?,?)", (query_url, now(), ""))
                collector.store.db.commit()
                consecutive_errors = 0
            except ArchiveError as err:
                if saved_host_state is not None and isinstance(hosts_map, dict):
                    if saved_host_state is False:
                        hosts_map.pop("web.archive.org", None)
                    else:
                        hosts_map["web.archive.org"] = saved_host_state
                consecutive_errors += 1
                if getattr(err, "reason", "") == "retry_cooldown" or consecutive_errors >= 2:
                    stop_mirrors = True
                    break
                continue
            finally:
                if saved_attempts is not None:
                    collector.client.attempts = saved_attempts
            # Register every status post ID discovered in mirror CDX right away.
            candidates = []
            existing_ids = {p["id"] for p in collector.store.posts()}
            blanks = []
            for row in records:
                orig = row.get("original", "")
                ts = row.get("timestamp", "")
                if not ts or not orig:
                    continue
                m = _RE_STATUS.search(urlsplit(orig).path)
                if m and m[1].lower() == handle.lower():
                    pid = m[2]
                    if pid not in existing_ids:
                        existing_ids.add(pid)
                        blanks.append(blank_post(pid, handle))
                    ckey = f"{ts}|{orig}"
                    if ckey not in seen_captures:
                        candidates.append((ts, orig, pid, ckey))
                elif kind == "nitter":
                    path_part = urlsplit(orig).path.strip("/").lower()
                    if path_part == handle.lower() or path_part.startswith(handle.lower() + "/media"):
                        ckey = f"{ts}|{orig}"
                        if ckey not in seen_captures:
                            candidates.append((ts, orig, "", ckey))
            if blanks:
                collector.store.put_posts(blanks)
                new_posts += len(blanks)
            for ts, orig, pid, ckey in sorted(candidates, reverse=True):
                if fetched >= MAX_MIRROR_FETCHES_PER_BATCH:
                    break
                collector.client.check()
                if not collector.retry_policy.host_allowed("web.archive.org"):
                    break
                if isinstance(saved_attempts, int) and saved_attempts > 1:
                    collector.client.attempts = 1
                try:
                    body = collector.client.text(replay(ts, orig))
                    seen_captures.add(ckey)
                    fetched += 1
                    parsed = []
                    if kind in {"fxtwitter", "vxtwitter"} and pid:
                        text, items, st = _extract_post_snapshot(body, kind, {"id": pid, "username": handle})
                        if st == "found":
                            p = blank_post(pid, handle)
                            if text:
                                p["text"], p["text_source"] = text, "json"
                            p["media"] = items
                            parsed.append(p)
                    elif kind == "nitter":
                        parsed.extend(_nitter_timeline_posts(body, handle))
                    elif kind == "mirror_html" and pid:
                        if p := _mirror_html_post(body, handle, pid):
                            parsed.append(p)
                    if parsed:
                        for p in parsed:
                            new_media += len(p.get("media", []))
                        collector.store.put_posts(parsed)
                except ArchiveError:
                    if saved_host_state is not None and isinstance(hosts_map, dict):
                        if saved_host_state is False:
                            hosts_map.pop("web.archive.org", None)
                        else:
                            hosts_map["web.archive.org"] = saved_host_state
                    break
                finally:
                    if saved_attempts is not None:
                        collector.client.attempts = saved_attempts
    _save_seen(collector, "mirror_seen_v1", seen_captures)
    return new_posts, new_media


def _discover_common_crawl_pages(collector, handles, *, cc_source=None):
    if not collector.options.get("common_crawl", True):
        return 0, 0
    if not hasattr(collector, "folder"):
        return 0, 0
    if cc_source is None:
        # Avoid live Common Crawl network calls when running under offline fixture clients.
        if type(collector.client).__name__ != "Client":
            return 0, 0
        http = SourceClient(collector.stop, collector.log, collector.options.get("proxy", ""), budget=collector.budget)
        http.retry_policy = collector.retry_policy
        cc_source = CommonCrawlSource(http.fetch, http.check, collector.log, max_indexes=3, cache_dir=collector.folder.parent)
    cc = cc_source
    new_posts = new_media = 0
    existing_ids = {p["id"] for p in collector.store.posts()}
    for handle in handles[:2]:
        key = f"cc_pages_checked:{handle}"
        prev = collector.setting(key)
        if prev and not collector.options.get("force_recheck"):
            try:
                if 0 <= age_seconds(prev) < 86400:
                    continue
            except (ValueError, TypeError):
                pass
        try:
            pids, pages = cc.discover_account_pages(handle, max_indexes=3, max_pages=10)
        except Exception as error:
            if type(error).__name__ in {"Cancelled", "CancelledError"} or getattr(error, "batch_stop", False):
                raise
            continue
        blanks = [blank_post(pid, handle) for pid in pids if pid not in existing_ids]
        for b in blanks:
            existing_ids.add(b["id"])
        if blanks:
            collector.store.put_posts(blanks)
            new_posts += len(blanks)
        for page in pages:
            host = (urlsplit(page["url"]).hostname or "").lower()
            parsed = []
            if host in {"nitter.net", "xcancel.com"}:
                parsed = _nitter_timeline_posts(page["body"], handle)
            elif host in {"fxtwitter.com", "vxtwitter.com", "fixupx.com"}:
                if p := _mirror_html_post(page["body"], handle, page["post_id"]):
                    parsed = [p]
            else:
                parsed = extract(page["body"], page["url"], page["timestamp"], handle)
            if parsed:
                for p in parsed:
                    new_media += len(p.get("media", []))
                collector.store.put_posts(parsed)
        collector.setting(key, now())
    return new_posts, new_media


def discover_mirror_archives(collector):
    """Expand post & media discovery via Wayback public mirror/Nitter captures and Common Crawl pages."""
    if not collector.options.get("multi_source") or collector.options.get("mode", "full") not in {"full", "discover"}:
        return
    if collector.options.get("_skip_pages"):
        return
    handles = search_handles(collector.identity)
    wb_posts = wb_media = cc_posts = cc_media = 0
    for fn_name, fn in (("wayback_mirrors", _discover_wayback_mirrors), ("common_crawl_pages", _discover_common_crawl_pages)):
        try:
            posts, media = fn(collector, handles)
            if fn_name == "wayback_mirrors":
                wb_posts, wb_media = posts, media
            else:
                cc_posts, cc_media = posts, media
        except Exception as error:
            if (type(error).__name__ in {"Cancelled", "CancelledError", "StorageLow", "RunLimit"}
                    or getattr(error, "batch_stop", False)):
                raise
            collector.log(f"扩展镜像发现（{fn_name}）跳过：{error}")
    total_posts, total_media = wb_posts + cc_posts, wb_media + cc_media
    if total_posts or total_media:
        collector.log(f"扩展历史镜像与 Common Crawl 页面发现：新增 {total_posts} 条帖子线索、发现 {total_media} 项媒体链接。")
        collector.checkpoint("running")
