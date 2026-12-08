"""Versioned collection summaries and bounded, read-only online pagination.

Old collections need one full read on first use; subsequent polls use the small
summary cache. Cache invalidation uses the atomically replaced manifest's stat.
"""
from collections import OrderedDict
import hashlib
import json
from pathlib import Path
import threading
from shiguangji.core.atomic_io import atomic_write_text
from shiguangji.core.stored_text import file_stamp as fingerprint
from shiguangji.media.media_inventory import inventory

_lock = threading.RLock()
_summaries, _documents = OrderedDict(), OrderedDict()
MAX_DOCUMENT_BYTES = 64*1024*1024


def _clone_summary(value):
    clone = dict(value)
    for key in ('counts', 'media_issues', 'media_inventory', 'last_run', 'identity', 'task_summary'):
        if isinstance(clone.get(key), dict):
            clone[key] = dict(clone[key])
    for key in ('posts', 'months', 'errors'):
        if isinstance(clone.get(key), list):
            clone[key] = list(clone[key])
    return clone


def _build_index(posts):
    rows = []
    for p in posts:
        media = p.get('media', [])
        created = p.get('created_at', '') or ''
        month = created[:7] or 'unknown'
        search = f"{p.get('text', '') or ''} {p['id']} {p.get('shortcode', '')}".lower()
        has_saved = has_saved_video = has_missing = has_image = has_video = False
        for m in media:
            is_saved = m.get('status') == 'saved' and bool(m.get('path'))
            mk = m.get('kind', '')
            if is_saved:
                has_saved = True
                if mk == 'video':
                    has_saved_video = True
            else:
                has_missing = True
            if mk == 'image':
                has_image = True
            elif mk in {'video', 'hls'}:
                has_video = True
        rows.append((
            p, search, month, created, int(p['id']),
            has_saved, has_saved_video, bool(media), has_missing,
            not (p.get('text', '') or '').strip(), has_image, has_video,
        ))
    desc = sorted(rows, key=lambda r: (r[3], r[4]), reverse=True)
    desc.sort(key=lambda r: not bool(r[3]))
    asc = sorted(rows, key=lambda r: (r[3], r[4]))
    asc.sort(key=lambda r: not bool(r[3]))
    return desc, asc


def summarize(manifest, revision):
    value = {k:v for k,v in manifest.items() if k != 'posts'}
    posts = manifest.get('posts', [])
    missing = [m for p in posts for m in p.get('media',[]) if m.get('status') != 'saved']
    inv = manifest.get('media_inventory') if isinstance(manifest.get('media_inventory'), dict) and manifest['media_inventory'].get('schema') == 1 else inventory(posts)
    value.update(content_revision=revision, posts=[], media_inventory=inv, months=sorted({p.get('created_at','')[:7] or 'unknown' for p in posts}, reverse=True),
                 media_issues={
                     'network':sum(m.get('error_kind') == 'network' or m.get('recovery_error_kind') == 'network' for m in missing),
                     'not_found':sum(m.get('error_kind') == 'not_found' for m in missing),
                     'access_denied':sum(m.get('error_kind') == 'access_denied' for m in missing),
                     'unsupported':sum(m.get('kind') == 'hls' or m.get('error_kind') == 'unsupported_hls' for m in missing),
                     'continuing':sum(bool(m.get('cc_more') or m.get('cc_pending_indexes') or m.get('cc_remaining_indexes')) for m in missing if m.get('kind') in {'image','video'})})
    return value


def publish_summary(folder, manifest, raw, *, revision=None):
    path = Path(folder)/'manifest.json'
    stamp = fingerprint(path)
    value = summarize(manifest, revision or hashlib.sha256(raw).hexdigest())
    atomic_write_text(Path(folder)/'summary.json', json.dumps({'schema':2,'manifest_stat':stamp,'summary':value},ensure_ascii=False), sync=False)
    with _lock:
        _summaries[str(path)] = (stamp,value)
        _summaries.move_to_end(str(path))
        while len(_summaries)>512: _summaries.popitem(last=False)


def _read_cached_entry(folder):
    path = Path(folder)/'manifest.json'
    key = str(path)
    with _lock:
        stamp = fingerprint(path)
        cached = _documents.get(key)
        if cached and cached[0] == stamp:
            _documents.move_to_end(key)
            return cached
    # Do disk work outside the shared cache lock; retry an atomic replacement.
    for _ in range(3):
        stamp = fingerprint(path)
        raw = path.read_bytes()
        document = json.loads(raw)
        if fingerprint(path) == stamp: break
    else:
        raise OSError('合集正在更新，请稍后重试。')
    entry = [stamp, document, raw, hashlib.sha256(raw).hexdigest(), None]
    with _lock:
        _documents[key] = entry
        _documents.move_to_end(key)
        while len(_documents)>1 and sum(len(v[2]) for v in _documents.values())>MAX_DOCUMENT_BYTES:
            _documents.popitem(last=False)
    return entry


def read_document(folder):
    entry = _read_cached_entry(folder)
    return entry[1], entry[2]


def read_summary(folder):
    path = Path(folder)/'manifest.json'
    stamp = fingerprint(path)
    with _lock:
        cached = _summaries.get(str(path))
        if cached and cached[0] == stamp: return _clone_summary(cached[1])
    try:
        saved = json.loads((Path(folder)/'summary.json').read_text(encoding='utf-8'))
        if saved.get('schema') != 2 or saved['manifest_stat'] != stamp: raise ValueError()
        value = saved['summary']
        if not isinstance(value,dict) or not value.get('content_revision'): raise ValueError()
    except (OSError,ValueError,KeyError,TypeError):
        entry = _read_cached_entry(folder)
        value = summarize(entry[1], entry[3])
        # Legacy fallback is deliberately read-only. First write occurs on export.
    with _lock:
        _summaries[str(path)] = (stamp,value)
        _summaries.move_to_end(str(path))
        while len(_summaries)>512: _summaries.popitem(last=False)
    return _clone_summary(value)


def post_page(folder, params):
    limit = max(1,min(200,int(params.get('limit','40'))))
    offset = max(0,int(params.get('offset','0')))
    q = params.get('search','').strip().lower()[:1000]
    month,kind = params.get('month','all'),params.get('type','all')
    if kind not in {'all','saved','saved-video','text','missing','missing-text','image','video'}: raise ValueError('筛选类型无效。')
    entry = _read_cached_entry(folder)
    revision = entry[3]
    if params.get('revision') and params['revision'] != revision:
        return {'stale':True,'revision':revision,'posts':[],'total':0,'offset':0,'has_more':False}
    index = entry[4]
    if index is None:
        index = _build_index(entry[1].get('posts', []))
        entry[4] = index
    rows = index[1] if params.get('sort', 'desc') == 'asc' else index[0]
    if not q and month == 'all' and kind == 'all':
        total = len(rows)
        page = [r[0] for r in rows[offset:offset + limit]]
        return {'revision':revision,'posts':page,'offset':offset,'total':total,'has_more':offset+limit<total}
    kind_idx = {'saved': 5, 'saved-video': 6, 'missing': 8, 'missing-text': 9, 'image': 10, 'video': 11}.get(kind)
    matched = []
    for r in rows:
        if q and q not in r[1]: continue
        if month != 'all' and r[2] != month: continue
        if kind == 'text':
            if r[7]: continue
        elif kind_idx is not None and not r[kind_idx]:
            continue
        matched.append(r[0])
    total = len(matched)
    return {'revision':revision,'posts':matched[offset:offset+limit],'offset':offset,'total':total,'has_more':offset+limit<total}
