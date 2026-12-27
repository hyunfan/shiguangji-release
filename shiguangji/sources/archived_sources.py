"""Bounded discovery of known video identities in historical public embeds."""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, parse_qsl, urlencode, unquote, urlsplit, urlunsplit

from shiguangji.core.archive_support import now as utc_now
from shiguangji.core.archive_urls import unescape_urls
from shiguangji.platforms.extractor import Document, Node, X_HOSTS, image_stem, original_url, post_id, video_prefix
from shiguangji.sources.cancellation import safe_http_url
from shiguangji.sources.public_sources import _items, _restricted, author_matches, safe_media

CDX = "https://web.archive.org/cdx/search/cdx"
INDEX_LIMIT = 256 * 1024
PAGE_LIMIT = 2 * 1024 * 1024
SYNDICATION_HOSTS = {"cdn.syndication.twimg.com", "syndication.twitter.com", "syndication.twimg.com"}
NITTER_HOSTS = {"nitter.net", "xcancel.com", "nitter.poast.org"}
MIRROR_HTML_HOSTS = {"fxtwitter.com", "vxtwitter.com", "fixupx.com", "fixvx.com"}
TRACKING = {"embed_source", "ref_src", "ref_url", "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content"}
_PLAYER = re.compile(r"/i/(?:videos(?:/tweet)?|cards/tfw/v1)/([0-9]+)/?")
_BLOCKED_CLASSES = {"quote", "quote-big", "quote-card", "quoted-tweet", "tweet-quote", "QuoteTweet"}


def _url(value):
    if not isinstance(value, str):
        raise ValueError("invalid_source_url")
    u = safe_http_url(original_url(value), max_len=8192)
    if u is None:
        raise ValueError("invalid_source_url")
    return u


def _without_tracking(url):
    u = _url(url)
    pairs = parse_qsl(u.query, keep_blank_values=True, max_num_fields=50)
    kept = [(k, v) for k, v in pairs if k.lower() not in TRACKING]
    return url if len(kept) == len(pairs) else urlunsplit((u.scheme, u.netloc, u.path, urlencode(kept), ""))


def endpoint_kind(url, pid, handle):
    """Recognize only explicit, single-post endpoint identities."""
    try:
        u = _url(url)
        if u.hostname in X_HOSTS:
            match = _PLAYER.fullmatch(u.path)
            return "player" if match and match[1] == pid else ""
        if u.hostname in NITTER_HOSTS:
            return "nitter" if re.fullmatch(rf"/{re.escape(handle)}/status/{re.escape(pid)}/?", u.path, re.I) else ""
        if u.hostname in MIRROR_HTML_HOSTS:
            return "mirror_html" if re.fullmatch(rf"/{re.escape(handle)}/status/{re.escape(pid)}/?", u.path, re.I) else ""
        if u.hostname in {"api.fxtwitter.com", "api.vxtwitter.com"}:
            if re.fullmatch(rf"/{re.escape(handle)}/status/{re.escape(pid)}/?", u.path, re.I):
                return "fxtwitter" if u.hostname == "api.fxtwitter.com" else "vxtwitter"
            return ""
        if u.hostname == "api.twitter.com" and u.path == "/1.1/statuses/show.json":
            query = parse_qs(u.query, keep_blank_values=True, max_num_fields=50)
            return "statuses_show" if query.get("id") == [pid] else ""
        if u.hostname in SYNDICATION_HOSTS:
            query = parse_qs(u.query, keep_blank_values=True, max_num_fields=50)
            if u.path == "/tweet-result" and query.get("id") == [pid]:
                return "syndication"
            if u.path == "/tweets.json" and len(query.get("ids", [])) == 1:
                ids = query["ids"][0].split(",")
                if len(ids) <= 20 and pid in ids and all(re.fullmatch(r"[0-9]{1,25}", v) for v in ids):
                    return "tweets_json"
    except (ValueError, TypeError):
        pass
    return ""


