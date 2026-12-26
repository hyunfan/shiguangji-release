"""Discover media from public, current post metadata; never a historical snapshot."""
from __future__ import annotations

import json
import math
import re
from urllib.parse import urlencode, urlsplit

from shiguangji.core.archive_support import mapping as _dict, now as utc_now
from shiguangji.platforms.extractor import GENERIC_DESCRIPTIONS, MEDIA_HOSTS, media_belongs_to_post, media_item, post_id, video_prefix
from shiguangji.sources.cancellation import safe_http_url

API_HOSTS = frozenset({"cdn.syndication.twimg.com", "api.fxtwitter.com", "api.vxtwitter.com"})
MAX_METADATA_BYTES = 2 * 1024 * 1024
_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
_MEDIA_PATH = re.compile(r"^/(?:media|tweet_video|ext_tw_video|amplify_video|tweet_video_thumb|ext_tw_video_thumb|amplify_video_thumb)/[A-Za-z0-9_./:-]+$")
_RESTRICTED_ERROR = "公开接口返回访问限制。"
_METADATA_ERRORS = {"metadata_too_large", "unexpected_metadata_redirect", "metadata_not_json",
                    "invalid_metadata_shape", "mirror_api_error"}


def syndication_token(pid: str) -> str:
    """Public embed cache token, equivalent to JavaScript Number.toString(36)."""
    if not re.fullmatch(r"[0-9]{1,25}", str(pid)):
        raise ValueError("Invalid post ID")
    value = float(pid) / 1e15 * math.pi
    integer, digits = int(value), []
    fraction, delta = value - integer, math.ulp(value) / 2
    while fraction > delta:
        fraction, delta = fraction * 36, delta * 36
        digit = int(fraction)
        fraction -= digit
        digits.append(digit)
        if fraction > 0.5 and fraction + delta > 1:
            for index in range(len(digits) - 1, -1, -1):
                if digits[index] < 35:
                    digits[index] += 1
                    break
                digits[index] = 0
            else:
                integer += 1
            break
    head = ""
    while integer:
        head, integer = _DIGITS[integer % 36] + head, integer // 36
    return (head + "".join(_DIGITS[x] for x in digits)).replace("0", "") or "0"


def safe_media(value):
    """Reject arbitrary hosts, paths, credentials, ports and redirect gadgets."""
    u = safe_http_url(value, https_only=True)
    if (not u or u.hostname not in MEDIA_HOSTS or not _MEDIA_PATH.fullmatch(u.path)
            or any(segment in {".", ".."} for segment in u.path.split("/"))):
        return None
    return media_item(value)


def _list(value):
    return value if isinstance(value, list) else []


def _rank(variant):
    try:
        return float(variant.get("bitrate") or 0)
    except (ValueError, TypeError):
        return 0


def _items(tweet, source, pid, handle):
    if source == "syndication":
        entries = _list(tweet.get("mediaDetails")) + _list(tweet.get("photos"))
        if isinstance(tweet.get("video"), dict):
            entries.append(tweet["video"])
    else:
        media = _dict(tweet.get("media"))
        entries = _list(media.get("all")) + _list(media.get("photos")) + _list(media.get("videos"))
    result = []
    for entry in entries:
        if not isinstance(entry, dict) or not media_belongs_to_post(entry, pid):
            continue
        for field in ("media_url_https", "thumbnail_url", "poster", "url"):
            if item := safe_media(entry.get(field)):
                result.append(item)
        variants = _list(_dict(entry.get("video_info")).get("variants")) or _list(entry.get("variants"))
        valid = [m for v in sorted((v for v in variants if isinstance(v, dict)), key=_rank, reverse=True)
                 if (m := safe_media(v.get("url") or v.get("src")))]
        if chosen := ([m for m in valid if m["kind"] == "video"] or [m for m in valid if m["kind"] == "hls"]):
            chosen[0]["urls"] = list(dict.fromkeys(u for m in chosen for u in m["urls"]))
            result.append(chosen[0])
    deduplicated = {}
    for item in result:
        identity = (video_prefix(item["key"]) or item["key"]) if item["kind"] == "video" else item["key"]
        if identity in deduplicated:
            deduplicated[identity]["urls"] = list(dict.fromkeys(deduplicated[identity]["urls"] + item["urls"]))
        else:
            deduplicated[identity] = item
    return list(deduplicated.values())


