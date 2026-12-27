"""Library-wide media aggregation, persistent disk index, SHA-256 deduplication, and ZIP export."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import zipfile

from shiguangji.core.atomic_io import atomic_write_text
from shiguangji.core.stored_text import file_stamp
from shiguangji.media.media_inventory import is_cover, is_saved, media_asset_key
from shiguangji.platforms.extractor import image_stem
from shiguangji.platforms.platform_accounts import account_info, collection_key

DISK_INDEX_NAME = '.media-hub-index.json'
DISK_INDEX_SCHEMA = 2
_VIDEO_EXTS = {'.mp4', '.webm', '.mov'}
_CACHE_LOCK = threading.RLock()
_COLLECTION_CACHE: dict[str, tuple[tuple[int, int], dict, list[dict]]] = {}
_DISK_LOADED: set[str] = set()
_SNAPSHOT_CACHE: dict[str, dict] = {}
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


def _attach_blob(item: dict) -> dict:
    if '_blob' not in item:
        display_name = item.get('display_username') or item.get('handle') or ''
        item['_blob'] = f"@{display_name} {display_name} {item.get('handle', '')} {item.get('post_id', '')} {item.get('shortcode', '')} {item.get('text', '')}".lower()
    return item


def _strip_blob(item: dict) -> dict:
    return {k: v for k, v in item.items() if k != '_blob'}


def _load_disk_index_once(base: Path):
    base_key = str(base)
    with _CACHE_LOCK:
        if base_key in _DISK_LOADED:
            return
        _DISK_LOADED.add(base_key)
    index_path = base / DISK_INDEX_NAME
    try:
        raw = json.loads(index_path.read_text(encoding='utf-8'))
        if not isinstance(raw, dict) or raw.get('schema') != DISK_INDEX_SCHEMA:
            return
        collections = raw.get('collections')
        if not isinstance(collections, dict):
            return
    except (OSError, ValueError, TypeError):
        return
    loaded = {}
    for folder_name, entry in collections.items():
        if not isinstance(folder_name, str) or not isinstance(entry, dict):
            continue
        stamp_raw = entry.get('stamp')
        summary = entry.get('summary')
        items = entry.get('items')
        if (isinstance(stamp_raw, list) and len(stamp_raw) == 2
                and isinstance(stamp_raw[0], int) and isinstance(stamp_raw[1], int)
                and isinstance(summary, dict) and isinstance(items, list)):
            manifest_key = str(base / folder_name / 'manifest.json')
            loaded[manifest_key] = ((stamp_raw[0], stamp_raw[1]), summary, [_attach_blob(dict(it)) for it in items if isinstance(it, dict)])
    if loaded:
        with _CACHE_LOCK:
            for k, v in loaded.items():
                _COLLECTION_CACHE.setdefault(k, v)


def _save_disk_index(base: Path, active_folders: list[tuple[str, str]]):
    collections = {}
    with _CACHE_LOCK:
        for folder_name, manifest_key in active_folders:
            cached = _COLLECTION_CACHE.get(manifest_key)
            if cached is None:
                continue
            stamp, summary, items = cached
            collections[folder_name] = {
                'stamp': [stamp[0], stamp[1]],
                'summary': summary,
                'items': [_strip_blob(it) for it in items],
            }
    try:
        payload = json.dumps({'schema': DISK_INDEX_SCHEMA, 'collections': collections}, ensure_ascii=False, separators=(',', ':'))
        atomic_write_text(base / DISK_INDEX_NAME, payload, sync=False)
    except OSError:
        pass


def _parse_collection_media(folder: Path, stamp: tuple[int, int]) -> tuple[dict, list[dict]]:
    manifest_path = folder / 'manifest.json'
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
            ext = Path(mpath).suffix.lower()
            kind = 'video' if (m.get('kind') == 'video' and ext in _VIDEO_EXTS) else 'image'
            akey = media_asset_key(m)
            cov = is_cover(m)
            if cov and akey and akey in saved_video_keys:
                continue
            if kind == 'video' and akey and best_video_path.get(akey, (0, ''))[1] not in {'', mpath}:
                continue
            seen_paths.add(mpath)
            sz = int(m.get('bytes') or 0) if isinstance(m.get('bytes'), int) and m.get('bytes') > 0 else 0
            raw_source = str(m.get('source') or 'wayback')
            poster = cover_by_key.get(akey, '') if kind == 'video' and akey else ''
            stem = ''
            if kind == 'image' and not cov:
                cand_stem = image_stem(str(m.get('key') or ''))
                if cand_stem.startswith(('pbs.twimg.com/media/', 'p.twimg.com/media/')):
                    stem = cand_stem
            entry = {
                'handle': handle,
                'display_username': display_name,
                'platform': platform,
                'path': mpath,
                'kind': kind,
                'is_cover': cov,
                'asset_key': akey,
                'image_stem': stem,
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
    return summary, items


def _merge_group(group: list[dict], *, prefer_largest: bool = False) -> dict:
    if len(group) == 1:
        it = group[0]
        return {**it, 'duplicate_count': int(it.get('duplicate_count') or 1), 'duplicate_handles': list(it.get('duplicate_handles') or [])}
    best = max(
        group,
        key=lambda it: (
            1 if it['kind'] == 'video' else 0,
            it['bytes'] if prefer_largest else 0,
            1 if it['text'] else 0,
            1 if it['poster_path'] else 0,
            it['created_at'],
            it['handle'],
            it['path'],
        ),
    )
    total_dups = sum(int(it.get('duplicate_count') or 1) for it in group)
    handles = set()
    for it in group:
        if it['handle'] != best['handle']:
            handles.add(it['handle'])
        for oh in it.get('duplicate_handles') or ():
            if oh != best['handle']:
                handles.add(oh)
    poster = best['poster_path']
    if best['kind'] == 'video' and not poster:
        for it in group:
            if it['handle'] == best['handle'] and it.get('is_cover') and it.get('path'):
                poster = it['path']
                break
    return {**best, 'poster_path': poster, 'duplicate_count': total_dups, 'duplicate_handles': sorted(handles)[:5]}


def _dedupe_items(items: list[dict]) -> list[dict]:
    """3-stage exact identity deduplication: (sha256, bytes) -> video/cover asset_key -> photo image_stem."""
    # Stage 1: Exact file content hash (sha256 + bytes).
    sha_groups: dict[tuple[str, int], list[dict]] = {}
    stage1: list[dict] = []
    for item in items:
        sha = item['sha256']
        if sha and item['bytes'] > 0:
            sha_groups.setdefault((sha, item['bytes']), []).append(item)
        else:
            stage1.append({**item, 'duplicate_count': 1, 'duplicate_handles': []})
    for grp in sha_groups.values():
        stage1.append(_merge_group(grp, prefer_largest=False))

    # Stage 2: Exact video/cover asset_key (folds cross-account orphan covers onto videos & keeps highest-bitrate video).
    asset_groups: dict[str, list[dict]] = {}
    stage2: list[dict] = []
    for item in stage1:
        akey = item.get('asset_key') or ''
        if akey:
            asset_groups.setdefault(akey, []).append(item)
        else:
            stage2.append(item)
    for grp in asset_groups.values():
        has_video = any(it['kind'] == 'video' for it in grp)
        if has_video:
            videos = [it for it in grp if it['kind'] == 'video']
            merged = _merge_group(videos, prefer_largest=True)
            if not merged['poster_path']:
                for it in grp:
                    if it['handle'] == merged['handle'] and it.get('is_cover') and it.get('path'):
                        merged['poster_path'] = it['path']
                        break
            stage2.append(merged)
        else:
            stage2.append(_merge_group(grp, prefer_largest=True))

    # Stage 3: Exact Twitter photo image_stem (keeps highest-resolution copy when same photo saved at different sizes).
    stem_groups: dict[str, list[dict]] = {}
    result: list[dict] = []
    for item in stage2:
        stem = item.get('image_stem') or ''
        if stem and item['kind'] == 'image' and not item.get('is_cover'):
            stem_groups.setdefault(stem, []).append(item)
        else:
            result.append(item)
    for grp in stem_groups.values():
        result.append(_merge_group(grp, prefer_largest=True))
    return result


_FAST_TTL_SECONDS = 2.0


def invalidate_media_hub(base=None) -> None:
    """Drop in-memory assembled snapshot so the next query immediately re-checks changed manifests."""
    with _CACHE_LOCK:
        if base is None:
            _SNAPSHOT_CACHE.clear()
        else:
            _SNAPSHOT_CACHE.pop(str(Path(base)), None)


def _get_library_snapshot(base: Path) -> dict:
    """Return cached assembled library snapshot (accounts, items, global summary, pre-deduped default order)."""
    _load_disk_index_once(base)
    base_key = str(base)
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        snap = _SNAPSHOT_CACHE.get(base_key)
        if snap is not None and (now_mono - snap.get('checked_at', 0.0)) < _FAST_TTL_SECONDS:
            return snap
    active_entries: list[tuple[str, Path, str, tuple[int, int]]] = []
    try:
        with os.scandir(base) as entries:
            for e in entries:
                if not e.is_dir(follow_symlinks=False) or e.name.startswith('.'):
                    continue
                folder = Path(e.path)
                manifest_path = folder / 'manifest.json'
                try:
                    st = manifest_path.stat()
                except OSError:
                    continue
                active_entries.append((e.name, folder, str(manifest_path), (st.st_size, st.st_mtime_ns)))
    except OSError:
        return {
            'fingerprint': (),
            'accounts': [],
            'all_items': [],
            'default_deduped_newest': [],
            'summary': {
                'collections': 0, 'total_media': 0, 'unique_media': 0, 'duplicate_items': 0,
                'images': 0, 'videos': 0, 'total_bytes': 0, 'missing_total': 0,
                'sources': {'wayback': 0, 'live_cdn': 0, 'common_crawl': 0, 'hls': 0, 'other': 0},
            },
        }

    active_entries.sort(key=lambda row: row[0])
    fingerprint = tuple((name, stamp) for name, _, _, stamp in active_entries)
    with _CACHE_LOCK:
        snap = _SNAPSHOT_CACHE.get(base_key)
        if snap is not None and snap['fingerprint'] == fingerprint:
            snap['checked_at'] = now_mono
            return snap

    dirty: list[tuple[str, Path, str, tuple[int, int]]] = []
    active_keys = set()
    with _CACHE_LOCK:
        for row in active_entries:
            _, _, mkey, stamp = row
            active_keys.add(mkey)
            cached = _COLLECTION_CACHE.get(mkey)
            if cached is None or cached[0] != stamp:
                dirty.append(row)

    disk_dirty = bool(dirty)
    if dirty:
        def _load_one(row):
            _, folder, mkey, stamp = row
            try:
                summary, items = _parse_collection_media(folder, stamp)
                return mkey, (stamp, summary, items)
            except (OSError, ValueError, TypeError, KeyError):
                return mkey, None

        if len(dirty) >= 4:
            with ThreadPoolExecutor(max_workers=min(8, len(dirty))) as pool:
                parsed = list(pool.map(_load_one, dirty))
        else:
            parsed = [_load_one(r) for r in dirty]
        with _CACHE_LOCK:
            for mkey, value in parsed:
                if value is not None:
                    _COLLECTION_CACHE[mkey] = value
            while len(_COLLECTION_CACHE) > 1024:
                _COLLECTION_CACHE.pop(next(iter(_COLLECTION_CACHE)))

    accounts: list[dict] = []
    all_items: list[dict] = []
    prefix = str(base)
    with _CACHE_LOCK:
        stale = [k for k in _COLLECTION_CACHE if k.startswith(prefix) and k not in active_keys]
        if stale:
            disk_dirty = True
            for k in stale:
                _COLLECTION_CACHE.pop(k, None)
        for _, _, mkey, _ in active_entries:
            cached = _COLLECTION_CACHE.get(mkey)
            if cached is not None:
                accounts.append(cached[1])
                all_items.extend(cached[2])

    if disk_dirty or not (base / DISK_INDEX_NAME).is_file():
        _save_disk_index(base, [(name, mkey) for name, _, mkey, _ in active_entries])

    accounts.sort(key=lambda a: (a['media'], a['bytes'], a['handle'].lower()), reverse=True)
    source_counts = {'wayback': 0, 'live_cdn': 0, 'common_crawl': 0, 'hls': 0, 'other': 0}
    total_images = total_videos = total_bytes = 0
    for it in all_items:
        source_counts[it['source_group']] = source_counts.get(it['source_group'], 0) + 1
        total_bytes += it['bytes']
        if it['kind'] == 'video':
            total_videos += 1
        else:
            total_images += 1
    default_deduped = _dedupe_items(all_items)
    default_deduped.sort(key=lambda it: (it['created_at'], it['post_id'], it['handle'].lower(), it['path']), reverse=True)
    unique_total = len(default_deduped)
    missing_total = sum(a['missing'] for a in accounts)
    snap = {
        'fingerprint': fingerprint,
        'checked_at': now_mono,
        'accounts': accounts,
        'all_items': all_items,
        'default_deduped_newest': default_deduped,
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
    }
    with _CACHE_LOCK:
        _SNAPSHOT_CACHE[base_key] = snap
        while len(_SNAPSHOT_CACHE) > 8:
            _SNAPSHOT_CACHE.pop(next(iter(_SNAPSHOT_CACHE)))
    return snap


def warm_media_hub(base) -> None:
    """Pre-warm the Media Hub index in background so first UI open is instantaneous."""
    try:
        _get_library_snapshot(Path(base))
    except Exception:
        pass


def _filter_and_sort(snap: dict, params: dict) -> list[dict]:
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

    # O(1) fast path for default view & pagination (no filters, dedupe on, newest_post).
    if not tokens and kind == 'all' and account_low in {'', 'all'} and source == 'all' and dedupe:
        base_list = snap['default_deduped_newest']
        if sort_by == 'newest_post':
            return base_list
        filtered = list(base_list)
    else:
        filtered = []
        for item in snap['all_items']:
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
    snap = _get_library_snapshot(Path(base))
    filtered = _filter_and_sort(snap, params)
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
        'summary': snap['summary'],
        'accounts': snap['accounts'],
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
    snap = _get_library_snapshot(base)
    filtered = _filter_and_sort(snap, params or {})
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