def query_plans(post, observed_urls=()):
    pid, handle = str(post.get("id", "")), str(post.get("username", "")).lower()
    if not re.fullmatch(r"[0-9]{1,25}", pid) or not re.fullmatch(r"[a-z0-9_]{1,15}", handle):
        raise ValueError("An exact post ID and username are required")
    plans, seen = [], set()

    def add(url, match, observed_at=""):
        if (kind := endpoint_kind(url, pid, handle)) and (url, match) not in seen:
            seen.add((url, match))
            plans.append({"url": url, "match": match, "kind": kind, "observed_at": observed_at})

    for observed in list(observed_urls)[:30]:
        if isinstance(observed, (tuple, list)):
            if not observed:
                continue
            url, evidence = observed[0], str(observed[1]) if len(observed) > 1 else ""
        else:
            url, evidence = observed, "observed-url"
        if not isinstance(url, str):
            continue
        try:
            url = original_url(url)
            if not endpoint_kind(url, pid, handle):
                continue
            if (canonical := _without_tracking(url)) != url:
                add(canonical, "exact", evidence)
            add(url, "exact", evidence)
        except ValueError:
            continue
    add(f"https://cdn.syndication.twimg.com/tweet-result?id={pid}", "prefix")
    for host in ("cdn.syndication.twimg.com", "syndication.twitter.com", "syndication.twimg.com"):
        add(f"https://{host}/tweets.json?ids={pid}", "prefix")
    add(f"https://api.fxtwitter.com/{handle}/status/{pid}", "exact")
    add(f"https://api.vxtwitter.com/{handle}/status/{pid}", "exact")
    add(f"https://api.twitter.com/1.1/statuses/show.json?id={pid}", "prefix")
    add(f"https://nitter.net/{handle}/status/{pid}", "exact")
    add(f"https://xcancel.com/{handle}/status/{pid}", "exact")
    add(f"https://fxtwitter.com/{handle}/status/{pid}", "exact")
    add(f"https://vxtwitter.com/{handle}/status/{pid}", "exact")
    return plans


def _same_endpoint(plan, original, pid, handle):
    if endpoint_kind(original, pid, handle) != plan["kind"]:
        return False
    expected, actual = _url(plan["url"]), _url(original)
    if (expected.hostname, expected.path) != (actual.hostname, actual.path):
        return False
    return plan["match"] == "prefix" or sorted(parse_qsl(expected.query, keep_blank_values=True)) == sorted(parse_qsl(actual.query, keep_blank_values=True))


def _related(target, candidate):
    if not candidate:
        return False
    tkind = target.get("kind")
    if tkind == "image":
        if candidate["kind"] != "image":
            return False
        tkey = str(target.get("key", ""))
        return candidate["key"] == tkey or (tkey.startswith("pbs.twimg.com/") and image_stem(candidate["key"]) == image_stem(tkey))
    if candidate["kind"] not in {"video", "hls"}:
        return False
    key = str(target.get("key", ""))
    return key == candidate["key"] or bool((pfx := video_prefix(key)) and candidate["key"].startswith(pfx))


def decoded_media_urls(value, *, include_images=False):
    """Decode at most two URL-encoding layers, never evaluate embedded script."""
    if not isinstance(value, str):
        return []
    value = unescape_urls(value)
    for _ in range(2):
        if (decoded := unquote(value)) == value:
            break
        value = decoded
    found = []
    pattern = (r'''(?<![A-Za-z0-9_.-])(?:(?:https?:)?//)?(?:video|pbs)\.twimg\.com/[^\s"'<>\\]+'''
               if include_images else r'''(?<![A-Za-z0-9_.-])(?:(?:https?:)?//)?video\.twimg\.com/[^\s"'<>\\]+''')
    allowed = {"video", "hls", "image"} if include_images else {"video", "hls"}
    for token in re.findall(pattern, value):
        url = token if token.startswith("https://") else "https://" + re.sub(r"^(?:http:)?//", "", token)
        item = safe_media(url)
        if item and item["kind"] in allowed and url not in found:
            found.append(url)
    if include_images:
        for token in re.findall(r'/pic/(?:orig/)?media(?:%2F|/)([A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp|gif))', value, re.I):
            url = f"https://pbs.twimg.com/media/{token}"
            if safe_media(url) and url not in found:
                found.append(url)
    return found


