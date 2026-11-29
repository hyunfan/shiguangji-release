"""Restore bounded, unencrypted VOD playlists for one explicit X video asset.

Only the Python transport accesses the network. FFmpeg receives rewritten local
playlists, with network protocols disabled. Partial segments are reusable but
never published as successfully recovered media.
"""
import hashlib
import json
import math
import os
from http.client import HTTPException
import re
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urljoin, urlsplit
from shiguangji import APP_ROOT
from shiguangji.core.atomic_io import atomic_write_bytes, atomic_write_text, replace_file
from shiguangji.core.archive_support import replay, now
from shiguangji.core.core_errors import ArchiveError
from shiguangji.media.media_files import file_valid, VALIDATION_VERSION
from shiguangji.storage.storage_guard import require_space

ROOT=APP_ROOT


def asset(url):
    u=urlsplit(url)
    m=re.match(r'^/(ext_tw_video|amplify_video)/(\d+)/',u.path)
    if (u.scheme!='https' or u.hostname!='video.twimg.com' or u.port not in (None,443)
            or u.username or u.fragment or not m or '%' in u.path or '\\' in u.path
            or any(p in {'.','..'} for p in u.path.split('/'))):
        raise ArchiveError('HLS 链接缺少明确的视频身份。',reason='hls_unsupported')
    return m.groups()


def child_url(base, value):
    target=urljoin(base,value)
    if asset(target)!=asset(base):raise ArchiveError('HLS 分片属于另一视频，未采用。',reason='hls_unsupported')
    return target


def attributes(line):
    return {key:value.strip('"') for key,value in re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)',line.partition(':')[2])}


def parse_playlist(raw, url):
    try:return _parse_playlist(raw,url)
    except (ValueError,KeyError,TypeError) as error:
        raise ArchiveError('HLS 播放列表字段无效或不完整。',reason='invalid_media') from error


def _parse_playlist(raw, url):
    if len(raw)>1024*1024:raise ArchiveError('HLS 播放列表过大。',reason='hls_unsupported')
    lines=[line.strip() for line in raw.decode('utf-8-sig').splitlines() if line.strip()]
    if not lines or lines[0]!='#EXTM3U':raise ArchiveError('返回的不是 HLS 播放列表。',reason='invalid_media')
    variants=[];audio={};pending=None;segments=[];initial=None;duration=None
    for line in lines[1:]:
        if line.startswith(('#EXT-X-KEY:','#EXT-X-SESSION-KEY:')) and attributes(line).get('METHOD')!='NONE':
            raise ArchiveError('该 HLS 含加密内容，保留入口。',reason='hls_unsupported')
        if line.startswith(('#EXT-X-BYTERANGE:','#EXT-X-DISCONTINUITY','#EXT-X-GAP')):
            raise ArchiveError('该 HLS 使用暂不支持的范围、缺片或时间断点，保留入口。',reason='hls_unsupported')
        if line.startswith('#EXT-X-STREAM-INF:'):pending=attributes(line)
        elif line.startswith('#EXT-X-MEDIA:'):
            a=attributes(line)
            if a.get('TYPE')=='AUDIO' and a.get('URI'):audio.setdefault(a.get('GROUP-ID',''),child_url(url,a['URI']))
        elif line.startswith('#EXT-X-MAP:'):
            a=attributes(line)
            if initial or 'BYTERANGE' in a:raise ArchiveError('HLS 初始化片段范围暂不支持。',reason='hls_unsupported')
            initial=child_url(url,a['URI'])
        elif line.startswith('#EXTINF:'):
            duration=float(line.partition(':')[2].split(',')[0])
            if not math.isfinite(duration) or not 0<duration<=600:raise ValueError('Invalid HLS segment duration')
        elif not line.startswith('#'):
            if pending is not None:
                variants.append({'url':child_url(url,line),'bandwidth':int(pending.get('BANDWIDTH','0')),'audio':pending.get('AUDIO','')});pending=None
            elif duration is not None:
                segments.append((child_url(url,line),duration));duration=None
            else:raise ArchiveError('HLS 列表结构不完整。',reason='invalid_media')
    if pending is not None or (variants and segments):
        raise ArchiveError('HLS 播放列表结构不完整。',reason='invalid_media')
    if variants:
        ranked=[[row['url']]+([audio[row['audio']]] if row['audio'] in audio else [])
                for row in sorted(variants,key=lambda row:row['bandwidth'],reverse=True)]
        return {'variants':ranked[0],'variants_ranked':ranked}
    if '#EXT-X-ENDLIST' not in lines or not segments or len(segments)>2000 or duration is not None:
        raise ArchiveError('HLS 不是完整点播列表或分片数超限。',reason='hls_unsupported')
    return {'segments':segments,'initial':initial,'duration':sum(t for _,t in segments)}


