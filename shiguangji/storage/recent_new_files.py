"""Cross-account journal of recently saved media files across runs and queues."""
from __future__ import annotations

import json
from pathlib import Path
import threading
from shiguangji.core.atomic_io import atomic_write_text
from shiguangji.core.stored_text import file_stamp

JOURNAL_NAME = '.recent-new-files.json'
MAX_RECENT_ITEMS = 500
_lock = threading.RLock()
_cache = {}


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
        'post_id': str(item.get('post_id') or ''),
        'shortcode': str(item.get('shortcode') or ''),
        'created_at': str(item.get('created_at') or ''),
        'text': str(item.get('text') or '')[:140],
        'bytes': int(item['bytes']) if isinstance(item.get('bytes'), int) and item['bytes'] > 0 else 0,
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


def _merged_existing(base, *, live_handle='', live_items=()):
    base = Path(base)
    live = [c for it in (live_items or ()) if (c := _clean_item(live_handle, it))] if live_handle else []
    stored = _read_journal(base)
    if not live and not stored:
        return []
    exists_cache = {}
    merged, seen = [], set()
    for entry in live + stored:
        handle = entry['handle']
        if handle not in exists_cache:
            exists_cache[handle] = (base / handle / 'manifest.json').is_file()
        if not exists_cache[handle]:
            continue
        dedupe_key = (handle, entry['path'])
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        merged.append(entry)
    return merged


def recent_new_files_count(base, *, live_handle='', live_items=()):
    return len(_merged_existing(base, live_handle=live_handle, live_items=live_items))


def read_recent_new_files(base, *, live_handle='', live_items=(), limit=300):
    merged = _merged_existing(base, live_handle=live_handle, live_items=live_items)
    counts = {}
    for entry in merged:
        counts[entry['handle']] = counts.get(entry['handle'], 0) + 1
    accounts = [{'handle': h, 'count': c} for h, c in counts.items()]
    return {'items': merged[:max(1, min(MAX_RECENT_ITEMS, int(limit)))], 'total': len(merged), 'accounts': accounts}
