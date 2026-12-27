"""Internet Archive transport, replay checks and CDX decoding."""
import re
import threading
import time
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, unquote_plus
from urllib.request import Request, HTTPRedirectHandler
from shiguangji.core.app_version import VERSION
from shiguangji.core.archive_support import CDX, CDX_SUCCESS_FILTER
from shiguangji.core.core_errors import ArchiveError
from shiguangji.media.media_download import download_media
from shiguangji.platforms.extractor import image_stem, media_item, original_url, post_id, video_prefix
from shiguangji.sources.cancellation import CancellableClient, build_http_opener, inflate_bounded, safe_http_url


def archive_only(url):
    u = safe_http_url(url, https_only=True)
    if not u or u.hostname not in {"web.archive.org", "archive.org"}:
        raise ArchiveError("存档跳转到了非 Internet Archive 地址，已保留链接。")


class ArchiveRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if newurl.startswith("http://web.archive.org/"):
            newurl = "https://" + newurl[7:]
        archive_only(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Client(CancellableClient):
    def __init__(self, stop=None, log=lambda x: None, proxy="", delay=1.2, attempts=3, budget=None):
        self.budget, self.stop = budget, stop or threading.Event()
        self.log, self.delay, self.attempts, self.proxy = log, delay, attempts, proxy
        self.opener = build_http_opener(ArchiveRedirect(), proxy, "代理地址应为 http://127.0.0.1:端口 或 https://主机:端口。")
        self.last, self.requests, self.retry_policy = 0, 0, None
        self._pace_lock = threading.RLock()
        self._next_slot = 0.0
        self._adaptive_delay = min(float(delay), 0.35) if delay > 0 else 0.0

    def _reserve_slot(self):
        if self.delay <= 0:
            return 0.0
        with self._pace_lock:
            now_t = time.monotonic()
            pace = min(max(0.25, self._adaptive_delay), max(float(self.delay), 2.5))
            wait_for = max(0.0, self._next_slot - now_t)
            self._next_slot = max(now_t, self._next_slot) + pace
            self.last = now_t
            return wait_for

    def _note_result(self, ok):
        if self.delay <= 0:
            return
        base = min(float(self.delay), 0.35)
        with self._pace_lock:
            if ok:
                self._adaptive_delay = max(base, self._adaptive_delay * 0.90)
            else:
                self._adaptive_delay = min(2.5, max(float(self.delay), self._adaptive_delay * 1.8))

    def open(self, url):
        archive_only(url)
        if self.retry_policy:
            self.retry_policy.check(url)
        headers = {"User-Agent": f"X-Wayback-Library/{VERSION} (personal archive reader)", "Accept-Encoding": "identity"}
        for attempt in range(self.attempts):
            self.check()
            wait_for = self._reserve_slot()
            if wait_for > 0:
                self.wait(wait_for)
            try:
                if self.budget:
                    self.budget.before_request()
                with self._pace_lock:
                    self.requests += 1
                response = self.opener.open(Request(url, headers=headers), timeout=self.budget.timeout(35) if self.budget else 35)
                archive_only(response.url)
                try:
                    validate_replay_target(url, response.url)
                except ArchiveError:
                    response.close()
                    raise
                self._note_result(True)
                return self.wrap_tracked(response, url)
            except (HTTPError, URLError, TimeoutError, OSError, HTTPException) as e:
                is_http = isinstance(e, HTTPError)
                retry = not is_http or e.code in {429, 500, 502, 503, 504}
                if retry:
                    self._note_result(False)
                if not retry or attempt + 1 == self.attempts:
                    if self.retry_policy:
                        self.retry_policy.failure(url, e.code if is_http else 0, self.retry_after_header(e))
                    if is_http:
                        e.close()
                    raise ArchiveError(f"Internet Archive 请求失败：{e}") from e
                pause = min(60, 5 * 2 ** attempt)
                if is_http:
                    pause = min(300, max(pause, self.retry_after_header(e, pause)))
                    e.close()
                detail = f"HTTP {e.code}" if is_http else type(e).__name__
                self.log(f"请求暂未成功（{detail}），{pause} 秒后重试（{attempt + 1}/{self.attempts - 1}）")
                self.wait(pause)

    def text(self, url, limit=20 * 1024 * 1024):
        return self.text_with_meta(url, limit)[0]

    def text_with_meta(self, url, limit=20 * 1024 * 1024):
        """Keep the actual replay URL when a capture redirects to another date."""
        try:
            with self.open(url) as r:
                data = self.read_bounded(r, limit, "页面超过 20 MB，已记入失败清单。")
                return decode_page(data, r.headers, limit), {'url': r.url}
        except (TimeoutError, OSError, ValueError, HTTPException) as e:
            if self.retry_policy:
                self.retry_policy.failure(url)
            raise ArchiveError(f"读取存档失败：{e}") from e

    def cdx(self, url, match="exact"):
        """Stream sequential pages with a resumption key; never silently truncate at limit."""
        for records, _ in self.cdx_pages(url, match):
            yield records

    def identity_client(self, budget):
        client = Client(self.stop, self.log, self.proxy, attempts=1, budget=budget)
        client.retry_policy = self.retry_policy
        return client

    def identity_index(self, url, latest=False):
        params = {"url": url, "matchType": "exact", "fl": "timestamp,original,mimetype,statuscode,digest",
                  "filter": "statuscode:200", "collapse": "digest", "limit": "-3" if latest else "3", "gzip": "false"}
        return parse_cdx(self.text(CDX + "?" + urlencode(params), limit=128 * 1024))[0]

    def cdx_pages(self, url, match="exact", resume=""):
        seen = {resume} if resume else set()
        while True:
            params = {"url": url, "matchType": match, "fl": "timestamp,original,mimetype,statuscode,digest",
                      "filter": CDX_SUCCESS_FILTER, "collapse": "digest", "limit": "1000", "showResumeKey": "true", "gzip": "false"}
            if resume:
                params["resumeKey"] = resume
            records, next_key = parse_cdx(self.text(CDX + "?" + urlencode(params)))
            if next_key and next_key in seen:
                raise ArchiveError("存档接口重复返回分页标记，已保留当前进度。")
            yield records, next_key
            if not next_key:
                return
            seen.add(next_key)
            resume = next_key

    def download(self, url, destination, max_bytes):
        return download_media(self, url, destination, max_bytes)


def decode_page(data, headers, limit=20 * 1024 * 1024):
    encoding = headers.get("Content-Encoding", "").lower().strip()
    try:
        if data.startswith(b"\x1f\x8b"):
            data = inflate_bounded(data, limit, "gzip", error_cls=ArchiveError,
                                   corrupt="快照解压或解码失败：gzip", too_large="解压后的页面超过 20 MB，已记入失败清单。")
        elif encoding == "deflate":
            data = inflate_bounded(data, limit, "deflate", error_cls=ArchiveError,
                                   corrupt="快照解压或解码失败：deflate", incomplete="压缩快照不完整，等待重试。",
                                   too_large="解压后的页面超过 20 MB，已记入失败清单。")
        elif encoding not in {"", "identity", "gzip", "x-gzip"}:
            raise ArchiveError(f"快照使用尚不支持的压缩格式 {encoding}，已保留为待重试。")
        if len(data) > limit:
            raise ArchiveError("解压后的页面超过 20 MB，已记入失败清单。")
        charset = headers.get_content_charset() if hasattr(headers, "get_content_charset") else None
        result = data.decode(charset or "utf-8", errors="replace")
        if corrupt_page(result):
            raise ArchiveError("快照仍包含无法解码的二进制数据，未将其标为解析成功。")
        return result
    except LookupError as error:
        raise ArchiveError(f"快照解压或解码失败：{error}") from error


def corrupt_page(raw):
    return raw.startswith("\x1f") or raw.count("\ufffd") > max(50, len(raw) // 50)


def media_search_prefix(item):
    u = urlsplit(item["urls"][0])
    path = re.sub(r":(?:orig|large|medium|small|thumb)$", "", u.path)
    return f"{u.hostname}{image_stem(path) if u.hostname in {'pbs.twimg.com', 'p.twimg.com'} else path}"


def video_search_prefix(item):
    if item.get("kind") != "video":
        return ""
    for url in item.get("urls", []):
        u = urlsplit(url)
        if u.hostname == "video.twimg.com" and (prefix := video_prefix(f"video.twimg.com{u.path}")):
            return prefix
    return ""


def validate_replay_target(requested, received):
    if not re.match(r"https://web\.archive\.org/web/\d", requested):
        return
    original, final = original_url(requested), original_url(received)
    if (wanted_post := post_id(original)) and post_id(final) != wanted_post:
        raise ArchiveError("快照跳转到了其他页面，未将其内容归入原帖子。")
    from shiguangji.platforms.instagram_extract import media_item as ig_media, shortcode as ig_code
    if (wanted_ig := ig_code(original)) and ig_code(final) != wanted_ig:
        raise ArchiveError("Instagram 快照跳转到其他帖子或登录页，未使用该内容。")
    if expected_media := (media_item(original) or ig_media(original)):
        actual_media = media_item(final) or ig_media(final)
        if not actual_media or actual_media["key"] != expected_media["key"]:
            raise ArchiveError("媒体快照跳转到了不同资源，保留为未恢复项。")


def parse_cdx(body):
    records, resume = [], ""
    for line in body.splitlines():
        if not (line := line.strip()):
            continue
        fields = line.split()
        if len(fields) == 5 and re.fullmatch(r"\d{14}", fields[0]):
            records.append(dict(zip(("timestamp", "original", "mimetype", "statuscode", "digest"), fields, strict=True)))
        elif len(fields) == 1 and not line.startswith("<"):
            resume = unquote_plus(line)
        else:
            raise ArchiveError("存档索引返回了无法识别的内容；可能是验证页或服务异常。")
    return records, resume
