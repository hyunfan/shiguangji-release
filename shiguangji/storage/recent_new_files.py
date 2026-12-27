"""Cross-account journal of recently saved media files across runs and queues."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import threading
import time
from shiguangji.core.atomic_io import atomic_write_text
from shiguangji.core.stored_text import file_stamp
from shiguangji.media.media_inventory import is_cover, is_saved, media_asset_key

JOURNAL_NAME = '.recent-new-files.json'
MAX_RECENT_ITEMS = 500
_MEDIA_EXTS = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.avif', '.mp4', '.webm', '.mov'}
_VIDEO_EXTS = {'.mp4', '.webm', '.mov'}
_lock = threading.RLock()
_cache = {}
_saved_cache = {}
_count_cache = {}


def _valid_path(path):
    return (isinstance(path, str) and path.startswith('media/') and '\\' not in path
            and all(part not in {'', '.', '..'} for part in path.split('/')))


def _clean_item(handle, item, *, run_id='', added_at=''):
    if not isinstance(handle, str) or not handle or not isinstance(item, dict):
        return None
    path = item.get('path')
    if not _valid_path(path):
        return None
    return {
        'handle': handle,
        'path': path,
        'kind': 'video' if item.get('kind') == 'video' else 'image',
        'is_cover': bool(item.get('is_cover')),
        'asset_key': str(item.get('asset_key') or ''),
        'poster_path': str(item.get('poster_path') or '') if _valid_path(item.get('poster_path')) else '',
        'post_id': str(item.get('post_id') or ''),
        'shortcode': str(item.get('shortcode') or ''),
        'created_at': str(item.get('created_at') or ''),
        'text': str(item.get('text') or '')[:140],
        'bytes': int(item['bytes']) if isinstance(item.get('bytes'), int) and item['bytes'] > 0 else 0,
        'sha256': str(item.get('sha256') or '').lower() if isinstance(item.get('sha256'), str) and len(item.get('sha256') or '') == 64 else '',
        'source': str(item.get('source') or 'wayback'),
        'reused': bool(item.get('reused')),
        'run_id': str(item.get('run_id') or run_id or ''),
        'added_at': str(item.get('added_at') or added_at or ''),
    }


def _read_journal(base):
    path = Path(base) / JOURNAL_NAME
    key = str(path)
    try:
        stamp = file_stamp(path)
    except OSError:
        with _lock:
            _cache.pop(key, None)
        return []
    with _lock:
        cached = _cache.get(key)
        if cached and cached[0] == stamp:
            return list(cached[1])
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
        items = raw.get('items', []) if isinstance(raw, dict) and raw.get('schema') == 1 else []
        cleaned = [c for it in items if isinstance(it, dict) and (c := _clean_item(it.get('handle', ''), it))]
    except (OSError, ValueError, TypeError):
        cleaned = []
    with _lock:
        _cache[key] = (stamp, cleaned)
        while len(_cache) > 16:
            _cache.pop(next(iter(_cache)))
    return list(cleaned)


def record_recent_new_files(base, handle, items, *, run_id='', added_at=''):
    """Prepend newly saved items for ``handle`` to the cross-account journal."""
    fresh = [c for it in (items or ()) if (c := _clean_item(handle, it, run_id=run_id, added_at=added_at))]
    if not fresh:
        return []
    base = Path(base)
    path = base / JOURNAL_NAME
    with _lock:
        existing = _read_journal(base)
        merged, seen = [], set()
        for entry in fresh + existing:
            dedupe_key = (entry['handle'], entry['path'])
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            merged.append(entry)
            if len(merged) >= MAX_RECENT_ITEMS:
                break
        atomic_write_text(path, json.dumps({'schema': 1, 'items': merged}, ensure_ascii=False), sync=False)
        try:
            _cache[str(path)] = (file_stamp(path), list(merged))
        except OSError:
            _cache.pop(str(path), None)
        return merged


_FILE_HASH12_RE = re.compile(r'_([0-9a-f]{12})\.[a-z0-9]+$', re.I)


def _dedupe_feed(entries):
    video_assets = {e['asset_key'] for e in entries if e.get('kind') == 'video' and e.get('asset_key')}
    seen_sha, seen_ak, seen_path, out = set(), set(), set(), []
    for e in entries:
        ak = e.get('asset_key') or ''
        if e.get('is_cover') and ak and ak in video_assets:
            continue
        pkey = (e['handle'], e['path'])
        if pkey in seen_path:
            continue
        sha = e.get('sha256') or ''
        sz = int(e.get('bytes') or 0)
        if sz > 0:
            hash_key = sha if sha else (m[1].lower() if (m := _FILE_HASH12_RE.search(e['path'])) else '')
            if hash_key:
                skey = (hash_key[:12], sz)
                if skey in seen_sha:
                    continue
                seen_sha.add(skey)
        if ak:
            if ak in seen_ak:
                continue
            seen_ak.add(ak)
        seen_path.add(pkey)
        out.append(e)
    return out


def dedupe_new_files(handle, items):
    """Clean and collapse paired video covers & duplicate files for a single account."""
    cleaned = [c for it in (items or ()) if (c := _clean_item(handle, it))]
    return _dedupe_feed(cleaned)


def invalidate_recent_new_files(base=None):
    """Clear cached counts and saved-media snapshots after collection deletion or changes."""
    with _lock:
        if base is None:
            _cache.clear()
            _saved_cache.clear()
            _count_cache.clear()
            return
        targets = {str(Path(base))}
        try:
            targets.add(str(Path(base).resolve()))
        except OSError:
            pass
        for key in list(_count_cache):
            if key in targets:
                _count_cache.pop(key, None)
        for key in list(_saved_cache):
            if key[0] in targets:
                _saved_cache.pop(key, None)
        journal_targets = {str(Path(t) / JOURNAL_NAME) for t in targets}
        for key in list(_cache):
            if key in journal_targets:
                _cache.pop(key, None)


def _merged_existing(base, *, live_handle='', live_items=()):
    base = Path(base)
    live = [c for it in (live_items or ()) if (c := _clean_item(live_handle, it))] if live_handle else []
    stored = _read_journal(base)
    if not live and not stored:
        return []
    exists_cache = {}
    merged = []
    for entry in live + stored:
        handle = entry['handle']
        if handle not in exists_cache:
            exists_cache[handle] = (base / handle / 'manifest.json').is_file()
        if not exists_cache[handle]:
            continue
        merged.append(entry)
    return _dedupe_feed(merged)


def recent_new_files_count(base, *, live_handle='', live_items=()):
    base = Path(base)
    if live_handle and live_items:
        return len(_merged_existing(base, live_handle=live_handle, live_items=live_items))
    path = base / JOURNAL_NAME
    try:
        jstamp = file_stamp(path)
    except OSError:
        return 0
    try:
        dir_mtime = base.stat().st_mtime_ns
    except OSError:
        dir_mtime = 0
    key = str(base)
    with _lock:
        cached = _count_cache.get(key)
        if cached and cached[0] == (jstamp, dir_mtime):
            return cached[1]
    count = len(_merged_existing(base))
    with _lock:
        _count_cache[key] = ((jstamp, dir_mtime), count)
        while len(_count_cache) > 16:
            _count_cache.pop(next(iter(_count_cache)))
    return count


def read_recent_new_files(base, *, live_handle='', live_items=(), limit=300):
    merged = _merged_existing(base, live_handle=live_handle, live_items=live_items)
    counts = {}
    for entry in merged:
        counts[entry['handle']] = counts.get(entry['handle'], 0) + 1
    accounts = [{'handle': h, 'count': c} for h, c in counts.items()]
    return {'items': merged[:max(1, min(MAX_RECENT_ITEMS, int(limit)))], 'total': len(merged), 'accounts': accounts}


def _scan_media_dir(handle, media_dir):
    rows = []
    stack = [(media_dir, '')]
    while stack:
        folder, rel_prefix = stack.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    name = entry.name
                    if entry.is_dir(follow_symlinks=False):
                        stack.append((Path(entry.path), f'{rel_prefix}{name}/'))
                    elif entry.is_file(follow_symlinks=False):
                        ext = Path(name).suffix.lower()
                        if ext not in _MEDIA_EXTS:
                            continue
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if st.st_size <= 0:
                            continue
                        rows.append((st.st_mtime_ns, handle, f'media/{rel_prefix}{name}', ext in _VIDEO_EXTS, st.st_size))
        except OSError:
            continue
    return rows


def read_recent_saved_media(base, *, limit=150):
    """Scan local media/ folders across collections and return most recently written media."""
    base = Path(base)
    limit = max(1, min(300, int(limit)))
    cache_key = (str(base), limit)
    now_mono = time.monotonic()
    with _lock:
        cached = _saved_cache.get(cache_key)
        if cached and now_mono - cached[0] < 30:
            return cached[1]
    candidates = []
    try:
        with os.scandir(base) as dirs:
            for entry in dirs:
                if not entry.is_dir(follow_symlinks=False) or entry.name.startswith('.'):
                    continue
                folder = Path(entry.path)
                media_dir = folder / 'media'
                if media_dir.is_dir() and (folder / 'manifest.json').is_file():
                    candidates.extend(_scan_media_dir(entry.name, media_dir))
    except OSError:
        return {'items': [], 'total': 0, 'accounts': []}
    candidates.sort(key=lambda r: r[0], reverse=True)
    total = len(candidates)
    top = candidates[:limit * 3]
    handles_needed = {r[1] for r in top}
    meta_by_handle = {}
    for handle in handles_needed:
        path_meta = {}
        try:
            doc = json.loads((base / handle / 'manifest.json').read_text(encoding='utf-8'))
            for post in doc.get('posts', []):
                pid = str(post.get('id') or '')
                sc = str(post.get('shortcode') or '')
                created = str(post.get('created_at') or '')
                text = ' '.join(str(post.get('text') or '').split())[:140]
                media_list = post.get('media', [])
                saved_video_keys = {k for m in media_list if m.get('kind') == 'video' and is_saved(m) and (k := media_asset_key(m))}
                best_video_path = {}
                for m in media_list:
                    if m.get('kind') == 'video' and is_saved(m) and (k := media_asset_key(m)):
                        sz = int(m.get('bytes') or 0)
                        if k not in best_video_path or sz > best_video_path[k][0]:
                            best_video_path[k] = (sz, m['path'])
                cover_by_key = {}
                for m in media_list:
                    if m.get('kind') == 'image' and is_saved(m) and is_cover(m) and (k := media_asset_key(m)):
                        cover_by_key.setdefault(k, m['path'])
                for media in media_list:
                    mpath = media.get('path')
                    if isinstance(mpath, str) and mpath not in path_meta:
                        akey = media_asset_key(media)
                        cov = is_cover(media)
                        poster = cover_by_key.get(akey, '') if media.get('kind') == 'video' and akey else ''
                        redundant_cover = bool(cov and akey and akey in saved_video_keys)
                        redundant_variant = bool(media.get('kind') == 'video' and akey and best_video_path.get(akey, (0, ''))[1] not in {'', mpath})
                        sha_raw = media.get('sha256')
                        sha = sha_raw.lower() if isinstance(sha_raw, str) and len(sha_raw) == 64 else ''
                        path_meta[mpath] = (pid, sc, created, text, str(media.get('source') or 'wayback'), cov, akey, poster, redundant_cover or redundant_variant, sha)
        except (OSError, ValueError, TypeError):
            pass
        meta_by_handle[handle] = path_meta
    items, counts, seen_videos, seen_shas = [], {}, set(), set()
    for mtime_ns, handle, rel_path, is_vid, size in top:
        pid, sc, created, text, source, cov, akey, poster, redundant, sha = meta_by_handle.get(handle, {}).get(
            rel_path, ('', '', '', '', 'wayback', False, '', '', False, ''))
        if redundant:
            continue
        if is_vid and akey:
            if akey in seen_videos:
                continue
            seen_videos.add(akey)
        if sha and size > 0:
            skey = (sha, size)
            if skey in seen_shas:
                continue
            seen_shas.add(skey)
        saved_iso = datetime.fromtimestamp(mtime_ns / 1e9, timezone.utc).isoformat().replace('+00:00', 'Z')
        items.append({
            'handle': handle,
            'path': rel_path,
            'kind': 'video' if is_vid else 'image',
            'is_cover': cov,
            'asset_key': akey,
            'poster_path': poster,
            'post_id': pid,
            'shortcode': sc,
            'created_at': created or saved_iso,
            'saved_at': saved_iso,
            'text': text,
            'bytes': size,
            'sha256': sha,
            'source': source,
            'reused': False,
        })
        counts[handle] = counts.get(handle, 0) + 1
        if len(items) >= limit:
            break
    result = {'items': items, 'total': total, 'accounts': [{'handle': h, 'count': c} for h, c in counts.items()]}
    with _lock:
        _saved_cache[cache_key] = (now_mono, result)
        while len(_saved_cache) > 8:
            _saved_cache.pop(next(iter(_saved_cache)))
    return result