def binary(name):
    path=ROOT/'tools'/'ffmpeg'/(name+'.exe' if os.name=='nt' else name)
    candidate=str(path) if path.is_file() else shutil.which(name)
    if not candidate:raise ArchiveError('需要视频组件：运行“安装视频组件.cmd”后重试。',reason='hls_dependency')
    return candidate


def run_tool(args, check, timeout=180, cwd=None):
    with tempfile.TemporaryFile() as out,tempfile.TemporaryFile() as err:
        child=subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=out,stderr=err,
                               cwd=cwd, creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        deadline=time.monotonic()+timeout
        try:
            while child.poll() is None:
                check()
                if time.monotonic()>deadline:raise ArchiveError('视频合并或校验超时，已保留分片。',reason='hls_validation')
                time.sleep(.1)
            if child.returncode:raise ArchiveError('视频解码或合并失败，未计为恢复成功。',reason='hls_validation')
            out.seek(0);return out.read(1024*1024)
        finally:
            if child.poll() is None:child.kill();child.wait(timeout=5)


def _load_ledger(path):
    try:ledger=json.loads(path.read_text(encoding='utf-8'))
    except (OSError,ValueError):ledger={}
    # This is a disposable cache, not archive data. Invalid receipts are fetched
    # and checked again instead of aborting the account's whole recovery task.
    if not isinstance(ledger,dict):ledger={}
    return {key:value for key,value in ledger.items() if isinstance(value,dict)}


class _SegmentCache:
    """Per-asset cache of verified playlist and segment bytes, keyed by request URL."""

    def __init__(self, collector, http, anchor):
        self.collector,self.http,self.anchor=collector,http,anchor
        self.folder=collector.folder/'.hls-cache'/hashlib.sha256(anchor.encode()).hexdigest()
        self.folder.mkdir(parents=True,exist_ok=True)
        self.ledger_path=self.folder/'segments.json'
        self.ledger=_load_ledger(self.ledger_path)

    def fetch(self, url, limit, stamp=''):
        if limit <= 0:raise ArchiveError('视频总大小超过限制。',reason='too_large')
        if asset(url)!=asset(self.anchor):raise ArchiveError('分片身份不一致。',reason='hls_unsupported')
        endpoint=replay(stamp,url) if stamp else url
        key=hashlib.sha256(endpoint.encode()).hexdigest();path=self.folder/(key+'.bin')
        receipt=self.ledger.get(key,{})
        if path.is_file() and path.stat().st_size<=limit and receipt.get('sha256'):
            data=path.read_bytes()
            if len(data)<=limit and hashlib.sha256(data).hexdigest()==receipt['sha256']:
                return data,receipt.get('source_url',endpoint)
        require_space(self.folder,limit)
        client=self.collector.client if stamp else self.http
        data,actual=self._download(client,endpoint,limit)
        if not data:raise ArchiveError('视频分片为空。',reason='invalid_media')
        if '.m3u8' in urlsplit(url).path:
            parse_playlist(bytes(data),url)
        elif not (data[0]==0x47 or bytes(data[4:8]) in {b'ftyp',b'styp',b'moof',b'moov',b'sidx'}):
            raise ArchiveError('返回的不是视频分片。',reason='invalid_media')
        atomic_write_bytes(path,bytes(data))
        self.ledger[key]={'sha256':hashlib.sha256(data).hexdigest(),'source_url':actual}
        atomic_write_text(self.ledger_path,json.dumps(self.ledger))
        count=int(self.collector.setting('hls_segments') or 0)+1
        self.collector.setting('hls_segments',str(count))
        if hasattr(self.collector,'budget'):
            self.collector.budget.last_saved=time.monotonic()
        return bytes(data),actual

    @staticmethod
    def _download(client, endpoint, limit):
        try:
            with client.open(endpoint) as response:
                data=bytearray()
                while block:=getattr(response,'read1',response.read)(256*1024):
                    client.check();data.extend(block)
                    if len(data)>limit:raise ArchiveError('视频分片超过大小限制。',reason='too_large')
                length=response.headers.get('Content-Length')
                if length and int(length)!=len(data):raise OSError('Incomplete segment')
                return data,response.url
        except (OSError,HTTPException,EOFError) as error:
            policy=getattr(client,'retry_policy',None)
            if policy:policy.failure(endpoint)
            raise ArchiveError('视频分片读取中断，已保留完整分片供后续继续。',reason='network') from error


