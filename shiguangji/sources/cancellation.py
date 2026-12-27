"""Shared stop/budget checks, bounded reads, inflation and Keep-Alive HTTPS pooling."""
from __future__ import annotations
from collections import defaultdict
import gzip
import http.client
import io
import re
import ssl
import threading
import time
import zlib
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, ProxyHandler, build_opener
from urllib.response import addinfourl
from shiguangji.core.core_errors import ArchiveError, Cancelled


def _close_quiet(conn):
    try:
        conn.close()
    except OSError:
        pass


class _PooledResponse:
    def __init__(self, resp, pool, key, conn):
        self._resp, self._pool, self._key, self._conn, self._done = resp, pool, key, conn, False
        self._eof = (not getattr(resp, 'chunked', False)) and getattr(resp, 'length', None) == 0
        self.headers, self.status, self.reason = resp.headers, resp.status, resp.reason

    def _release(self):
        if self._done:
            return
        self._done = True
        if self._eof and not self._resp.will_close and self._resp.isclosed():
            self._pool._put(self._key, self._conn)
        else:
            _close_quiet(self._conn)

    def read(self, amt=None):
        data = self._resp.read(amt)
        if not data or amt is None:
            self._eof = True
            self._release()
        return data

    def read1(self, amt=-1):
        data = getattr(self._resp, 'read1', self._resp.read)(amt)
        if not data:
            self._eof = True
            self._release()
        return data

    def close(self):
        try:
            if not self._eof:
                remaining = getattr(self._resp, 'length', None)
                if (not getattr(self._resp, 'chunked', False)) and remaining == 0:
                    self._eof = True
            self._resp.close()
        finally:
            self._release()

    @property
    def closed(self):
        return self._done

    def __getattr__(self, name):
        return getattr(self._resp, name)


class KeepAliveHTTPSHandler(HTTPSHandler):
    def __init__(self, *, max_per_host=8, idle_ttl=45.0):
        super().__init__(context=ssl.create_default_context())
        self._lock, self._idle, self._max, self._ttl = threading.Lock(), defaultdict(list), max_per_host, idle_ttl

    def _get(self, key, timeout):
        now_t = time.monotonic()
        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                conn, ts = bucket.pop()
                if now_t - ts <= self._ttl and conn.sock is not None:
                    conn.timeout = timeout
                    if callable(settimeout := getattr(conn.sock, 'settimeout', None)):
                        try:
                            settimeout(timeout)
                        except OSError:
                            _close_quiet(conn)
                            continue
                    return conn, True
                _close_quiet(conn)
        if len(key) == 4:
            proxy_host, proxy_port, target_host, target_port = key
            conn = http.client.HTTPSConnection(proxy_host, proxy_port, timeout=timeout, context=self._context)
            conn.set_tunnel(target_host, target_port)
            return conn, False
        return http.client.HTTPSConnection(key[0], key[1], timeout=timeout, context=self._context), False

    def _put(self, key, conn):
        with self._lock:
            if len(self._idle[key]) < self._max and conn.sock is not None:
                self._idle[key].append((conn, time.monotonic()))
                return
        _close_quiet(conn)

    def close(self):
        with self._lock:
            for bucket in self._idle.values():
                for conn, _ in bucket:
                    _close_quiet(conn)
            self._idle.clear()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    @staticmethod
    def _split_host_port(host, default_port):
        if ':' in host and not host.endswith(']'):
            hostname, _, port_str = host.rpartition(':')
            if port_str.isdigit():
                return hostname.strip('[]'), int(port_str)
        return host.strip('[]'), default_port

    def _pool_key_and_selector(self, req):
        tunnel_host = getattr(req, '_tunnel_host', None)
        if tunnel_host:
            raw_proxy = req.host or ''
            if '@' in raw_proxy or not raw_proxy:
                return None, ''
            proxy_host, proxy_port = self._split_host_port(raw_proxy, 80)
            target_host, target_port = self._split_host_port(tunnel_host, 443)
            return (proxy_host, proxy_port, target_host, target_port), req.selector
        if req.has_proxy():
            return None, ''
        host = req.host
        if not host:
            raise URLError('no host given')
        hostname, port = self._split_host_port(host, 443)
        return (hostname, port), req.selector

    def https_open(self, req):
        key, selector = self._pool_key_and_selector(req)
        if key is None:
            return super().https_open(req)
        headers = {**dict(req.header_items()), 'Connection': 'keep-alive'}
        timeout = getattr(req, 'timeout', None)
        for attempt in range(2):
            conn, reused = self._get(key, timeout)
            try:
                conn.request(req.get_method(), selector, body=req.data, headers=headers)
                resp = conn.getresponse()
                info = addinfourl(_PooledResponse(resp, self, key, conn), resp.headers, req.full_url, resp.status)
                info.msg = resp.reason
                return info
            except (http.client.HTTPException, ConnectionResetError, BrokenPipeError, OSError) as err:
                _close_quiet(conn)
                if reused and attempt == 0:
                    continue
                raise URLError(err) from err