def _restricted(data):
    if (any(data.get(k) is True for k in ("protected", "is_private", "age_restricted", "requires_login"))
            or _dict(data.get("user") or data.get("author")).get("protected") is True
            or str(data.get("message", "")).upper() in {"PRIVATE_TWEET", "PROTECTED_TWEET", "LOGIN_REQUIRED", "AGE_RESTRICTED"}):
        return True
    if data.get("__typename") == "TweetTombstone":
        tombstone = json.dumps(data.get("tombstone", {}), ensure_ascii=False).lower()
        return any(s in tombstone for s in ("age-restricted", "age restricted", "log in", "sign in", "protected", "private account"))
    return False


def author_matches(post, author):
    if not isinstance(author, dict):
        return False
    expected = set(post.get('author_ids', []))
    uid = str(author.get('id_str') or author.get('id') or author.get('rest_id') or '')
    return (uid.isdigit() and expected == {uid}) if expected else str(author.get('screen_name', '')).lower() == post.get('username', '').lower()


def _public_sources(pid, handle, enable_mirrors, *, fast_stop=False):
    syndication = ("syndication", "https://cdn.syndication.twimg.com/tweet-result?" + urlencode(
        {"id": pid, "lang": "en", "token": syndication_token(pid)}))
    if not enable_mirrors:
        return [syndication]
    mirrors = [("fxtwitter", f"https://api.fxtwitter.com/{handle}/status/{pid}"),
               ("vxtwitter", f"https://api.vxtwitter.com/{handle}/status/{pid}")]
    return mirrors + [syndication] if fast_stop else [syndication] + mirrors