def _own_nodes(node):
    if node.tag in {"script", "style"} or any(node.has_class(name) for name in _BLOCKED_CLASSES):
        return
    yield node
    for child in node.children:
        if isinstance(child, Node):
            yield from _own_nodes(child)


def _nitter_media(raw, pid, handle, *, include_images=False):
    document = Document(raw)
    containers = [n for n in document.root.walk() if n.has_class("main-tweet")] or [n for n in document.root.walk() if n.has_class("timeline-item")]
    for container in containers[:30]:
        nodes = list(_own_nodes(container))
        for node in nodes:
            href = node.attrs.get("href", "").split("#", 1)[0]
            href = ("https://twitter.com" + href) if href.startswith("/") else re.sub(
                r"^https?://(?:nitter\.net|xcancel\.com|nitter\.poast\.org)/", "https://twitter.com/", href, flags=re.I)
            if post_id(href, handle) == pid:
                return decoded_media_urls(" ".join(str(v) for n in nodes for v in n.attrs.values()), include_images=include_images)
    return []


def _mirror_html_media(raw, pid, handle, *, include_images=False):
    document = Document(raw)
    urls = []
    for node in document.root.walk():
        if node.tag == "meta":
            key = (node.attrs.get("property") or node.attrs.get("name") or "").lower()
            content = node.attrs.get("content", "")
            if key in {"og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream",
                       "og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src"}:
                urls.extend(decoded_media_urls(content, include_images=include_images))
    return list(dict.fromkeys(urls))


def _parse_json(raw):
    raw = raw.strip().removeprefix("/**/").strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        match = re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*\s*\((.*)\)\s*;?", raw, re.S)
        if not match:
            raise
        return json.loads(match[1])


def _tweet_objects(data, pid):
    queue, visited = [data], 0
    while queue and visited < 100:
        value, visited = queue.pop(0), visited + 1
        if isinstance(value, list):
            queue.extend(value[:30])
        elif isinstance(value, dict):
            if str(value.get("id_str") or value.get("id") or "") == pid:
                yield value
                continue
            if isinstance(value.get(pid), dict):
                keyed = value[pid]
                queue.append(keyed if keyed.get("id_str") or keyed.get("id") else {**keyed, "id_str": pid})
            queue.extend(value[k] for k in ("tweets", "body", "data", "results") if isinstance(value.get(k), (dict, list)))


def _html_restricted(raw):
    text = Document(raw).root.text().lower()
    return any(p in text for p in ("age-restricted", "age restricted", "log in to view", "sign in to view",
               "these tweets are protected", "this account is private", "this account’s posts are protected"))


def _normalize_media(value, depth=0):
    if depth > 8:
        return value
    if isinstance(value, list):
        return [_normalize_media(item, depth + 1) for item in value[:50]]
    if isinstance(value, dict):
        result = {}
        for k, child in value.items():
            decoded = decoded_media_urls(child) if k in {"url", "src", "media_url_https", "poster", "thumbnail_url"} and isinstance(child, str) else []
            result[k] = decoded[0] if len(decoded) == 1 else _normalize_media(child, depth + 1)
        return result
    return value


