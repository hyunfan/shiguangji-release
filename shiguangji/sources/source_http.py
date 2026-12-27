"""Bounded, anonymous transport for explicitly supported public recovery sources."""
from __future__ import annotations
import re
import threading
import time
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, HTTPRedirectHandler
from shiguangji.core.core_errors import ArchiveError
from shiguangji.media.media_download import download_media
from shiguangji.platforms.extractor import MEDIA_HOSTS, media_item
from shiguangji.sources.cancellation import CancellableClient, build_http_opener, inflate_bounded, safe_http_url
from shiguangji.sources.retry_policy import DeferredRequest


class SourceError(ArchiveError):
    def __init__(self, message, status=0, *, request_sent=True):
        super().__init__(message)
        self.status = self.code = status
        self.request_sent = request_sent


def _ig_media_valid(url):
    from shiguangji.platforms.instagram_extract import media_item as ig_media
    item = ig_media(url)
    return item if (item and item.get('kind') != 'hls') else None


def validate_source_url(url, *, allow_instagram=False):
    u = safe_http_url(url, https_only=True)
    if u is None:
        raise SourceError('已拒绝不属于已支持恢复来源的链接。', request_sent=False)
    h, p, no_dots = u.hostname, u.path, not any(part in {'.', '..'} for part in u.path.split('/'))
    valid = (
        (h in MEDIA_HOSTS and media_item(url) is not None and no_dots
         and re.fullmatch(r'/(media|tweet_video|ext_tw_video|amplify_video|tweet_video_thumb|ext_tw_video_thumb|amplify_video_thumb)/[A-Za-z0-9_./:-]+', p))
        or (allow_instagram and no_dots and _ig_media_valid(url) is not None)
        or (h == 'cdn.syndication.twimg.com' and p == '/tweet-result')
        or (h in {'api.fxtwitter.com', 'api.vxtwitter.com'} and re.fullmatch(r'/[A-Za-z0-9_]{1,15}/status/\d+', p))
        or (h == 'api.fxtwitter.com' and re.fullmatch(r'/2/profile/(?:[A-Za-z0-9_]{1,15}|id:[0-9]{1,20})', p) and not u.query)
        or (h == 'index.commoncrawl.org' and (p == '/collinfo.json' or re.fullmatch(r'/CC-MAIN-\d{4}-\d{2}-index', p)))
        or (h == 'data.commoncrawl.org' and no_dots and re.fullmatch(r'/crawl-data/[A-Za-z0-9_./-]+\.warc\.gz', p))
    )
    if not valid:
        raise SourceError('已拒绝不属于已支持恢复来源的链接。', request_sent=False)
    return h


def validate_source_redirect(requested, received, *, allow_instagram=False):
    """Validate every redirect before following it, plus the final resource."""
    validate_source_url(requested, allow_instagram=allow_instagram)
    validate_source_url(received, allow_instagram=allow_instagram)
    if expected := media_item(requested):
        actual = media_item(received)
        if not actual or actual['key'] != expected['key']:
            raise SourceError('媒体跳转到了不同资源，未作为恢复结果。')
        return
    if allow_instagram and (expected_ig := _ig_media_valid(requested)):
        actual_ig = _ig_media_valid(received)
        if not actual_ig or actual_ig['key'] != expected_ig['key']:
            raise SourceError('媒体跳转到了不同资源，未作为恢复结果。')
        return
    original, final = urlsplit(requested), urlsplit(received)
    if (original.hostname, original.path, original.query) != (final.hostname, final.path, final.query):
        raise SourceError('公开来源跳转到了不同资源，已停止请求。')


class SourceRedirect(HTTPRedirectHandler):
    def __init__(self, *, allow_instagram=False):
        self.allow_instagram = allow_instagram

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_source_redirect(req.full_url, newurl, allow_instagram=self.allow_instagram)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_FAST_CDN_HOSTS = {'pbs.twimg.com', 'video.twimg.com', 'p.twimg.com', 'data.commoncrawl.org'}
_METADATA_API_HOSTS = {'api.fxtwitter.com', 'api.vxtwitter.com', 'cdn.syndication.twimg.com'}