def _select_playlist(collector, cache, urls, anchor):
    """Try the current public original first, then exact or same-asset archived playlists."""
    attempts=[(u,'') for u in urls[:3]]
    last=None;selected=None
    for url,stamp in attempts:
        try:selected=(url,stamp,parse_playlist(cache.fetch(url,1024**2,stamp)[0],url));break
        except ArchiveError as error:last=error
    if selected is None:
        exact_rows=[]
        for records in collector.client.cdx(anchor):
            exact_rows=list(records[:3])
            for row in exact_rows:
                try:selected=(anchor,row['timestamp'],parse_playlist(cache.fetch(anchor,1024**2,row['timestamp'])[0],anchor));break
                except ArchiveError as error:last=error
            break
        if selected is None and not exact_rows:
            kind,vid=asset(anchor)
            prefix=f'video.twimg.com/{kind}/{vid}/'
            try:
                pages=collector.client.cdx(prefix,'prefix')
            except TypeError:
                pages=()
            candidates=[]
            for records in pages:
                for row in records:
                    orig=row.get('original','')
                    if '.m3u8' in urlsplit(orig).path:
                        try:
                            if asset(orig if orig.startswith('https://') else 'https://'+orig.lstrip('/'))==(kind,vid):
                                candidates.append(row)
                        except ArchiveError:
                            continue
                if len(candidates)>=6:break
            for row in sorted(candidates,key=lambda r:r.get('timestamp',''),reverse=True)[:3]:
                orig=row['original']
                target=orig if orig.startswith('https://') else 'https://'+orig.removeprefix('http://').lstrip('/')
                try:selected=(target,row['timestamp'],parse_playlist(cache.fetch(target,1024**2,row['timestamp'])[0],target));break
                except ArchiveError as error:last=error
    if selected is None:raise last or ArchiveError('没有可读取的 HLS 存档。')
    return selected


def _write_tracks(collector, cache, url, stamp, playlist, cap):
    """Fetch every track's segments into the cache and write local-only playlists."""
    candidates=playlist.get('variants_ranked') or [playlist.get('variants',[url])]
    last_error=None
    for tracks in candidates:
        try:
            total=0;sources=[];local_playlists=[];expected=0
            for track_index,track in enumerate(tracks):
                plan=playlist if track==url and 'segments' in playlist else parse_playlist(cache.fetch(track,1024**2,stamp)[0],track)
                if 'segments' not in plan:raise ArchiveError('HLS 嵌套层级超限。',reason='hls_unsupported')
                expected=max(expected,plan['duration'])
                lines=['#EXTM3U','#EXT-X-VERSION:7','#EXT-X-TARGETDURATION:600','#EXT-X-MEDIA-SEQUENCE:0']
                if plan['initial']:
                    data,actual=cache.fetch(plan['initial'],min(16*1024**2,cap-total),stamp);total+=len(data);sources.append(actual)
                    name=f'init-{track_index}.mp4';atomic_write_bytes(cache.folder/name,data);lines.append(f'#EXT-X-MAP:URI="{name}"')
                for index,(segment,duration) in enumerate(plan['segments']):
                    collector.client.check()
                    data,actual=cache.fetch(segment,min(64*1024**2,cap-total),stamp)
                    total+=len(data);sources.append(actual)
                    if total>cap:raise ArchiveError('视频总大小超过限制。',reason='too_large')
                    name=f'part-{track_index}-{index}.'+('m4s' if plan['initial'] else 'ts')
                    atomic_write_bytes(cache.folder/name,data)
                    lines.extend([f'#EXTINF:{duration},',name])
                    collector.log(f'HLS 已读取分片 {index+1}/{len(plan["segments"])}')
                lines.append('#EXT-X-ENDLIST')
                local=cache.folder/f'track-{track_index}.m3u8';atomic_write_text(local,'\n'.join(lines)+'\n');local_playlists.append(local)
            return total,sources,local_playlists,expected
        except ArchiveError as error:
            last_error=error
            if error.reason in {'too_large','hls_unsupported'} and len(candidates)==1:
                raise
    raise last_error