def _extract(raw, kind, post, target):
    pid, handle, urls = str(post["id"]), post["username"].lower(), []
    if kind in {"syndication", "tweets_json", "statuses_show"}:
        try:
            data = _parse_json(raw)
        except (ValueError, RecursionError):
            return [], "invalid_metadata"
        if isinstance(data, dict) and _restricted(data):
            return [], "restricted"
        for tweet in _tweet_objects(data, pid):
            if _restricted(tweet):
                return [], "restricted"
            if not author_matches(post, tweet.get("user") or tweet.get("author") or {}):
                continue
            normalized = dict(tweet)
            if not normalized.get("mediaDetails"):
                entities = normalized.get("extended_entities") or normalized.get("entities") or {}
                if isinstance(entities, dict):
                    normalized["mediaDetails"] = entities.get("media", [])
            for key in ("mediaDetails", "video", "photos"):
                if key in normalized:
                    normalized[key] = _normalize_media(normalized[key])
            for item in _items(normalized, "syndication", pid, handle):
                urls.extend(item.get("urls", []))
    elif kind in {"fxtwitter", "vxtwitter"}:
        try:
            data = _parse_json(raw)
        except (ValueError, RecursionError):
            return [], "invalid_metadata"
        if not isinstance(data, dict):
            return [], "invalid_metadata"
        if _restricted(data):
            return [], "restricted"
        if kind == "fxtwitter":
            tweet = data.get("tweet") if isinstance(data.get("tweet"), dict) else {}
            if _restricted(tweet):
                return [], "restricted"
            author = tweet.get("author") if isinstance(tweet.get("author"), dict) else {}
            if str(tweet.get("id_str") or tweet.get("id") or "") == pid and author_matches(post, author):
                normalized = _normalize_media(tweet)
                for item in _items(normalized, "fxtwitter", pid, handle):
                    urls.extend(item.get("urls", []))
        else:
            author = {"screen_name": data.get("user_screen_name")}
            if str(data.get("tweetID") or "") == pid and author_matches(post, author):
                entries = ([e for e in data.get("media_extended", []) if isinstance(e, dict)] if isinstance(data.get("media_extended"), list) else [])
                entries += [{"url": u} for u in (data.get("mediaURLs") if isinstance(data.get("mediaURLs"), list) else []) if isinstance(u, str)]
                tweet = {"media": {"all": _normalize_media(entries)}}
                for item in _items(tweet, "vxtwitter", pid, handle):
                    urls.extend(item.get("urls", []))
    else:
        if _html_restricted(raw):
            return [], "restricted"
        want_img = target.get("kind") == "image"
        if kind == "nitter":
            urls = _nitter_media(raw, pid, handle, include_images=want_img)
        elif kind == "mirror_html":
            urls = _mirror_html_media(raw, pid, handle, include_images=want_img)
        else:
            urls = decoded_media_urls(raw, include_images=want_img)
    matched = []
    want_img = target.get("kind") == "image"
    for raw_url in urls:
        for url in decoded_media_urls(raw_url, include_images=want_img):
            if _related(target, safe_media(url)) and url not in matched:
                matched.append(url)
    return matched, "found" if matched else "not_found"