class SourceClient(CancellableClient):
    def __init__(self, stop=None, log=lambda message: None, proxy='', delay=0.8, max_requests=650, budget=None, *, allow_instagram=False):
        self.budget, self.stop = budget, stop or threading.Event()
        self.log, self.delay, self.max_requests, self.allow_instagram = log, delay, max_requests, bool(allow_instagram)
        self.requests, self.last, self.failures, self.blocked, self.retry_policy = 0, 0.0, {}, set(), None
        self._lock = threading.RLock()
        self._host_next = {}
        self._host_delay = {}
        self.opener = build_http_opener(SourceRedirect(allow_instagram=self.allow_instagram), proxy, '代理地址应为 HTTP 或 HTTPS 地址。')

    def _base_delay_for(self, host):
        if self.delay <= 0:
            return 0.0
        if host in _FAST_CDN_HOSTS:
            return min(self.delay, 0.04)
        if host in _METADATA_API_HOSTS:
            return min(self.delay, 0.20)
        if host == 'index.commoncrawl.org':
            return max(min(self.delay, 0.55), 0.55)
        return self.delay

    def _reserve_slot(self, host):
        base = self._base_delay_for(host)
        if base <= 0:
            return 0.0
        with self._lock:
            now_t = time.monotonic()
            pace = max(base, self._host_delay.get(host, base))
            next_at = self._host_next.get(host, 0.0)
            wait_for = max(0.0, next_at - now_t)
            self._host_next[host] = max(now_t, next_at) + pace
            self.last = now_t
            return wait_for

    def _note_host_result(self, host, ok):
        base = self._base_delay_for(host)
        if base <= 0:
            return
        with self._lock:
            cur = self._host_delay.get(host, base)
            if ok:
                self._host_delay[host] = max(base, cur * 0.85)
            else:
                self._host_delay[host] = min(2.0, max(base * 2.5, cur * 1.8))

    def open(self, url, headers=None):
        self.check()
        host = validate_source_url(url, allow_instagram=self.allow_instagram)
        if self.retry_policy:
            try:
                self.retry_policy.check(url)
            except DeferredRequest as error:
                raise SourceError(str(error), getattr(error, 'status', 0), request_sent=False) from error
        supplied = dict(headers or {})
        if any(k.lower() not in {'range', 'accept', 'accept-encoding'} or (k.lower() == 'accept-encoding' and v != 'identity')
               for k, v in supplied.items()):
            raise SourceError('多源恢复不发送登录凭据或任意请求头。')
        with self._lock:
            if host in self.blocked:
                raise SourceError(f'{host} 本轮连续连接失败，暂时停止请求；下轮可重试。', request_sent=False)
        sent, last_status = False, 0
        max_attempts = 3 if host == 'index.commoncrawl.org' else 2
        for attempt in range(max_attempts):
            self.check()
            with self._lock:
                if self.requests >= self.max_requests:
                    if self.budget:
                        self.budget.finish('source_limit', '达到本批多源请求上限')
                    detail = f' 上次返回 HTTP {last_status}。' if last_status else ''
                    raise SourceError('达到本轮多源请求上限，剩余项目可继续恢复。' + detail, last_status, request_sent=sent)
            wait_for = self._reserve_slot(host)
            if wait_for > 0:
                self.wait(wait_for)
            if self.budget:
                self.budget.before_request()
            with self._lock:
                self.requests += 1
            try:
                sent = True
                default_timeout = 35 if host in {'index.commoncrawl.org', 'data.commoncrawl.org'} else 20
                req = Request(url, headers={'User-Agent': 'X-Wayback-Library/1.9 (personal media recovery)',
                                            'Accept-Encoding': 'identity', **supplied})
                response = self.opener.open(req, timeout=self.budget.timeout(default_timeout) if self.budget else default_timeout)
                try:
                    validate_source_redirect(url, response.url, allow_instagram=self.allow_instagram)
                except Exception:
                    response.close()
                    raise
                with self._lock:
                    self.failures[host] = 0
                self._note_host_result(host, True)
                return self.wrap_tracked(response, url)
            except (HTTPError, URLError, TimeoutError, OSError, HTTPException) as error:
                is_http = isinstance(error, HTTPError)
                status = last_status = error.code if is_http else 0
                transient = not status or status in {429, 500, 502, 503, 504}
                pause = min(60, max(3 * (attempt + 1), self.retry_after_header(error, 3 * (attempt + 1)))) if is_http else 3 * (attempt + 1)
                if is_http:
                    error.close()
                with self._lock:
                    if transient:
                        self.failures[host] = self.failures.get(host, 0) + 1
                        if self.failures[host] >= (5 if host == 'index.commoncrawl.org' else 3):
                            self.blocked.add(host)
                    else:
                        # A definite HTTP answer proves reachability (e.g. CDX 404 empty result).
                        self.failures[host] = 0
                    is_blocked = host in self.blocked
                if transient:
                    self._note_host_result(host, False)
                if not transient or attempt + 1 == max_attempts or is_blocked:
                    if self.retry_policy:
                        self.retry_policy.failure(url, status, pause)
                    raise SourceError(f'{host} 请求失败：HTTP {status}' if status else f'{host} 连接失败：{type(error).__name__}', status) from error
                self.log(f'{host} 暂时不可用，{pause} 秒后重试。')
                self.wait(pause)

    def fetch(self, url, limit, headers=None):
        if not isinstance(limit, int) or limit <= 0:
            raise SourceError('来源响应必须设置有效的大小限制。')
        try:
            with self.open(url, headers) as response:
                data = self.read_bounded(response, limit, '来源响应超过本轮大小限制。', SourceError)
                meta = {'url': response.url, 'status': getattr(response, 'status', 200),
                        'content_type': response.headers.get_content_type(),
                        'content_encoding': response.headers.get('Content-Encoding', ''),
                        'content_range': response.headers.get('Content-Range', ''),
                        'headers': dict(response.headers)}
                if meta['content_encoding'].lower() in {'gzip', 'x-gzip'} and not any(k.lower() == 'range' for k in (headers or {})):
                    data = inflate_bounded(data, limit, 'gzip', error_cls=SourceError,
                                           corrupt='来源压缩响应不完整。', too_large='来源解压后超过大小限制。')
                    meta['content_encoding'] = ''
                self.check()
                return data, meta
        except (HTTPError, URLError, TimeoutError, OSError, HTTPException, EOFError) as error:
            if self.retry_policy:
                self.retry_policy.failure(url)
            self.check()
            status = error.code if isinstance(error, HTTPError) else 0
            if isinstance(error, HTTPError):
                error.close()
            raise SourceError(f'来源读取中断：{type(error).__name__}', status) from error

    def download(self, url, destination, max_bytes):
        if not (media_item(url) or (self.allow_instagram and _ig_media_valid(url))):
            raise SourceError('下载链接没有明确媒体身份。', request_sent=False)
        try:
            return download_media(self, url, destination, max_bytes)
        except SourceError:
            raise
        except ArchiveError as error:
            self.check()
            cause = error.__cause__
            raise SourceError(str(error), cause.code if isinstance(cause, HTTPError) else 0) from error