def _merge_and_publish(collector, ffmpeg, ffprobe, local_playlists, expected, destination, total):
    """Merge local playlists offline, decode-check the result, then publish it by hash."""
    destination.parent.mkdir(parents=True,exist_ok=True)
    temporary=destination.with_suffix('.part.mp4')
    require_space(destination,total)
    try:
        args=[ffmpeg,'-nostdin','-v','error','-y']
        for local in local_playlists:args+=['-protocol_whitelist','file,crypto','-allowed_extensions','ALL','-i',str(local)]
        args+=['-map','0:v:0','-map','1:a:0' if len(local_playlists)>1 else '0:a?','-c','copy','-movflags','+faststart',str(temporary)]
        run_tool(args,collector.client.check)
        metadata=json.loads(run_tool([ffprobe,'-v','error','-protocol_whitelist','file','-show_format','-show_streams','-of','json',str(temporary)],collector.client.check))
        duration=float(metadata.get('format',{}).get('duration',0))
        if not math.isfinite(duration) or abs(duration-expected)>max(2,expected*.03) or not any(s.get('codec_type')=='video' for s in metadata.get('streams',[])):
            raise ArchiveError('视频时长或轨道不完整。',reason='hls_validation')
        run_tool([ffmpeg,'-nostdin','-v','error','-xerror','-protocol_whitelist','file','-i',str(temporary),'-map','0:v','-map','0:a?','-f','null','-'],collector.client.check,timeout=300)
        if not file_valid(temporary,'video'):raise ArchiveError('合并视频结构校验失败。',reason='hls_validation')
        sha=hashlib.sha256()
        with temporary.open('rb') as reader:
            while block:=reader.read(1024*1024):collector.client.check();sha.update(block)
        final=destination.with_name(destination.stem+'_'+sha.hexdigest()[:12]+'.mp4')
        replace_file(temporary,final)
        return final,sha.hexdigest(),duration
    finally:temporary.unlink(missing_ok=True)


def recover(collector, http, post, item, destination, max_bytes):
    ffmpeg,ffprobe=binary('ffmpeg'),binary('ffprobe')
    urls=list(dict.fromkeys(u for u in item['urls'] if '.m3u8' in urlsplit(u).path))
    if not urls:raise ArchiveError('没有 HLS 播放列表。',reason='hls_unsupported')
    anchor=urls[0];asset(anchor)
    cache=_SegmentCache(collector,http,anchor)
    cap=max_bytes or 512*1024**2
    url,stamp,playlist=_select_playlist(collector,cache,urls,anchor)
    total,sources,local_playlists,expected=_write_tracks(collector,cache,url,stamp,playlist,cap)
    final,sha,duration=_merge_and_publish(collector,ffmpeg,ffprobe,local_playlists,expected,destination,total)
    return {'file':final,'sha256':sha,'bytes':final.stat().st_size,'validation_version':VALIDATION_VERSION,
            'hls':{'playlist':url,'scope':'wayback' if stamp else 'current_public','segments':len(sources),
                   'duration':duration,'checked_at':now(),'sources':sources,'decoded':True}}