class ArchivedSources:
    def __init__(self, read, check=lambda: None, log=lambda message: None, max_queries=12, max_captures=3, max_records=30):
        self.read, self.check, self.log = read, check, log
        self.max_queries = max(1, min(int(max_queries), 12))
        self.max_captures = max(1, min(int(max_captures), 3))
        self.max_records = max(1, min(int(max_records), 100))
        self.last_report, self.summary = [], {}

    def _read(self, url, limit):
        self.check()
        result = self.read(url, limit)
        self.check()
        raw, meta = result if isinstance(result, tuple) else (result, {})
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8-sig")
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > limit:
            raise ValueError("response_too_large")
        final = meta.get("url", url) if isinstance(meta, dict) else url
        received = safe_http_url(final, https_only=True)
        if not received or received.hostname != "web.archive.org":
            raise ValueError("unexpected_archive_redirect")
        if (url.startswith(CDX + "?") and received.path != "/cdx/search/cdx") or (
                not url.startswith(CDX + "?") and not re.match(r"^/web/[0-9]{14}[a-z_]*/https?://", received.path)):
            raise ValueError("unexpected_archive_redirect")
        return raw, final

    def discover(self, post, target, observed_urls=()):
        plans = query_plans(post, observed_urls)
        pid, handle = str(post["id"]), post["username"].lower()
        self.last_report = []
        report = self.summary = {"source": "wayback_public_embed", "status": "not_found", "queries": self.last_report,
                                 "captures_checked": 0, "requests": 0, "scope": "bounded_id_prefixes_and_observed_urls",
                                 "complete": len(plans) <= self.max_queries}
        if post.get("content_reason") == "restricted":
            report["status"] = "restricted"
            return []
        if target.get("kind") not in {"video", "hls", "image"}:
            report["status"] = "unsupported"
            return []
        found, seen_captures = {}, set()
        for plan in plans[:self.max_queries]:
            self.check()
            query_url = CDX + "?" + urlencode({"url": plan["url"], "matchType": plan["match"],
                                               "fl": "timestamp,original,mimetype,statuscode,digest",
                                               "filter": "statuscode:(200|-)", "collapse": "digest",
                                               "limit": str(self.max_records), "gzip": "false"})
            entry = {**plan, "query_url": query_url, "status": "not_found", "captures_checked": 0, "evidence_urls": []}
            report["queries"].append(entry)
            try:
                report["requests"] += 1
                raw, _ = self._read(query_url, INDEX_LIMIT)
                rows = []
                for line in raw.splitlines()[:self.max_records + 1]:
                    if not (parts := line.split()):
                        continue
                    if len(parts) != 5 or not re.fullmatch(r"[0-9]{14}", parts[0]):
                        raise ValueError("invalid_index_response")
                    timestamp, original, _, status, _ = parts
                    try:
                        matches = status in {"200", "-"} and _same_endpoint(plan, original, pid, handle)
                    except (ValueError, TypeError):
                        matches = False
                    if matches:
                        rows.append((timestamp, original))
                if len(raw.splitlines()) >= self.max_records:
                    report["complete"] = False
                for timestamp, original in rows[-self.max_captures:]:
                    self.check()
                    if (timestamp, original) in seen_captures:
                        continue
                    seen_captures.add((timestamp, original))
                    evidence = f"https://web.archive.org/web/{timestamp}id_/{original}"
                    report["requests"] += 1
                    entry["captures_checked"] += 1
                    report["captures_checked"] += 1
                    entry["evidence_urls"].append(evidence)
                    body, final = self._read(evidence, PAGE_LIMIT)
                    final_original = original_url(final)
                    if not _same_endpoint(plan, final_original, pid, handle):
                        raise ValueError("unexpected_capture_redirect")
                    final_timestamp = re.match(r"^/web/([0-9]{14})", urlsplit(final).path)[1]
                    urls, status = _extract(body, plan["kind"], post, target)
                    if status == "restricted":
                        entry["status"] = report["status"] = "restricted"
                        return list(found.values())
                    if status == "invalid_metadata":
                        entry.update(status="failed", error="invalid_metadata")
                    for url in urls:
                        item = safe_media(url)
                        found.setdefault(url, {"url": url, "kind": item["kind"], "key": item["key"], "evidence_url": final,
                                               "captured_at": final_timestamp, "source": "wayback_public_embed",
                                               "endpoint": final_original, "discovered_at": utc_now()})
                    if urls:
                        entry["status"] = "found"
            except Exception as error:
                if type(error).__name__ in {"Cancelled", "CancelledError"}:
                    raise
                self.check()
                entry.update(status="failed", error=type(error).__name__)
            finally:
                self.log(f"历史公开嵌入：帖子 {pid} · {plan['kind']} · {entry['status']}。")
            if any(item["kind"] in ({"image"} if target.get("kind") == "image" else {"video"}) for item in found.values()):
                break
        report["status"] = "found" if found else "failed" if any(x["status"] == "failed" for x in report["queries"]) else "not_found"
        return list(found.values())

    def discover_post(self, post, max_queries=4):
        """Recover text and all owned photo/video media for a link-only post from Wayback embeds."""
        pid, handle = str(post.get("id", "")), str(post.get("username", "")).lower()
        if post.get("content_reason") == "restricted":
            return "", []
        order = {"syndication": 0, "fxtwitter": 1, "vxtwitter": 2, "statuses_show": 3, "tweets_json": 4}
        plans = sorted([p for p in query_plans(post) if p["kind"] in order], key=lambda p: order[p["kind"]])
        found_text, found_items = "", {}
        for plan in plans[:max_queries]:
            self.check()
            query_url = CDX + "?" + urlencode({"url": plan["url"], "matchType": plan["match"],
                                               "fl": "timestamp,original,mimetype,statuscode,digest",
                                               "filter": "statuscode:(200|-)", "collapse": "digest",
                                               "limit": "10", "gzip": "false"})
            try:
                raw, _ = self._read(query_url, INDEX_LIMIT)
                rows = []
                for line in raw.splitlines()[:11]:
                    if not (parts := line.split()) or len(parts) != 5 or not re.fullmatch(r"[0-9]{14}", parts[0]):
                        continue
                    timestamp, original, _, status, _ = parts
                    if status in {"200", "-"} and _same_endpoint(plan, original, pid, handle):
                        rows.append((timestamp, original))
                for timestamp, original in rows[-1:]:
                    self.check()
                    evidence = f"https://web.archive.org/web/{timestamp}id_/{original}"
                    body, final = self._read(evidence, PAGE_LIMIT)
                    if not _same_endpoint(plan, original_url(final), pid, handle):
                        continue
                    text, items, st = _extract_post_snapshot(body, plan["kind"], post)
                    if st == "restricted":
                        return "", []
                    if text and not found_text:
                        found_text = text
                    for item in items:
                        if item["key"] in found_items:
                            found_items[item["key"]]["urls"] = list(dict.fromkeys(found_items[item["key"]]["urls"] + item["urls"]))
                        else:
                            found_items[item["key"]] = {**item, "source": "wayback_public_embed",
                                                        "evidence_url": final, "captured_at": timestamp}
            except Exception as error:
                if type(error).__name__ in {"Cancelled", "CancelledError"} or getattr(error, "batch_stop", False):
                    raise
                self.check()
            if found_text and found_items:
                break
        return found_text, list(found_items.values())


