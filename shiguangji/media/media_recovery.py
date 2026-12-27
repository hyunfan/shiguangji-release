"""Recover known missing media using independent, explicitly attributed sources."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from urllib.parse import unquote, urlsplit
from shiguangji.core.archive_support import age_seconds, media_context, now, replay
from shiguangji.core.archive_urls import unescape_urls
from shiguangji.core.atomic_io import atomic_write_bytes
from shiguangji.core.core_errors import ArchiveError, failure_kind
from shiguangji.media.media_files import media_destination, media_extension
from shiguangji.media.media_inventory import is_cover, reuse_sibling_video, video_identity as asset_video_identity
from shiguangji.platforms.extractor import IMAGE_EXT_RE, X_HOSTS, image_stem, media_item, video_prefix
from shiguangji.sources.archive_http import media_search_prefix
from shiguangji.sources.source_http import SourceClient
from shiguangji.storage import compressed_files as raw_files
from shiguangji.storage.cloud_offload import cloud_offloaded_valid

_PLAYER_RE = re.compile(r'''https?://(?:[a-z0-9.-]+)/(?:i/videos)/[0-9]+[^\s"'<>\\]*''', re.I)
_VIDEO_URL_RE = re.compile(r'https?://video\.twimg\.com/[^\s\"<>\\]+')
_PLAYER_PATH_RE = re.compile(r'/i/videos/([0-9]+)/?')


def _scan_raw_video_file(logical_path):
    try:
        text = raw_files.read_text(logical_path)
    except (OSError, ValueError, EOFError):
        return [], []
    if 'video.twimg.com' not in text and 'videos' not in text:
        return [], []
    raw = unquote(unescape_urls(text))
    players, seen_p = [], set()
    for url in _PLAYER_RE.findall(raw):
        u = urlsplit(url)
        match = _PLAYER_PATH_RE.fullmatch(u.path)
        if u.hostname in X_HOSTS and match and not u.fragment and (match[1], url) not in seen_p:
            seen_p.add((match[1], url))
            players.append([match[1], url])
    videos, seen_v = [], set()
    for url in _VIDEO_URL_RE.findall(raw):
        if url not in seen_v and (item := media_item(url)) and item['kind'] == 'video':
            seen_v.add(url)
            videos.append(url)
    return players, videos


def _image_stem_and_fmt(url):
    u = urlsplit(url)
    if u.hostname != 'pbs.twimg.com':
        return '', ''
    path = re.sub(r':(?:orig|large|medium|small|thumb)$', '', u.path)
    ext = IMAGE_EXT_RE.search(path)
    stem = path[:ext.start()] if ext else path
    m = re.search(r'(?:^|&)format=([a-z0-9]+)', u.query, re.I) if 'format=' in u.query else None
    fmt = (m[1] if m else ext[1] if ext else '').lower()
    return stem, ('jpg' if fmt == 'jpeg' else fmt)


def image_variants(item):
    urls = list(item.get('urls', []))
    if urls and item['kind'] == 'image':
        stem, primary = _image_stem_and_fmt(urls[0])
        if stem:
            formats = list(dict.fromkeys(([primary] if primary in {'jpg', 'png', 'webp'} else []) + ['jpg', 'png', 'webp']))
            urls.extend(f'https://pbs.twimg.com{stem}?format={fmt}&name={size}'
                        for size in ('orig', 'large', 'medium', 'small') for fmt in formats)
    return list(dict.fromkeys(url.replace('http://', 'https://', 1) for url in urls))


def video_identity(item):
    return video_prefix(item.get('key', ''))


def related(item, candidate):
    if item.get('reference_only'):
        return candidate['kind'] == 'video' and (candidate['key'].startswith(item['key']) if item['key'].endswith('/') else candidate['key'] == item['key'])
    if item['key'] == candidate['key']:
        return True
    if item['kind'] in {'video', 'hls'} and candidate['kind'] == 'video' and (ident := video_identity(item)):
        return ident == video_identity(candidate)
    if item['kind'] == candidate['kind'] == 'image':
        return image_stem(item['key']) == image_stem(candidate['key'])
    return False


def definite_http_absence(error):
    """Recognize transport status, never infer absence from an error message."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        status = getattr(error, 'status', None) or getattr(error, 'code', None)
        if isinstance(status, int) and status:
            return status in {404, 410}
        error = getattr(error, '__cause__', None)
    return False


