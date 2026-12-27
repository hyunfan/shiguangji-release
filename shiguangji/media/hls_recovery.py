"""Restore bounded, unencrypted VOD playlists for one explicit X video asset."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.client import HTTPException
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from shiguangji import APP_ROOT
from shiguangji.core.archive_support import now, replay
from shiguangji.core.atomic_io import atomic_write_bytes, atomic_write_text, read_json, replace_file
from shiguangji.core.core_errors import ArchiveError
from shiguangji.core.stored_text import file_sha256
from shiguangji.media.media_files import VALIDATION_VERSION, file_valid
from shiguangji.storage.storage_guard import require_space

ROOT = APP_ROOT


def asset(url):
    u = urlsplit(url)
    m = re.match(r'^/(ext_tw_video|amplify_video)/(\d+)/', u.path)
    if (u.scheme != 'https' or u.hostname != 'video.twimg.com' or u.port not in (None, 443)
            or u.username or u.fragment or not m or '%' in u.path or '\\' in u.path
            or any(p in {'.', '..'} for p in u.path.split('/'))):
        raise ArchiveError('HLS 链接缺少明确的视频身份。', reason='hls_unsupported')
    return m.groups()


def child_url(base, value):
    target = urljoin(base, value)
    if asset(target) != asset(base):
        raise ArchiveError('HLS 分片属于另一视频，未采用。', reason='hls_unsupported')
    return target


def attributes(line):
    return {k: v.strip('"') for k, v in re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line.partition(':')[2])}


def parse_playlist(raw, url):
    try:
        return _parse_playlist(raw, url)
    except (ValueError, KeyError, TypeError) as error:
        raise ArchiveError('HLS 播放列表字段无效或不完整。', reason='invalid_media') from error


def _parse_playlist(raw, url):
    if len(raw) > 1024 * 1024:
        raise ArchiveError('HLS 播放列表过大。', reason='hls_unsupported')
    lines = [line.strip() for line in raw.decode('utf-8-sig').splitlines() if line.strip()]
    if not lines or lines[0] != '#EXTM3U':
        raise ArchiveError('返回的不是 HLS 播放列表。', reason='invalid_media')
    variants, audio, pending, segments, initial, duration = [], {}, None, [], None, None
    for line in lines[1:]:
        if line.startswith(('#EXT-X-KEY:', '#EXT-X-SESSION-KEY:')) and attributes(line).get('METHOD') != 'NONE':
            raise ArchiveError('该 HLS 含加密内容，保留入口。', reason='hls_unsupported')
        if line.startswith(('#EXT-X-BYTERANGE:', '#EXT-X-DISCONTINUITY', '#EXT-X-GAP')):
            raise ArchiveError('该 HLS 使用暂不支持的范围、缺片或时间断点，保留入口。', reason='hls_unsupported')
        if line.startswith('#EXT-X-STREAM-INF:'):
            pending = attributes(line)
        elif line.startswith('#EXT-X-MEDIA:'):
            a = attributes(line)
            if a.get('TYPE') == 'AUDIO' and a.get('URI'):
                audio.setdefault(a.get('GROUP-ID', ''), child_url(url, a['URI']))
        elif line.startswith('#EXT-X-MAP:'):
            a = attributes(line)
            if initial or 'BYTERANGE' in a:
                raise ArchiveError('HLS 初始化片段范围暂不支持。', reason='hls_unsupported')
            initial = child_url(url, a['URI'])
        elif line.startswith('#EXTINF:'):
            duration = float(line.partition(':')[2].split(',')[0])
            if not math.isfinite(duration) or not 0 < duration <= 600:
                raise ValueError('Invalid HLS segment duration')
        elif not line.startswith('#'):
            if pending is not None:
                variants.append({'url': child_url(url, line), 'bandwidth': int(pending.get('BANDWIDTH', '0')), 'audio': pending.get('AUDIO', '')})
                pending = None
            elif duration is not None:
                segments.append((child_url(url, line), duration))
                duration = None
            else:
                raise ArchiveError('HLS 列表结构不完整。', reason='invalid_media')
    if pending is not None or (variants and segments):
        raise ArchiveError('HLS 播放列表结构不完整。', reason='invalid_media')
    if variants:
        ranked = [[r['url']] + ([audio[r['audio']]] if r['audio'] in audio else [])
                  for r in sorted(variants, key=lambda r: r['bandwidth'], reverse=True)]
        return {'variants': ranked[0], 'variants_ranked': ranked}
    if '#EXT-X-ENDLIST' not in lines or not segments or len(segments) > 2000 or duration is not None:
        raise ArchiveError('HLS 不是完整点播列表或分片数超限。', reason='hls_unsupported')
    return {'segments': segments, 'initial': initial, 'duration': sum(t for _, t in segments)}


def binary(name):
    path = ROOT / 'tools' / 'ffmpeg' / (name + '.exe' if os.name == 'nt' else name)
    candidate = str(path) if path.is_file() else shutil.which(name)
    if not candidate:
        raise ArchiveError('需要视频组件：运行“安装视频组件.cmd”后重试。', reason='hls_dependency')
    return candidate


def run_tool(args, check, timeout=180, cwd=None):
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                 cwd=cwd, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        deadline = time.monotonic() + timeout
        try:
            while child.poll() is None:
                check()
                if time.monotonic() > deadline:
                    raise ArchiveError('视频合并或校验超时，已保留分片。', reason='hls_validation')
                time.sleep(0.1)
            if child.returncode:
                raise ArchiveError('视频解码或合并失败，未计为恢复成功。', reason='hls_validation')
            out.seek(0)
            return out.read(1024 * 1024)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


class _SegmentCache:
    """Per-asset cache of verified playlist and segment bytes, keyed by request URL."""
    def __init__(self, collector, http, anchor):
        self.collector, self.http, self.anchor = collector, http, anchor
        self.folder = collector.folder / '.hls-cache' / hashlib.sha256(anchor.encode()).hexdigest()
        self.folder.mkdir(parents=True, exist_ok=True)
        self.ledger_path = self.folder / 'segments.json'
        self.ledger = {k: v for k, v in read_json(self.ledger_path).items() if isinstance(v, dict)}
        self.lock = threading.RLock()
        self._dirty = 0

    def flush(self):
        with self.lock:
            if self._dirty:
                atomic_write_text(self.ledger_path, json.dumps(self.ledger), sync=False)
                self.collector.setting('hls_segments', str(int(self.collector.setting('hls_segments') or 0) + self._dirty))
                self._dirty = 0

    def fetch(self, url, limit, stamp='', *, defer_flush=False):
        if limit <= 0:
            raise ArchiveError('视频总大小超过限制。', reason='too_large')
        if asset(url) != asset(self.anchor):
            raise ArchiveError('分片身份不一致。', reason='hls_unsupported')
        endpoint = replay(stamp, url) if stamp else url
        key = hashlib.sha256(endpoint.encode()).hexdigest()
        path = self.folder / (key + '.bin')
        with self.lock:
            receipt = dict(self.ledger.get(key, {}))
        if path.is_file() and path.stat().st_size <= limit and receipt.get('sha256'):
            data = path.read_bytes()
            if len(data) <= limit and hashlib.sha256(data).hexdigest() == receipt['sha256']:
                return data, receipt.get('source_url', endpoint)
        require_space(self.folder, limit)
        data, actual = self._download(self.collector.client if stamp else self.http, endpoint, limit)
        if not data:
            raise ArchiveError('视频分片为空。', reason='invalid_media')
        if '.m3u8' in urlsplit(url).path:
            parse_playlist(bytes(data), url)
        elif not (data[0] == 0x47 or bytes(data[4:8]) in {b'ftyp', b'styp', b'moof', b'moov', b'sidx'}):
            raise ArchiveError('返回的不是视频分片。', reason='invalid_media')
        atomic_write_bytes(path, bytes(data), sync=False)
        with self.lock:
            self.ledger[key] = {'sha256': hashlib.sha256(data).hexdigest(), 'source_url': actual}
            self._dirty += 1
            if not defer_flush:
                atomic_write_text(self.ledger_path, json.dumps(self.ledger), sync=False)
                self.collector.setting('hls_segments', str(int(self.collector.setting('hls_segments') or 0) + self._dirty))
                self._dirty = 0
        if hasattr(self.collector, 'budget'):
            self.collector.budget.last_saved = time.monotonic()
        return bytes(data), actual

    @staticmethod
    def _download(client, endpoint, limit):
        try:
            with client.open(endpoint) as response:
                data = bytearray()
                while block := getattr(response, 'read1', response.read)(256 * 1024):
                    client.check()
                    data.extend(block)
                    if len(data) > limit:
                        raise ArchiveError('视频分片超过大小限制。', reason='too_large')
                if (length := response.headers.get('Content-Length')) and int(length) != len(data):
                    raise OSError('Incomplete segment')
                return data, response.url
        except (OSError, HTTPException, EOFError) as error:
            if policy := getattr(client, 'retry_policy', None):
                policy.failure(endpoint)
            raise ArchiveError('视频分片读取中断，已保留完整分片供后续继续。', reason='network') from error


def _playlist_variants(urls):
    """Expand .m3u8 URLs with non-CMAF and query-free fallbacks, preserving original order first."""
    expanded = list(urls)
    for url in urls:
        u = urlsplit(url)
        if not u.query:
            continue
        pairs = parse_qsl(u.query, keep_blank_values=True)
        no_container = [(k, v) for k, v in pairs if k.lower() != 'container']
        if len(no_container) != len(pairs):
            expanded.append(urlunsplit((u.scheme, u.netloc, u.path, urlencode(no_container), '')))
        expanded.append(urlunsplit((u.scheme, u.netloc, u.path, '', '')))
    return list(dict.fromkeys(expanded))


def _iter_playlists(collector, cache, urls, anchor, *, allow_live=True, allow_wayback=True):
    last = None
    yielded = 0
    if allow_live:
        for url in _playlist_variants(urls)[:5]:
            try:
                playlist = parse_playlist(cache.fetch(url, 1024 ** 2, '')[0], url)
                yielded += 1
                yield url, '', playlist
            except ArchiveError as error:
                last = error
    if not allow_wayback:
        if not yielded:
            raise last or ArchiveError('现网没有可读取的 HLS 播放列表。')
        return
    seen_wb = set()
    for records in collector.client.cdx(anchor):
        for row in list(records[:5]):
            stamp = row.get('timestamp', '')
            if not stamp or (stamp, anchor) in seen_wb:
                continue
            seen_wb.add((stamp, anchor))
            try:
                playlist = parse_playlist(cache.fetch(anchor, 1024 ** 2, stamp)[0], anchor)
                yielded += 1
                yield anchor, stamp, playlist
            except ArchiveError as error:
                last = error
        break
    kind, vid = asset(anchor)
    try:
        pages = collector.client.cdx(f'video.twimg.com/{kind}/{vid}/', 'prefix')
    except (TypeError, ArchiveError):
        pages = ()
    candidates = []
    for records in pages:
        for row in records:
            orig = row.get('original', '')
            if '.m3u8' in urlsplit(orig).path:
                target = orig if orig.startswith('https://') else 'https://' + orig.removeprefix('http://').lstrip('/')
                try:
                    if asset(target) == (kind, vid):
                        candidates.append((row.get('timestamp', ''), target))
                except ArchiveError:
                    continue
        if len(candidates) >= 12:
            break
    for stamp, target in sorted(candidates, reverse=True)[:6]:
        if not stamp or (stamp, target) in seen_wb:
            continue
        seen_wb.add((stamp, target))
        try:
            playlist = parse_playlist(cache.fetch(target, 1024 ** 2, stamp)[0], target)
            yielded += 1
            yield target, stamp, playlist
        except ArchiveError as error:
            last = error
    if not yielded:
        raise last or ArchiveError('没有可读取的 HLS 存档。')


def _write_tracks(collector, cache, url, stamp, playlist, cap):
    candidates, last_error = playlist.get('variants_ranked') or [playlist.get('variants', [url])], None
    for tracks in candidates:
        try:
            total, sources, local_playlists, expected = 0, [], [], 0
            for track_index, track in enumerate(tracks):
                plan = playlist if track == url and 'segments' in playlist else parse_playlist(cache.fetch(track, 1024 ** 2, stamp)[0], track)
                if 'segments' not in plan:
                    raise ArchiveError('HLS 嵌套层级超限。', reason='hls_unsupported')
                expected = max(expected, plan['duration'])
                lines = ['#EXTM3U', '#EXT-X-VERSION:7', '#EXT-X-TARGETDURATION:600', '#EXT-X-MEDIA-SEQUENCE:0']
                if plan['initial']:
                    data, actual = cache.fetch(plan['initial'], min(16 * 1024 ** 2, cap - total), stamp)
                    total += len(data)
                    sources.append(actual)
                    name = f'init-{track_index}.mp4'
                    atomic_write_bytes(cache.folder / name, data, sync=False)
                    lines.append(f'#EXT-X-MAP:URI="{name}"')
                segments = plan['segments']
                parallel_live = not stamp and len(segments) >= 4
                try:
                    if parallel_live:
                        for start in range(0, len(segments), 4):
                            collector.client.check()
                            chunk = segments[start:start + 4]
                            seg_limit = min(64 * 1024 ** 2, max(1, cap - total))
                            with ThreadPoolExecutor(max_workers=len(chunk)) as pool:
                                fetched = list(pool.map(lambda s: cache.fetch(s[0], seg_limit, '', defer_flush=True), chunk))
                            for offset, ((_, duration), (data, actual)) in enumerate(zip(chunk, fetched)):
                                index = start + offset
                                total += len(data)
                                sources.append(actual)
                                if total > cap:
                                    raise ArchiveError('视频总大小超过限制。', reason='too_large')
                                name = f'part-{track_index}-{index}.' + ('m4s' if plan['initial'] else 'ts')
                                atomic_write_bytes(cache.folder / name, data, sync=False)
                                lines.extend([f'#EXTINF:{duration},', name])
                            collector.log(f'HLS 已读取分片 {min(start + len(chunk), len(segments))}/{len(segments)}')
                            if cache._dirty >= 8:
                                cache.flush()
                    else:
                        for index, (segment, duration) in enumerate(segments):
                            collector.client.check()
                            data, actual = cache.fetch(segment, min(64 * 1024 ** 2, cap - total), stamp, defer_flush=True)
                            total += len(data)
                            sources.append(actual)
                            if total > cap:
                                raise ArchiveError('视频总大小超过限制。', reason='too_large')
                            name = f'part-{track_index}-{index}.' + ('m4s' if plan['initial'] else 'ts')
                            atomic_write_bytes(cache.folder / name, data, sync=False)
                            lines.extend([f'#EXTINF:{duration},', name])
                            collector.log(f'HLS 已读取分片 {index + 1}/{len(segments)}')
                finally:
                    cache.flush()
                lines.append('#EXT-X-ENDLIST')
                local = cache.folder / f'track-{track_index}.m3u8'
                atomic_write_text(local, '\n'.join(lines) + '\n', sync=False)
                local_playlists.append(local)
            return total, sources, local_playlists, expected
        except ArchiveError as error:
            last_error = error
            if error.reason in {'too_large', 'hls_unsupported'} and len(candidates) == 1:
                raise
    raise last_error


def _merge_and_publish(collector, ffmpeg, ffprobe, local_playlists, expected, destination, total):
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix('.part.mp4')
    require_space(destination, total)
    try:
        args = [ffmpeg, '-nostdin', '-v', 'error', '-y']
        for local in local_playlists:
            args += ['-protocol_whitelist', 'file,crypto', '-allowed_extensions', 'ALL', '-i', str(local)]
        args += ['-map', '0:v:0', '-map', '1:a:0' if len(local_playlists) > 1 else '0:a?', '-c', 'copy', '-movflags', '+faststart', str(temporary)]
        run_tool(args, collector.client.check)
        metadata = json.loads(run_tool([ffprobe, '-v', 'error', '-protocol_whitelist', 'file', '-show_format', '-show_streams', '-of', 'json', str(temporary)], collector.client.check))
        duration = float(metadata.get('format', {}).get('duration', 0))
        if not math.isfinite(duration) or abs(duration - expected) > max(2, expected * 0.03) or not any(s.get('codec_type') == 'video' for s in metadata.get('streams', [])):
            raise ArchiveError('视频时长或轨道不完整。', reason='hls_validation')
        run_tool([ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist', 'file', '-i', str(temporary), '-map', '0:v', '-map', '0:a?', '-f', 'null', '-'], collector.client.check, timeout=300)
        if not file_valid(temporary, 'video'):
            raise ArchiveError('合并视频结构校验失败。', reason='hls_validation')
        sha = file_sha256(temporary, chunk=1024 * 1024, on_chunk=collector.client.check)
        final = destination.with_name(f'{destination.stem}_{sha[:12]}.mp4')
        replace_file(temporary, final)
        return final, sha, duration
    finally:
        temporary.unlink(missing_ok=True)


def recover(collector, http, post, item, destination, max_bytes, *, allow_live=True, allow_wayback=True):
    ffmpeg, ffprobe = binary('ffmpeg'), binary('ffprobe')
    urls = list(dict.fromkeys(u for u in item['urls'] if '.m3u8' in urlsplit(u).path))
    if not urls:
        raise ArchiveError('没有 HLS 播放列表。', reason='hls_unsupported')
    anchor = urls[0]
    asset(anchor)
    cache = _SegmentCache(collector, http, anchor)
    last_error = None
    for url, stamp, playlist in _iter_playlists(collector, cache, urls, anchor, allow_live=allow_live, allow_wayback=allow_wayback):
        try:
            total, sources, local_playlists, expected = _write_tracks(collector, cache, url, stamp, playlist, max_bytes or 512 * 1024 ** 2)
            final, sha, duration = _merge_and_publish(collector, ffmpeg, ffprobe, local_playlists, expected, destination, total)
            return {'file': final, 'sha256': sha, 'bytes': final.stat().st_size, 'validation_version': VALIDATION_VERSION,
                    'hls': {'playlist': url, 'scope': 'wayback' if stamp else 'current_public', 'segments': len(sources),
                            'duration': duration, 'checked_at': now(), 'sources': sources, 'decoded': True}}
        except ArchiveError as error:
            last_error = error
    raise last_error or ArchiveError('没有可读取的 HLS 存档。')