def build_http_opener(redirect_handler, proxy='', proxy_error='代理地址应为 HTTP 或 HTTPS 地址。'):
    if proxy:
        if not re.fullmatch(r'https?://[^\s/]+(?::\d+)?/?', proxy):
            raise ValueError(proxy_error)
        handlers = [redirect_handler, ProxyHandler({'http': proxy, 'https': proxy})]
        if proxy.lower().startswith('http://'):
            handlers.append(KeepAliveHTTPSHandler())
        return build_opener(*handlers)
    return build_opener(redirect_handler, KeepAliveHTTPSHandler())


def safe_http_url(value, *, https_only=False, max_len=0):
    """Parse a clean HTTP(S) URL without control chars, credentials, fragments or non-default ports."""
    if (not isinstance(value, str) or (max_len and len(value) > max_len)
            or any(ord(c) < 33 or ord(c) == 127 for c in value)):
        return None
    try:
        u = urlsplit(value)
    except ValueError:
        return None
    schemes = {'https'} if https_only else {'http', 'https'}
    ports = (None, 443) if https_only else (None, 80, 443)
    if u.scheme not in schemes or u.username is not None or u.password is not None or u.port not in ports or u.fragment:
        return None
    return u


def inflate_bounded(data, limit, encoding='gzip', *, error_cls=ValueError,
                    corrupt='压缩内容损坏或不完整。', too_large='解压后的内容超过大小限制。',
                    incomplete=None, bad_deflate=None, check_unused=False):
    if encoding == 'gzip':
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                out = stream.read(limit + 1)
        except (OSError, EOFError, zlib.error) as error:
            raise error_cls(corrupt) from error
    else:
        out = None
        for window in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                inflater = zlib.decompressobj(window)
                candidate = inflater.decompress(data, limit + 1)
                if len(candidate) > limit or inflater.unconsumed_tail:
                    raise error_cls(too_large)
                if not inflater.eof or (check_unused and inflater.unused_data):
                    raise error_cls(incomplete or corrupt)
                out = candidate
                break
            except zlib.error:
                continue
        if out is None:
            raise error_cls(bad_deflate or corrupt)
    if len(out) > limit:
        raise error_cls(too_large)
    return out


class CancellableClient:
    def check(self):
        if self.stop.is_set():
            raise Cancelled()
        if self.budget:
            self.budget.check()

    def wait(self, seconds):
        self.check()
        if self.budget:
            seconds = min(max(0, seconds), self.budget.timeout(max(0, seconds)))
        if self.stop.wait(max(0, seconds)):
            raise Cancelled()
        self.check()

    def wrap_tracked(self, response, url):
        if not self.retry_policy:
            return response
        from shiguangji.sources.retry_policy import TrackedResponse
        return TrackedResponse(response, self.retry_policy, url)

    @staticmethod
    def retry_after_header(error, default=0):
        if isinstance(error, HTTPError):
            try:
                return int(error.headers.get('Retry-After', default))
            except (ValueError, TypeError):
                pass
        return default

    def read_bounded(self, response, limit, over_limit_message, error_cls=ArchiveError):
        chunks, size, reader = [], 0, getattr(response, 'read1', response.read)
        while size <= limit:
            self.check()
            chunk = reader(min(256 * 1024, limit + 1 - size))
            self.check()
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            if size > limit:
                raise error_cls(over_limit_message)
        return b''.join(chunks)