class RecoveryEngine:
    def __init__(self, collector, http=None, discover=None, common_crawl=None, archived_sources=None):
        self.c = collector
        self.http = http or SourceClient(collector.stop, collector.log, collector.options.get('proxy', ''), budget=getattr(collector, 'budget', None))
        if http is None:
            self.http.retry_policy = getattr(collector, 'retry_policy', None)
        self._uses_default_discover = discover is None
        if discover is None:
            from shiguangji.sources.public_sources import discover
        self.discover = discover
        if common_crawl is None:
            from shiguangji.sources.commoncrawl_source import CommonCrawlSource
            common_crawl = CommonCrawlSource(self.http.fetch, self.http.check, collector.log,
                                             max_indexes=collector.options.get('cc_indexes', 6),
                                             cache_dir=getattr(collector, 'folder', None).parent if getattr(collector, 'folder', None) else None)
        self.cc = common_crawl
        self.max_bytes = int(collector.options.get('max_media_mb', 512)) * 1024 * 1024
        self.stats = {'recovered': 0, 'cached': 0, 'checked': 0, 'requests': 0}
        self.policy = json.dumps([5, bool(collector.options.get('common_crawl', True)),
                                  bool(collector.options.get('public_mirrors', True)), collector.options.get('cc_indexes', 6)])
        self.local_candidates, self.player_entries, self.video_entry_cache = {}, {}, {}
        self.archived_meta_cache, self.wayback_media_cache, self.hls_candidates = {}, {}, {}
        self.archived_requests = self.archived_failures = 0
        self.live_mirror_dead_streak = 0
        self.live_mirror_disabled = False
        self._lock = threading.RLock()
        if archived_sources is None:
            from shiguangji.sources.archived_sources import ArchivedSources
            archived_sources = ArchivedSources(self.archived_read, self.http.check, collector.log)
        self.archived_sources = archived_sources

    def check_cached(self, p, m):
        if (self.c.options.get('force_recheck') or m.get('recovery_error_kind') == 'network'
                or (self.c.options.get('common_crawl', True) and (m.get('cc_more') or m.get('cc_pending_indexes')))
                or m.get('recovery_context') != media_context(p, m) + self.policy):
            return False
        try:
            return 0 <= age_seconds(m['recovery_checked_at']) < 86400
        except (KeyError, TypeError, ValueError):
            return False

    def record(self, m, source, status, error='', **extra):
        check = {'source': source, 'status': status, 'checked_at': now(), **extra}
        if error:
            check['error'] = str(error)[:400]
        m['recovery_checks'] = [x for x in m.get('recovery_checks', []) if x.get('source') != source] + [check]
        if status == 'failed':
            m['recovery_error_kind'] = 'network'

    def source_cached(self, m, source, context):
        if self.c.options.get('force_recheck'):
            return False
        for report in m.get('recovery_checks', []):
            if report.get('source') == source and report.get('status') in {'not_found', 'access_denied'} and report.get('context') == context:
                try:
                    if 0 <= age_seconds(report['checked_at']) < 86400:
                        return True
                except (KeyError, TypeError, ValueError):
                    pass
        return False

    def destination(self, p, m):
        return media_destination(self.c.folder, p, m)

    def saved(self, p, m, result, source, origin, evidence='', captured_at=''):
        expect_video = m['kind'] in {'video', 'hls'}
        if expect_video != (result['file'].suffix.lower() in {'.mp4', '.webm'}):
            raise ArchiveError('恢复文件类型与目标不匹配。')
        old_reason = m.get('error', '')
        m.update(kind='video' if expect_video else m['kind'],
                 status='saved', path=result['file'].relative_to(self.c.folder).as_posix(), bytes=result['bytes'],
                 sha256=result['sha256'], error='', error_kind='', source=source, source_url=origin,
                 source_evidence=evidence, recovered_at=now(), source_captured_at=captured_at,
                 urls=list(dict.fromkeys([origin] + m.get('urls', []))))
        if old_reason:
            m['previous_recovery_error'] = old_reason
        if m.get('reference_only'):
            m['recovered_video_url'] = origin
        self.record(m, source, 'saved', url=origin, evidence_url=evidence, captured_at=captured_at)
        with self._lock:
            self.stats['recovered'] += 1
            if hasattr(self.c, 'mark_saved'):
                self.c.mark_saved(m)
        self.c.log(f"已补回 {'视频' if m['kind'] == 'video' else '图片'} · #{p['id']} · {source}")

    def media_saved(self, m):
        return self.c.saved_file_valid(m) or cloud_offloaded_valid(self.c.folder, m)

    def _reuse_sibling_video(self, p, m):
        if not reuse_sibling_video(p, m, self.media_saved):
            return False
        self.record(m, m.get('source') or 'sibling', 'saved', evidence_url=p.get('url', ''), reused=True)
        return True

    def direct(self, p, m, candidates, attempted=None):
        unique = {}
        for url, evidence in candidates:
            url = 'https://' + url[7:] if url.startswith('http://') else url
            if (candidate := media_item(url)) and related(m, candidate) and candidate['kind'] != 'hls':
                unique.setdefault(url, evidence)
                if candidate['kind'] == 'video' and '?' in url:
                    stripped = url.split('?', 1)[0]
                    if (plain := media_item(stripped)) and related(m, plain):
                        unique.setdefault(stripped, evidence)
        if not unique:
            return False
        attempted = {} if attempted is None else attempted
        context = hashlib.sha256(json.dumps(sorted(unique)).encode()).hexdigest()
        if self.source_cached(m, 'live_cdn', context):
            for url in unique:
                attempted.setdefault(url, None)
            return False
        if all(url in attempted for url in unique):
            prev = [attempted[url] for url in unique if attempted.get(url) is not None]
            if prev and not any(c.get('source') == 'live_cdn' for c in m.get('recovery_checks', [])):
                retryable = any(getattr(e, 'status', 0) not in {403, 404, 410} for e in prev)
                denied = not retryable and any(getattr(e, 'status', 0) == 403 for e in prev)
                self.record(m, 'live_cdn', 'failed' if retryable else 'access_denied' if denied else 'not_found',
                            prev[-1], variants_checked=len(prev), context=context)
            return False
        primary_fmt = _image_stem_and_fmt(next(iter(unique)))[1]
        dead_fmt_checks, forbidden_stem_checks = {}, {}
        for url, evidence in unique.items():
            if url in attempted:
                continue
            stem, fmt = _image_stem_and_fmt(url)
            fmt_cap = 2 if (not primary_fmt or fmt == primary_fmt) else 1
            if stem and (forbidden_stem_checks.get(stem, 0) >= 2 or (fmt and dead_fmt_checks.get((stem, fmt), 0) >= fmt_cap)):
                attempted[url] = attempted.get(url)
                continue
            try:
                result = self.http.download(url, self.destination(p, m), self.max_bytes)
                self.saved(p, m, result, 'live_cdn', result['archive_url'], evidence)
                return True
            except ArchiveError as error:
                attempted[url] = error
                code = getattr(error, 'status', 0)
                if stem and code == 403:
                    forbidden_stem_checks[stem] = forbidden_stem_checks.get(stem, 0) + 1
                if stem and fmt and code in {403, 404, 410}:
                    dead_fmt_checks[(stem, fmt)] = dead_fmt_checks.get((stem, fmt), 0) + 1
                if '连续连接失败' in str(error) or '请求上限' in str(error):
                    break
        errors = [attempted[url] for url in unique if attempted.get(url) is not None]
        checked = len(errors)
        retryable = (not errors and checked < len(unique)) or any(getattr(e, 'status', 0) not in {403, 404, 410} for e in errors)
        denied = not retryable and any(getattr(e, 'status', 0) == 403 for e in errors)
        self.record(m, 'live_cdn', 'failed' if retryable else 'access_denied' if denied else 'not_found',
                    errors[-1] if errors else '', variants_checked=checked, context=context)
        return False

    def cached_links(self, posts):
        prefixes = {m['key']: video_identity(m) or m['key'] for p in posts for m in p['media'] if m['kind'] in {'video', 'hls'} and m['status'] != 'saved'}
        raw_folder = self.c.folder / 'raw'
        if not prefixes or not raw_folder.is_dir():
            return
        pending_ids = {p['id'] for p in posts if any(m['kind'] in {'video', 'hls'} and m['status'] != 'saved' for m in p['media'])}
        db, cache = getattr(self.c.store, 'db', None), {}
        if db is not None:
            try:
                row = db.execute("SELECT value FROM settings WHERE key='raw_video_links_v1'").fetchone()
                if row and row[0] and isinstance(parsed := json.loads(row[0]), dict):
                    cache = parsed
            except Exception:
                pass
        logical_entries, stack = {}, [raw_folder]
        while stack:
            try:
                with os.scandir(stack.pop()) as entries:
                    for e in entries:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(Path(e.path))
                        elif e.is_file(follow_symlinks=False) and not e.name.endswith(('.part', '.tmp')):
                            target = Path(e.path) if e.name.endswith('.txt') else Path(e.path[:-3]) if e.name.endswith('.txt.gz') else None
                            if target and (e.name.endswith('.txt') or target not in logical_entries):
                                st = e.stat(follow_symlinks=False)
                                logical_entries[target] = (st.st_size, st.st_mtime_ns)
            except OSError:
                pass
        ordered = sorted(logical_entries.items(), key=lambda kv: kv[0])
        to_scan = [(p, rel, sz, mt) for p, (sz, mt) in ordered
                   if not (isinstance(hit := cache.get(rel := p.relative_to(raw_folder).as_posix()), list)
                           and len(hit) == 4 and hit[0] == sz and hit[1] == mt)]
        dirty = bool(to_scan)
        if to_scan:
            self.http.check()
            if len(to_scan) > 8:
                with ThreadPoolExecutor(max_workers=min(8, max(2, os.cpu_count() or 4))) as pool:
                    scanned = list(pool.map(lambda row: _scan_raw_video_file(row[0]), to_scan))
            else:
                scanned = [(self.http.check(), _scan_raw_video_file(row[0]))[1] for row in to_scan]
            for (_, rel, sz, mt), (players, videos) in zip(to_scan, scanned, strict=True):
                cache[rel] = [sz, mt, players, videos]
        live_rels = {p.relative_to(raw_folder).as_posix() for p, _ in ordered}
        if len(cache) > len(live_rels):
            cache, dirty = {k: v for k, v in cache.items() if k in live_rels}, True
        if dirty and db is not None:
            try:
                with db:
                    db.execute("INSERT OR REPLACE INTO settings VALUES('raw_video_links_v1',?)", (json.dumps(cache, ensure_ascii=False),))
            except Exception:
                pass
        prefix_list = [(k, pfx, pfx.endswith('/')) for k, pfx in prefixes.items()]
        for logical, _ in ordered:
            entry = cache.get(logical.relative_to(raw_folder).as_posix())
            if not entry or (not entry[2] and not entry[3]):
                continue
            self.http.check()
            for pid, url in entry[2]:
                if pid in pending_ids:
                    vals = self.player_entries.setdefault(pid, [])
                    if len(vals) < 3 and not any(x[0] == url for x in vals):
                        vals.append((url, 'local-cache:' + logical.name))
            for url in entry[3]:
                if (item := media_item(url)) and item['kind'] == 'video':
                    ikey = item['key']
                    for key, pfx, is_pfx in prefix_list:
                        if ikey.startswith(pfx) if is_pfx else ikey == pfx:
                            vals = self.local_candidates.setdefault(key, [])
                            if (pair := (url, 'local-cache:' + logical.name)) not in vals:
                                vals.append(pair)

    def _wayback_allowed(self):
        policy = getattr(self.c, 'retry_policy', None)
        return not policy or not hasattr(policy, 'host_allowed') or policy.host_allowed('web.archive.org')

    def archived_config(self, p, m):
        if m['kind'] not in {'video', 'hls'} or p.get('content_reason') == 'restricted':
            return []
        if not self._wayback_allowed():
            m['recovery_error_kind'] = 'network'
            return []
        context = media_context(p, m) + json.dumps(self.player_entries.get(p['id'], []))
        if self.source_cached(m, 'wayback_video_config', context):
            return []
        candidates, reports = [], []
        entries = [(f"https://api.twitter.com/1.1/videos/tweet/config/{p['id']}.json", 'known-video-config'),
                   *self.player_entries.get(p['id'], [])[:3]]
        for endpoint, observed_at in entries:
            self.http.check()
            if (cached := self.video_entry_cache.get(endpoint)) is None:
                report = {'url': endpoint, 'observed_at': observed_at, 'status': 'not_found', 'captures_checked': 0, 'evidence_urls': []}
                links = []
                try:
                    expected = urlsplit(endpoint)
                    query = endpoint if observed_at != 'known-video-config' else endpoint.removeprefix('https://')
                    records = []
                    for page in self.c.client.cdx(query, 'exact'):
                        records.extend(page)
                        if len(records) >= 3:
                            break
                    report['captures_found'] = len(records)
                    for record in records[-3:]:
                        self.http.check()
                        actual = urlsplit(record['original'])
                        if (actual.scheme not in {'http', 'https'} or actual.username is not None or actual.password is not None
                                or actual.port not in (None, 80, 443) or actual.fragment
                                or (actual.hostname, actual.path, actual.query) != (expected.hostname, expected.path, expected.query)):
                            continue
                        evidence = replay(record['timestamp'], record['original'])
                        report['captures_checked'] += 1
                        report['evidence_urls'].append(evidence)
                        try:
                            raw = unescape_urls(self.c.client.text(evidence))
                        except ArchiveError as error:
                            report.update(status='failed', error=str(error)[:400])
                            continue
                        for url in re.findall(r'''https?://video\.twimg\.com/[^\s"'<>\\]+''', raw):
                            if (item := media_item(url)) and item['kind'] == 'video':
                                links.append((url, evidence))
                    if links:
                        report['status'] = 'found'
                except (ArchiveError, ValueError) as error:
                    report.update(status='failed', error=str(error)[:400])
                cached = self.video_entry_cache[endpoint] = (report, list(dict.fromkeys(links)))
            report, links = cached
            matched = [(u, ev) for u, ev in links if (item := media_item(u)) and related(m, item)]
            scoped = {**report, 'status': 'not_found' if report['status'] == 'found' and not matched else report['status']}
            reports.append(scoped)
            candidates.extend(matched)
        errors = [r.get('error', '') for r in reports if r['status'] == 'failed']
        evidence = next((u for r in reports for u in r.get('evidence_urls', [])), entries[-1][0])
        self.record(m, 'wayback_video_config', 'found' if candidates else 'failed' if errors else 'not_found',
                    errors[-1] if errors else '', captures_checked=sum(r['captures_checked'] for r in reports),
                    entry_points=reports, evidence_url=evidence, context=context)
        return list(dict.fromkeys(candidates))

    def archived_read(self, url, limit):
        self.http.check()
        if self.archived_failures >= 3:
            raise ArchiveError('历史元数据连续连接失败，本轮暂缓；可稍后继续。')
        if self.archived_requests >= 96:
            raise ArchiveError('达到本轮历史元数据请求上限；其余项目可继续恢复。')
        self.archived_requests += 1
        try:
            result = getattr(self.c.client, 'text_with_meta', self.c.client.text)(url, limit=limit)
        except ArchiveError:
            self.archived_failures += 1
            raise
        self.archived_failures = 0
        return result

    def archived_metadata(self, p, m):
        if p.get('content_reason') == 'restricted' or not (m['kind'] in {'video', 'hls'} or (m['kind'] == 'image' and not is_cover(m))):
            return []
        if not self._wayback_allowed():
            m['recovery_error_kind'] = 'network'
            return []
        observed = [url for url, _ in self.player_entries.get(p['id'], [])]
        context = media_context(p, m) + json.dumps(sorted(observed)) + ':metadata-v2'
        if self.source_cached(m, 'archived_metadata', context):
            return []
        want_kind = 'image' if m['kind'] == 'image' else 'video'
        cache_key = (p['id'], tuple(sorted(observed)), want_kind, video_identity(m) or m['key'])
        if (cached := self.archived_meta_cache.get(cache_key)) is None:
            entries = self.archived_sources.discover(p, m, observed_urls=observed)
            cached = self.archived_meta_cache[cache_key] = (entries, list(self.archived_sources.last_report))
        entries, reports = cached
        candidates = [(e['url'], e.get('evidence_url', '')) for e in entries
                      if (cand := media_item(e['url'])) and related(m, cand) and cand['kind'] == want_kind]
        errors = [str(r.get('error') or r.get('status')) for r in reports if r.get('status') in {'failed', 'unavailable', 'invalid_metadata'}]
        self.record(m, 'archived_metadata', 'found' if candidates else 'failed' if errors else 'not_found',
                    errors[-1] if errors else '', entry_points=reports, context=context)
        if candidates:
            m['urls'] = list(dict.fromkeys(m.get('urls', []) + [u for u, _ in candidates]))
            m['discovered_sources'] = entries
        return list(dict.fromkeys(candidates))

    def cc_recover(self, p, m):
        if not self.c.options.get('common_crawl', True):
            return False
        try:
            if not (result := self.cc.recover(m, p, self.max_bytes)):
                self.record(m, 'common_crawl', 'not_found', indexes_limit=self.c.options.get('cc_indexes', 6), scope=getattr(self.cc, 'last_scope', {}))
                return False
            data = result['data']
            extension = media_extension(data[:8192])
            if not extension or (m['kind'] in {'video', 'hls'}) != (extension in {'mp4', 'webm'}):
                raise ArchiveError('备用存档没有返回匹配的完整媒体。')
            digest = hashlib.sha256(data).hexdigest()
            dest = self.destination(p, m)
            dest = dest.with_name(f'{dest.stem}_{digest[:12]}.{extension}')
            dest.parent.mkdir(parents=True, exist_ok=True)
            self.http.check()
            atomic_write_bytes(dest, data)
            self.saved(p, m, {'file': dest, 'bytes': len(data), 'sha256': digest}, 'common_crawl',
                       result['url'], result.get('evidence_url', ''), result.get('captured_at', ''))
            m.update(source_record_url=result.get('retrieved_url', ''), source_scope=getattr(self.cc, 'last_scope', []))
            return True
        except (ArchiveError, ValueError) as error:
            self.record(m, 'common_crawl', 'failed', error, scope=getattr(self.cc, 'last_scope', []))
            return False

    @staticmethod
    def _archive_rank(kind, row):
        url = row.get('original', '')
        if kind in {'video', 'hls'}:
            size = re.search(r'/(\d{2,5})x(\d{2,5})/', url)
            return (int(size[1]) * int(size[2]) if size else 0, row.get('timestamp', ''))
        low = url.lower()
        tier = (4 if (':orig' in low or 'name=orig' in low)
                else 3 if (':large' in low or 'name=large' in low)
                else 1 if (':medium' in low or 'name=medium' in low)
                else 0 if any(s in low for s in (':small', 'name=small', ':thumb', 'name=thumb'))
                else 2)
        return (tier, row.get('timestamp', ''))

    def archive_media(self, p, m):
        context = media_context(p, m)
        if self.source_cached(m, 'wayback', context):
            return False
        if not self._wayback_allowed():
            m['recovery_error_kind'] = 'network'
            return False
        try:
            query = video_identity(m) or (m['key'] if m.get('reference_only') else media_search_prefix(m))
            if (rows := self.wayback_media_cache.get(query)) is None:
                rows = []
                for page in self.c.client.cdx(query, 'prefix'):
                    rows.extend(page)
                    if len(rows) >= 120:
                        break
                self.wayback_media_cache[query] = rows
            found = []
            for row in rows:
                if (candidate := media_item(row['original'])) and related(m, candidate) and candidate['kind'] != 'hls':
                    found.append(row)
                    if len(found) >= 24:
                        break
            download_errors = []
            for row in sorted(found, key=lambda r: self._archive_rank(m['kind'], r), reverse=True)[:10]:
                self.http.check()
                try:
                    result = self.c.client.download(replay(row['timestamp'], row['original']), self.destination(p, m), self.max_bytes)
                    self.saved(p, m, result, 'wayback', row['original'], result['archive_url'], row['timestamp'])
                    return True
                except ArchiveError as error:
                    download_errors.append(error)
            absent = not found or (download_errors and all(definite_http_absence(e) for e in download_errors))
            self.record(m, 'wayback', 'not_found' if absent else 'failed', download_errors[-1] if download_errors else '',
                        captures_found=len(found), captures_checked=len(download_errors), context=context)
        except ArchiveError as error:
            self.record(m, 'wayback', 'failed', error)
        return False

    def checkpoint_media(self, p, m, finished=False):
        if finished or m['status'] == 'saved':
            m.update(recovery_checked_at=now(), recovery_context=media_context(p, m) + self.policy)
        else:
            m.pop('recovery_checked_at', None)
            m.pop('recovery_context', None)
        self.c.store.save_post(p)
        self.stats.update(requests=self.http.requests, historical_requests=self.archived_requests)
        self.c.run_info['multi_source'] = dict(self.stats)
        self.c.checkpoint('running')

    def hls(self, p, m, attempted=None, *, allow_live=True, allow_wayback=True):
        from shiguangji.media.hls_recovery import recover
        if self._reuse_sibling_video(p, m):
            return True
        def _try_direct(target, cands):
            return self.direct(p, target, cands) if attempted is None else self.direct(p, target, cands, attempted)
        if allow_live:
            if local := self.local_candidates.get(m['key'], []):
                target = {**m, 'kind': 'video'}
                if _try_direct(target, local):
                    m.update(target)
                    return True
            identity, conflict = asset_video_identity(m)
            if identity and not conflict and p.get('content_reason') != 'restricted':
                if p['id'] not in self.hls_candidates:
                    self.hls_candidates[p['id']] = self.discover(p, self.http.fetch, self.http.check, self.c.log,
                                                                 enable_mirrors=self.c.options.get('public_mirrors', True))
                candidates = [(u, item.get('evidence_url', '')) for item in self.hls_candidates[p['id']]
                              if item['kind'] == 'video' and asset_video_identity(item) == (identity, False) for u in item['urls']]
                if candidates:
                    target = {**m, 'kind': 'video'}
                    if _try_direct(target, candidates):
                        m.update(target)
                        return True
        try:
            kwargs = {} if (allow_live and allow_wayback) else {'allow_live': allow_live, 'allow_wayback': allow_wayback}
            result = recover(self.c, self.http, p, m, self.destination(p, m), self.max_bytes, **kwargs)
            m.update(kind='video', hls_recovery=result['hls'])
            self.saved(p, m, result, 'hls_wayback' if result['hls']['scope'] == 'wayback' else 'hls_live', result['hls']['playlist'], p['url'])
            return True
        except (ArchiveError, ValueError, OSError) as error:
            reason = getattr(error, 'reason', '') or failure_kind(error)
            is_network = reason in {'network', 'retry_cooldown'} or failure_kind(error) == 'network'
            m.update(status='link_only', error=str(error), error_kind=reason)
            self.record(m, 'hls', 'failed' if is_network else 'unresolved', str(error))
            return False

    def _record_public_reports(self, m, current_reports):
        any_definitive = any(current_reports.get(src, {}).get('status') in {'not_found', 'no_media', 'found', 'restricted'}
                             for src in ('syndication', 'fxtwitter', 'vxtwitter'))
        for source, report in current_reports.items():
            raw_status = report.get('status', 'unknown')
            transient = raw_status in {'unavailable', 'rate_limited'}
            if transient and any_definitive:
                check = {'source': source, 'status': raw_status, 'checked_at': report.get('checked_at') or now(),
                         'evidence_url': report.get('evidence_url', '')}
                if report.get('error'):
                    check['error'] = str(report['error'])[:400]
                m['recovery_checks'] = [x for x in m.get('recovery_checks', []) if x.get('source') != source] + [check]
            else:
                self.record(m, source, 'failed' if transient else raw_status, report.get('error', ''),
                            evidence_url=report.get('evidence_url', ''), checked_at=report.get('checked_at') or now())

    def _run_window(self, window, total_posts):
        deep_queue = []
        budget = getattr(self.http, 'budget', None)
        rem_budget = (budget.max_requests - budget.requests) if budget is not None else 999
        rem_http = (self.http.max_requests - self.http.requests) if hasattr(self.http, 'max_requests') else 999
        rem_slots = min(rem_budget, rem_http)
        can_cross_parallel = (isinstance(self.http, SourceClient) or getattr(self.http, '_parallel_safe', False)) and rem_slots >= 2
        prepared = []
        # Step 1A: Prepare active items & fast local sibling video reuse across window.
        for number, (p, pending) in window:
            self.http.check()
            self.c.progress(completed=number - 1, total=total_posts)
            if hasattr(self.c, 'visit_post'):
                self.c.visit_post('sources', p)
            still_pending, reused_any = [], False
            for m in pending:
                if m.get('status') == 'saved':
                    m.update(status='failed', error='本地文件缺失或不完整，重新查找来源。')
                    m.pop('recovery_checked_at', None)
                    m.pop('recovery_context', None)
                if self._reuse_sibling_video(p, m):
                    reused_any = True
                else:
                    still_pending.append(m)
            if reused_any:
                self.c.store.save_post(p)
            active = [m for m in still_pending if not self.check_cached(p, m)]
            self.stats['cached'] += len(still_pending) - len(active)
            if not active:
                self.c.progress(completed=number, total=total_posts)
                continue
            prepared.append((number, p, active))

        # Step 1B: Pass 1 direct live_cdn across the 24-post window (parallel when http is thread-safe).
        after_direct = []
        if can_cross_parallel and len(prepared) >= 2:
            self.c.log(f"多源并发直链补全 {prepared[0][0]}–{prepared[-1][0]}/{total_posts}（本窗 {len(prepared)} 帖）")
            def _direct_post(entry):
                number, p, active = entry
                post_attempted, unresolved, hls_pending = {}, [], []
                for m in active:
                    self.http.check()
                    if self._reuse_sibling_video(p, m):
                        continue
                    with self._lock:
                        self.stats['checked'] += 1
                    m['recovery_error_kind'] = ''
                    if m['kind'] == 'hls':
                        # Keep HLS recovery on the main thread (SQLite hls_segments counter & shared .hls-cache safety).
                        hls_pending.append(m)
                        continue
                    candidates = [(u, p['url']) for u in image_variants(m) if not m.get('reference_only') or ((it := media_item(u)) and related(m, it))]
                    if m.get('recovered_video_url'):
                        candidates.insert(0, (m['recovered_video_url'], m.get('source_evidence', '')))
                    candidates += self.local_candidates.get(m['key'], [])
                    if not self.direct(p, m, candidates, post_attempted):
                        unresolved.append(m)
                return number, p, unresolved, hls_pending, post_attempted
            try:
                with ThreadPoolExecutor(max_workers=min(6, len(prepared))) as pool:
                    direct_results = list(pool.map(_direct_post, prepared))
            finally:
                dirty_posts = [p for _, p, _ in prepared]
                if hasattr(self.c.store, 'save_posts'):
                    self.c.store.save_posts(dirty_posts)
                else:
                    for p in dirty_posts:
                        self.c.store.save_post(p)
            for number, p, unresolved, hls_pending, post_attempted in direct_results:
                if hls_pending:
                    for m in hls_pending:
                        self.http.check()
                        if not self.hls(p, m, post_attempted, allow_wayback=False):
                            unresolved.append(m)
                    self.c.store.save_post(p)
                if not unresolved:
                    self.c.progress(completed=number, total=total_posts)
                else:
                    after_direct.append((number, p, unresolved, post_attempted))
            self.c.checkpoint('running')
        else:
            for number, p, active in prepared:
                self.c.log(f"多源恢复 {number}/{total_posts} · #{p['id']}")
                unresolved, post_attempted = [], {}
                direct_batch = [m for m in active if m['kind'] == 'image' and not m.get('reference_only')]
                if (len(direct_batch) >= 2 and len(direct_batch) == len(active)
                        and len({m['key'] for m in direct_batch}) == len(direct_batch)):
                    def _direct_img(item):
                        self.http.check()
                        item['recovery_error_kind'] = ''
                        local_attempted = dict(post_attempted)
                        cands = [(u, p['url']) for u in image_variants(item)] + self.local_candidates.get(item['key'], [])
                        ok = self.direct(p, item, cands, local_attempted)
                        return item, ok, local_attempted
                    self.stats['checked'] += len(direct_batch)
                    try:
                        with ThreadPoolExecutor(max_workers=min(4, len(direct_batch))) as pool:
                            results = list(pool.map(_direct_img, direct_batch))
                    except BaseException:
                        self.c.store.save_post(p)
                        raise
                    for item, ok, local_attempted in results:
                        post_attempted.update(local_attempted)
                        if not ok:
                            unresolved.append(item)
                        self.checkpoint_media(p, item, ok)
                else:
                    for m in active:
                        self.http.check()
                        if self._reuse_sibling_video(p, m):
                            self.checkpoint_media(p, m, True)
                            continue
                        self.stats['checked'] += 1
                        m['recovery_error_kind'] = ''
                        finished = False
                        try:
                            if m['kind'] == 'hls':
                                if self.hls(p, m, post_attempted, allow_wayback=False):
                                    finished = True
                                else:
                                    unresolved.append(m)
                                continue
                            candidates = [(u, p['url']) for u in image_variants(m) if not m.get('reference_only') or ((it := media_item(u)) and related(m, it))]
                            if m.get('recovered_video_url'):
                                candidates.insert(0, (m['recovered_video_url'], m.get('source_evidence', '')))
                            candidates += self.local_candidates.get(m['key'], [])
                            if not self.direct(p, m, candidates, post_attempted):
                                unresolved.append(m)
                        finally:
                            self.checkpoint_media(p, m, finished)
                if not unresolved:
                    self.c.store.save_post(p)
                    self.c.progress(completed=number, total=total_posts)
                else:
                    after_direct.append((number, p, unresolved, post_attempted))

        # Step 1C: Public mirror discovery (parallel waves of 4 when thread-safe, preserving 8-miss circuit breaker).
        def _resolve_public(entry):
            number, p, unresolved, post_attempted = entry
            if not unresolved or p.get('content_reason') == 'restricted':
                return number, p, unresolved, post_attempted, False, None
            with self._lock:
                discovered = self.hls_candidates.get(p['id'])
                mirror_disabled = self.live_mirror_disabled
            current_reports, still_deep, ran_live, statuses = {}, [], False, set()
            for m in unresolved:
                self.http.check()
                if self._reuse_sibling_video(p, m):
                    continue
                if m['kind'] == 'video' or m.get('reference_only') or (m['kind'] == 'image' and not is_cover(m)):
                    if discovered is None:
                        if mirror_disabled:
                            discovered = []
                            with self._lock:
                                self.hls_candidates[p['id']] = discovered
                        else:
                            previous_reports = dict(p.get('source_checks', {}))
                            kwargs = {'enable_mirrors': self.c.options.get('public_mirrors', True)}
                            if self._uses_default_discover:
                                kwargs['fast_stop'] = True
                            discovered = self.discover(p, self.http.fetch, self.http.check, self.c.log, **kwargs)
                            with self._lock:
                                self.hls_candidates[p['id']] = discovered
                            current_reports = {s: r for s, r in p.get('source_checks', {}).items() if r is not previous_reports.get(s)}
                            statuses = {r.get('status') for r in current_reports.values() if isinstance(r, dict)}
                            ran_live = True
                    self._record_public_reports(m, current_reports)
                    cands = [(u, it.get('evidence_url', '')) for it in discovered if related(m, it) for u in it['urls']]
                    if self.direct(p, m, cands, post_attempted):
                        continue
                still_deep.append(m)
            return number, p, still_deep, post_attempted, ran_live, (bool(discovered), statuses)

        if can_cross_parallel and len(after_direct) >= 2:
            for w_start in range(0, len(after_direct), 4):
                wave = after_direct[w_start:w_start + 4]
                try:
                    with ThreadPoolExecutor(max_workers=min(4, len(wave))) as pool:
                        wave_res = list(pool.map(_resolve_public, wave))
                finally:
                    wave_posts = [entry[1] for entry in wave]
                    if wave_posts and hasattr(self.c.store, 'save_posts'):
                        self.c.store.save_posts(wave_posts)
                    elif wave_posts:
                        for wp in wave_posts:
                            self.c.store.save_post(wp)
                for number, p, still_deep, post_attempted, ran_live, meta in wave_res:
                    if ran_live and meta is not None:
                        has_disc, statuses = meta
                        if has_disc or statuses & {'found', 'no_media'}:
                            self.live_mirror_dead_streak = 0
                        elif 'not_found' in statuses and statuses <= {'not_found', 'unavailable', 'restricted'}:
                            self.live_mirror_dead_streak += 1
                            if self.live_mirror_dead_streak >= 8 and not self.live_mirror_disabled:
                                self.live_mirror_disabled = True
                                self.c.log("现网公开接口连续 8 条帖子均已失效，本批后续直接优先检索 Wayback 与 Common Crawl 历史存档。")
                    if still_deep:
                        deep_queue.append((number, p, still_deep, post_attempted))
                    else:
                        self.c.progress(completed=number, total=total_posts)
                self.c.checkpoint('running')
        else:
            for entry in after_direct:
                number, p, still_deep, post_attempted, ran_live, meta = _resolve_public(entry)
                if ran_live and meta is not None:
                    has_disc, statuses = meta
                    if has_disc or statuses & {'found', 'no_media'}:
                        self.live_mirror_dead_streak = 0
                    elif 'not_found' in statuses and statuses <= {'not_found', 'unavailable', 'restricted'}:
                        self.live_mirror_dead_streak += 1
                        if self.live_mirror_dead_streak >= 8 and not self.live_mirror_disabled:
                            self.live_mirror_disabled = True
                            self.c.log("现网公开接口连续 8 条帖子均已失效，本批后续直接优先检索 Wayback 与 Common Crawl 历史存档。")
                if still_deep:
                    deep_queue.append((number, p, still_deep, post_attempted))
                else:
                    self.c.store.save_post(p)
                    self.c.progress(completed=number, total=total_posts)
        # Pass 2 (Deep historical archive pass): Wayback configs/embeds/MP4/HLS and Common Crawl.
        for number, p, unresolved, post_attempted in deep_queue:
            self.http.check()
            if hasattr(self.c, 'visit_post'):
                self.c.visit_post('sources', p)
            cc_tried = {}
            for m in unresolved:
                finished = False
                try:
                    self.http.check()
                    if self._reuse_sibling_video(p, m):
                        finished = True
                        continue
                    if (archived := self.archived_config(p, m)) and self.direct(p, m, archived, post_attempted):
                        continue
                    if (historical := self.archived_metadata(p, m)) and self.direct(p, m, historical, post_attempted):
                        continue
                    if self.archive_media(p, m):
                        continue
                    if m['kind'] == 'hls' and self._wayback_allowed():
                        if self.hls(p, m, post_attempted, allow_live=False, allow_wayback=True):
                            finished = True
                            continue
                    if (vid_ident := video_identity(m)) and vid_ident in cc_tried:
                        self.record(m, 'common_crawl', *cc_tried[vid_ident][:2], scope=cc_tried[vid_ident][2])
                    elif self.cc_recover(p, m):
                        continue
                    elif vid_ident:
                        cc_check = next((x for x in reversed(m.get('recovery_checks', [])) if x.get('source') == 'common_crawl'), {})
                        cc_tried[vid_ident] = (cc_check.get('status', 'not_found'), cc_check.get('error', ''), cc_check.get('scope', []))
                    if m['kind'] != 'hls':
                        m.update(error='多源检查后仍未恢复；展开来源记录查看各来源结果。',
                                 error_kind='network' if m.get('recovery_error_kind') == 'network' else 'unresolved_sources')
                    finished = True
                finally:
                    self.checkpoint_media(p, m, finished)
            self.c.store.save_post(p)
            self.c.progress(completed=number, total=total_posts)

    def run(self):
        ordered = self.c.ordered_posts('sources') if hasattr(self.c, 'ordered_posts') else self.c.store.posts()
        post_pending = [(p, pending) for p in ordered if (pending := [m for m in p['media'] if not self.media_saved(m)])]
        posts = [p for p, _ in post_pending]
        self.c.progress(stage='sources', completed=0, total=len(posts))
        self.cached_links(posts)
        indexed = list(enumerate(post_pending, 1))
        for start in range(0, len(indexed), 24):
            self._run_window(indexed[start:start + 24], len(posts))
        self.stats['requests'] = self.http.requests
        self.c.run_info['multi_source'] = dict(self.stats)
        self.c.progress(completed=len(posts), total=len(posts))
        self.c.log(f"多源恢复结束：补回 {self.stats['recovered']} 项，复用 {self.stats['cached']} 项近期检查。")