def _extract_post_snapshot(raw, kind, post):
    """Extract verified text + all owned media (photos + videos) from an archived embed JSON."""
    pid, handle = str(post["id"]), post["username"].lower()
    try:
        data = _parse_json(raw)
    except (ValueError, RecursionError):
        return "", [], "invalid_metadata"
    if not isinstance(data, dict):
        return "", [], "invalid_metadata"
    if _restricted(data):
        return "", [], "restricted"
    text, items = "", []
    if kind in {"syndication", "tweets_json", "statuses_show"}:
        for tweet in _tweet_objects(data, pid):
            if _restricted(tweet):
                return "", [], "restricted"
            if not author_matches(post, tweet.get("user") or tweet.get("author") or {}):
                continue
            cand = tweet.get("full_text") or tweet.get("text")
            if isinstance(cand, str) and cand.strip() and not text:
                text = cand.strip()
            normalized = dict(tweet)
            if not normalized.get("mediaDetails"):
                entities = normalized.get("extended_entities") or normalized.get("entities") or {}
                if isinstance(entities, dict):
                    normalized["mediaDetails"] = entities.get("media", [])
            for key in ("mediaDetails", "video", "photos"):
                if key in normalized:
                    normalized[key] = _normalize_media(normalized[key])
            items.extend(_items(normalized, "syndication", pid, handle))
    elif kind == "fxtwitter":
        tweet = data.get("tweet") if isinstance(data.get("tweet"), dict) else {}
        if _restricted(tweet):
            return "", [], "restricted"
        author = tweet.get("author") if isinstance(tweet.get("author"), dict) else {}
        if str(tweet.get("id_str") or tweet.get("id") or "") == pid and author_matches(post, author):
            cand = tweet.get("text")
            if isinstance(cand, str) and cand.strip():
                text = cand.strip()
            items.extend(_items(_normalize_media(tweet), "fxtwitter", pid, handle))
    elif kind == "vxtwitter":
        author = {"screen_name": data.get("user_screen_name")}
        if str(data.get("tweetID") or "") == pid and author_matches(post, author):
            cand = data.get("text")
            if isinstance(cand, str) and cand.strip():
                text = cand.strip()
            entries = ([e for e in data.get("media_extended", []) if isinstance(e, dict)] if isinstance(data.get("media_extended"), list) else [])
            entries += [{"url": u} for u in (data.get("mediaURLs") if isinstance(data.get("mediaURLs"), list) else []) if isinstance(u, str)]
            items.extend(_items({"media": {"all": _normalize_media(entries)}}, "vxtwitter", pid, handle))
    return text, items, "found" if (text or items) else "not_found"