def _fetch_metadata(url, fetch, check):
    body, meta = fetch(url, MAX_METADATA_BYTES, headers={"Accept": "application/json"})
    check()
    if not isinstance(body, bytes) or len(body) > MAX_METADATA_BYTES:
        raise ValueError("metadata_too_large")
    meta = _dict(meta)
    final, expected = urlsplit(meta.get("url") or url), urlsplit(url)
    if (final.scheme, final.netloc, final.path, final.query) != ("https", expected.netloc, expected.path, expected.query):
        raise ValueError("unexpected_metadata_redirect")
    content_type = str(meta.get("content_type", "")).lower()
    if content_type and "json" not in content_type:
        raise ValueError("metadata_not_json")
    data = json.loads(body.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("invalid_metadata_shape")
    return data


def _source_tweet(source, data):
    if _restricted(data):
        return None, "restricted", _RESTRICTED_ERROR
    if data.get("__typename") == "TweetTombstone" or not data or data.get("code") == 404:
        return None, "not_found", "公开接口没有可用帖子。"
    tweet = _dict(data.get("tweet")) if source == "fxtwitter" else data
    if _restricted(tweet):
        return None, "restricted", _RESTRICTED_ERROR
    if source == "fxtwitter" and data.get("code") != 200:
        raise ValueError("mirror_api_error")
    if source == 'vxtwitter':
        if data.get('error'):
            raise ValueError('mirror_api_error')
        entries = _list(data.get('media_extended')) + [{'url': u} for u in _list(data.get('mediaURLs'))]
        tweet = {'id_str': data.get('tweetID'), 'author': {'screen_name': data.get('user_screen_name')},
                 'url': data.get('tweetURL'), 'text': data.get('text'), 'media': {'all': entries}}
    return tweet, "", ""


def _recover_text(post, tweet, author, source, url, now, pid):
    text = tweet.get('full_text') or tweet.get('text')
    if not (isinstance(text, str) and text.strip() and len(text) <= 200000) or text.strip().lower() in GENERIC_DESCRIPTIONS:
        return
    post.update(text=text.strip(), text_source='public_metadata', content_status='recovered',
                content_reason='', content_note='', text_provenance={
                    'source': source, 'url': url, 'scope': 'current_public', 'checked_at': now, 'post_id': pid,
                    'author_id': str(author.get('id_str') or author.get('id') or author.get('rest_id') or ''),
                    'username': str(author.get('screen_name') or '')})


def _record_failure(report, exc):
    code = getattr(exc, "code", None) or getattr(exc, "status", None)
    if callable(close := getattr(exc, "close", None)):
        close()
    report.update(status="not_found" if code == 404 else "rate_limited" if code == 429 else "unavailable",
                  error=str(exc) if isinstance(exc, ValueError) and str(exc) in _METADATA_ERRORS else
                        f"HTTP {code}" if isinstance(code, int) else type(exc).__name__)


def discover(post, fetch, check, log, enable_mirrors=False, recover_text=False, *, fast_stop=False):
    """Return validated media and update post['source_checks'] diagnostics."""
    pid, handle = str(post.get("id", "")), str(post.get("username", "")).lower()
    if not re.fullmatch(r"[0-9]{1,25}", pid) or not re.fullmatch(r"[a-z0-9_]{1,15}", handle):
        raise ValueError("Public media discovery requires an exact post ID and username")
    checks = post.get("source_checks") if isinstance(post.get("source_checks"), dict) else post.setdefault("source_checks", {})
    if not isinstance(checks, dict):
        checks = post["source_checks"] = {}
    found, gated, fx_not_found = {}, post.get("content_reason") == "restricted", False
    for source, url in _public_sources(pid, handle, enable_mirrors, fast_stop=fast_stop):
        check()
        now = utc_now()
        report = checks[source] = {"source": source, "checked_at": now, "evidence_url": url,
                                   "scope": "current_public", "status": "pending", "media": 0, "error": ""}
        try:
            if gated:
                report.update(status="restricted", error="该帖子存在登录、隐私或年龄限制，已跳过公开来源查询。")
                continue
            tweet, status, error = _source_tweet(source, _fetch_metadata(url, fetch, check))
            if status:
                gated = gated or status == "restricted"
                report.update(status=status, error=error)
                if fast_stop and source == "fxtwitter" and status == "not_found":
                    fx_not_found = True
                    break
                continue
            author = _dict(tweet.get("user") if source == "syndication" else tweet.get("author"))
            if str(tweet.get("id_str") or tweet.get("id") or "") != pid or not author_matches(post, author):
                report.update(status="identity_mismatch", error="返回的帖子 ID 或作者与目标不一致，未采用。")
                continue
            if tweet.get("url") and post_id(tweet["url"]) != pid:
                report.update(status="identity_mismatch", error="返回的帖子链接与目标不一致，未采用。")
                continue
            if recover_text and not post.get('text'):
                _recover_text(post, tweet, author, source, url, now, pid)
            items = _items(tweet, source, pid, str(author.get('screen_name') or handle).lower())
            own = set()
            for item in items:
                own.add(item["key"])
                if item["key"] in found:
                    found[item["key"]]["urls"] = list(dict.fromkeys(found[item["key"]]["urls"] + item["urls"]))
                else:
                    found[item["key"]] = {**item, "source": source, "evidence_url": url,
                                          "discovered_at": now, "source_kind": "current_public"}
            report.update(status="found" if own else "no_media", media=len(own))
            if fast_stop and own:
                break
            if recover_text and post.get('text'):
                report['text_recovered'] = True
                if own or not any(tok in post['text'] for tok in ('t.co/', 'pic.twitter.com/')):
                    break
        except Exception as exc:
            if type(exc).__name__ in {"Cancelled", "CancelledError"}:
                raise
            check()
            _record_failure(report, exc)
            if fast_stop and source == "fxtwitter" and report.get("status") == "not_found":
                fx_not_found = True
                break
        finally:
            log(f"公开媒体来源 {source}：帖子 {pid}，{report['status']}，候选 {report['media']} 项。")
        if fast_stop and fx_not_found:
            break
    return list(found.values())
