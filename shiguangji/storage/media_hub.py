"""Library-wide media aggregation, cross-account deduplication, search, and ZIP export."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import zipfile

from shiguangji.core.stored_text import file_stamp
from shiguangji.media.media_inventory import is_cover, is_saved, media_asset_key
from shiguangji.platforms.platform_accounts import account_info, collection_key

_CACHE_LOCK = threading.RLock()
_COLLECTION_CACHE: dict[str, tuple[tuple[int, int], dict, list[dict]]] = {}
_VALID_KINDS = {'all', 'image', 'video'}
_VALID_SOURCES = {'all', 'wayback', 'live_cdn', 'common_crawl', 'hls', 'other'}
_VALID_SORTS = {'newest_post', 'oldest_post', 'largest', 'account'}
_HEX_CHARS = set('0123456789abcdefABCDEF')


def _valid_media_path(path) -> bool:
    return (isinstance(path, str) and path.startswith('media/') and '\\' not in path
            and all(part not in {'', '.', '..'} for part in path.split('/')))


def _source_group(raw_source: str) -> str:
    src = (raw_source or '').strip().lower()
    if not src or src in {'wayback', 'archive'} or src.startswith('wayback'):
        return 'wayback'
    if 'hls' in src or 'm3u8' in src or 'segment' in src:
        return 'hls'
    if 'common_crawl' in src or src in {'cc', 'commoncrawl'}:
        return 'common_crawl'
    if 'live' in src or 'cdn' in src or src == 'direct':
        return 'live_cdn'
    return 'other'


def _valid_sha256(value) -> str:
    if isinstance(value, str) and len(value) == 64 and all(ch in _HEX_CHARS for ch in value):
        return value.lower()
    return ''


def _extract_collection_media(folder: Path) -> tuple[dict, list[dict]]:
    manifest_path = folder / 'manifest.json'
    key = str(manifest_path)
    stamp = file_stamp(manifest_path)
    with _CACHE_LOCK:
        cached = _COLLECTION_CACHE.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1], cached[2]

    doc = json.loads(manifest_path.read_text(encoding='utf-8'))
    try:
        handle = collection_key(folder.name)
    except ValueError:
        handle = str(doc.get('username') or folder.name)
    info = account_info(handle)
    display_name = info['display_username']
    platform = info['platform']
    counts = doc.get('counts') if isinstance(doc.get('counts'), dict) else {}
    items: list[dict] = []
    seen_paths: set[str] = set()
    img_count = vid_count = total_bytes = computed_missing = 0

    for post in doc.get('posts') or ():
        if not isinstance(post, dict):
            continue
        pid = str(post.get('id') or '')
        sc = str(post.get('shortcode') or '')
        created = str(post.get('created_at') or '')
        text = ' '.join(str(post.get('text') or '').split())[:160]
        media_list = [m for m in (post.get('media') or ()) if isinstance(m, dict)]
        if not media_list:
            continue

        saved_video_keys: set[str] = set()
        best_video_path: dict[str, tuple[int, str]] = {}
        cover_by_key: dict[str, str] = {}
        for m in media_list:
            if not is_saved(m):
                computed_missing += 1
                continue
            mpath = m.get('path')
            if not _valid_media_path(mpath):
                continue
            akey = media_asset_key(m)
            if m.get('kind') == 'video' and akey:
                saved_video_keys.add(akey)
                sz = int(m.get('bytes') or 0)
                if akey not in best_video_path or sz > best_video_path[akey][0]:
                    best_video_path[akey] = (sz, mpath)
            elif m.get('kind') != 'video' and is_cover(m) and akey:
                cover_by_key.setdefault(akey, mpath)

        for m in media_list:
            if not is_saved(m):
                continue
            mpath = m.get('path')
            if not _valid_media_path(mpath) or mpath in seen_paths:
                continue
            kind = 'video' if m.get('kind') == 'video' else 'image'
            akey = media_asset_key(m)
            cov = is_cover(m)
            # Fold paired video covers into poster_path and keep only highest-bitrate variant.
            if cov and akey and akey in saved_video_keys:
                continue
            if kind == 'video' and akey and best_video_path.get(akey, (0, ''))[1] not in {'', mpath}:
                continue
            seen_paths.add(mpath)
            sz = int(m.get('bytes') or 0) if isinstance(m.get('bytes'), int) and m.get('bytes') > 0 else 0
            raw_source = str(m.get('source') or 'wayback')
            poster = cover_by_key.get(akey, '') if kind == 'video' and akey else ''
            entry = {
                'handle': handle,
                'display_username': display_name,
                'platform': platform,
                'path': mpath,
                'kind': kind,
                'is_cover': cov,
                'poster_path': poster,
                'bytes': sz,
                'sha256': _valid_sha256(m.get('sha256')),
                'source': raw_source,
                'source_group': _source_group(raw_source),
                'post_id': pid,
                'shortcode': sc,
                'created_at': created,
                'text': text,
                '_blob': f'@{display_name} {display_name} {handle} {pid} {sc} {text}'.lower(),
            }
            items.append(entry)
            total_bytes += sz
            if kind == 'video':
                vid_count += 1
            else:
                img_count += 1

    missing = int(counts.get('missing_media')) if isinstance(counts.get('missing_media'), int) else computed_missing
    summary = {
        'handle': handle,
        'display_username': display_name,
        'platform': platform,
        'media': len(items),
        'images': img_count,
        'videos': vid_count,
        'bytes': total_bytes,
        'missing': max(0, missing),
    }
    with _CACHE_LOCK:
        _COLLECTION_CACHE[key] = (stamp, summary, items)
        while len(_COLLECTION_CACHE) > 512:
            _COLLECTION_CACHE.pop(next(iter(_COLLECTION_CACHE)))
    return summary, items


def _scan_library(base: Path) -> tuple[list[dict], list[dict]]:
    accounts: list[dict] = []
    all_items: list[dict] = []
    active_keys: set[str] = set()
    try:
        with os.scandir(base) as entries:
            folders = [Path(e.path) for e in entries if e.is_dir(follow_symlinks=False) and not e.name.startswith('.')]
    except OSError:
        return [], []
    for folder in folders:
        manifest_path = folder / 'manifest.json'
        if not manifest_path.is_file():
            continue
        active_keys.add(str(manifest_path))
        try:
            acct, items = _extract_collection_media(folder)
        except (OSError, ValueError, TypeError, KeyError):
            continue
        accounts.append(acct)
        all_items.extend(items)
    # Prune deleted collections from the cache.
    prefix = str(base)
    with _CACHE_LOCK:
        stale = [k for k in _COLLECTION_CACHE if k.startswith(prefix) and k not in active_keys]
        for k in stale:
            _COLLECTION_CACHE.pop(k, None)
    accounts.sort(key=lambda a: (a['media'], a['bytes'], a['handle'].lower()), reverse=True)
    return accounts, all_items


def _dedupe_items(items: list[dict]) -> list[dict]:
    """Collapse exact cross-account SHA-256 duplicates, preserving duplicate count & handles."""
    groups: dict[tuple[str, int], list[dict]] = {}
    passthrough: list[dict] = []
    for item in items:
        sha = item['sha256']
        if sha and item['bytes'] > 0:
            groups.setdefault((sha, item['bytes']), []).append(item)
        else:
            passthrough.append({**item, 'duplicate_count': 1, 'duplicate_handles': []})

    result = list(passthrough)
    for group in groups.values():
        if len(group) == 1:
            result.append({**group[0], 'duplicate_count': 1, 'duplicate_handles': []})
            continue
        # Prefer entries with descriptive text, poster, and newest timestamp.
        best = max(
            group,
            key=lambda it: (1 if it['text'] else 0, 1 if it['poster_path'] else 0, it['created_at'], it['handle'], it['path']),
        )
        other_handles = sorted({it['handle'] for it in group if it['handle'] != best['handle']})[:5]
        result.append({**best, 'duplicate_count': len(group), 'duplicate_handles': other_handles})
    return result


def _filter_and_sort(all_items: list[dict], params: dict) -> list[dict]:
    q = str(params.get('q') or '').strip().lower()
    tokens = [t for t in q.split() if t]
    kind = str(params.get('kind') or 'all').strip().lower()
    if kind not in _VALID_KINDS:
        kind = 'all'
    account = str(params.get('account') or 'all').strip()
    account_low = account.lower()
    source = str(params.get('source') or 'all').strip().lower()
    if source not in _VALID_SOURCES:
        source = 'all'
    dedupe_raw = str(params.get('dedupe', '1')).strip().lower()
    dedupe = dedupe_raw not in {'0', 'false', 'no', 'off'}
    sort_by = str(params.get('sort') or 'newest_post').strip().lower()
    if sort_by not in _VALID_SORTS:
        sort_by = 'newest_post'

    filtered = []
    for item in all_items:
        if kind != 'all' and item['kind'] != kind:
            continue
        if account_low not in {'', 'all'} and item['handle'].lower() != account_low:
            continue
        if source != 'all' and item['source_group'] != source:
            continue
        if tokens and not all(tok in item['_blob'] for tok in tokens):
            continue
        filtered.append(item)

    if dedupe:
        filtered = _dedupe_items(filtered)
    else:
        filtered = [{**it, 'duplicate_count': 1, 'duplicate_handles': []} for it in filtered]

    if sort_by == 'largest':
        filtered.sort(key=lambda it: (it['bytes'], it['created_at'], it['post_id']), reverse=True)
    elif sort_by == 'oldest_post':
        filtered.sort(key=lambda it: (it['created_at'] or '9999', it['post_id'], it['handle'].lower(), it['path']))
    elif sort_by == 'account':
        filtered.sort(key=lambda it: (it['handle'].lower(), '' if not it['created_at'] else it['created_at']))
    else:
        filtered.sort(key=lambda it: (it['created_at'], it['post_id'], it['handle'].lower(), it['path']), reverse=True)
    return filtered


def _public_item(item: dict) -> dict:
    return {k: v for k, v in item.items() if k != '_blob'}


def query_media_hub(base, params: dict | None = None) -> dict:
    """Query all saved media across the entire local library with search, filters, and dedupe."""
    params = params or {}
    base = Path(base)
    accounts, all_items = _scan_library(base)

    # Global library summary stats (independent of active filters).
    source_counts = {'wayback': 0, 'live_cdn': 0, 'common_crawl': 0, 'hls': 0, 'other': 0}
    total_images = total_videos = total_bytes = 0
    unique_keys = set()
    no_sha_count = 0
    for it in all_items:
        source_counts[it['source_group']] = source_counts.get(it['source_group'], 0) + 1
        total_bytes += it['bytes']
        if it['kind'] == 'video':
            total_videos += 1
        else:
            total_images += 1
        if it['sha256'] and it['bytes'] > 0:
            unique_keys.add((it['sha256'], it['bytes']))
        else:
            no_sha_count += 1
    unique_total = len(unique_keys) + no_sha_count
    missing_total = sum(a['missing'] for a in accounts)

    filtered = _filter_and_sort(all_items, params)
    try:
        offset = max(0, int(params.get('offset') or 0))
    except (ValueError, TypeError):
        offset = 0
    try:
        limit = max(1, min(120, int(params.get('limit') or 60)))
    except (ValueError, TypeError):
        limit = 60
    page = [_public_item(it) for it in filtered[offset:offset + limit]]
    return {
        'items': page,
        'total': len(filtered),
        'offset': offset,
        'limit': limit,
        'has_more': offset + len(page) < len(filtered),
        'summary': {
            'collections': len(accounts),
            'total_media': len(all_items),
            'unique_media': unique_total,
            'duplicate_items': max(0, len(all_items) - unique_total),
            'images': total_images,
            'videos': total_videos,
            'total_bytes': total_bytes,
            'missing_total': missing_total,
            'sources': source_counts,
        },
        'accounts': accounts,
    }


def build_media_hub_zip(
    base,
    params: dict | None,
    *,
    collection_file_fn,
    open_media_fn,
    max_items: int = 500,
    max_bytes: int = 2 * 1024 * 1024 * 1024,
) -> tuple[Path | None, int, int]:
    """Pack filtered library media into a temporary ZIP_STORED archive. Caller deletes the temp file."""
    base = Path(base)
    _, all_items = _scan_library(base)
    filtered = _filter_and_sort(all_items, params or {})
    if not filtered:
        return None, 0, 0
    with tempfile.NamedTemporaryFile(prefix='sgj-hub-', suffix='.zip', delete=False) as tmp:
        tmp_path = Path(tmp.name)
    added = total_bytes = 0
    used_names: set[str] = set()
    try:
        with zipfile.ZipFile(tmp_path, 'w', compression=zipfile.ZIP_STORED) as archive:
            for item in filtered[:max_items]:
                hdl = item['handle']
                rel = item['path']
                arc_base = f'{hdl}/{Path(rel).name}'
                arc_name = arc_base
                suffix_n = 2
                p_arc = Path(arc_base)
                while arc_name in used_names:
                    arc_name = p_arc.with_name(f'{p_arc.stem}_{suffix_n}{p_arc.suffix}').as_posix()
                    suffix_n += 1
                disk_file = collection_file_fn(base, f'{hdl}/{rel}')
                if disk_file is not None and disk_file.is_file():
                    sz = disk_file.stat().st_size
                    if total_bytes + sz > max_bytes:
                        break
                    archive.write(disk_file, arc_name)
                    used_names.add(arc_name)
                    total_bytes += sz
                    added += 1
                else:
                    try:
                        with open_media_fn(base, hdl, rel) as (cached, record, _):
                            sz = int(record.get('bytes') or cached.stat().st_size)
                            if total_bytes + sz > max_bytes:
                                break
                            archive.write(cached, arc_name)
                            used_names.add(arc_name)
                            total_bytes += sz
                            added += 1
                    except (OSError, ValueError, KeyError):
                        continue
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    if not added:
        tmp_path.unlink(missing_ok=True)
        return None, 0, 0
    return tmp_path, added, total_bytes
