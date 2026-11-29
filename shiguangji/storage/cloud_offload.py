"""Verified local space release after cloud bundle read-back confirmation.

Local media/raw files and synced backup objects are removed only after the
mounted cloud bundle is verified to exist, match the recorded receipt and
contain every expected object entry. Collection SQLite databases, manifests,
summaries and cloud-read pointers stay on local disk so browsing, search and
incremental continuation keep working without re-downloading offloaded media.
"""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import re
import shutil
import zipfile

from shiguangji.core.atomic_io import atomic_write_text, read_json
from shiguangji.platforms.platform_accounts import collection_key
from shiguangji.storage.collection_lock import CollectionBusy, collection_is_busy, collection_lock
from shiguangji.storage import compressed_files as stored

LEDGER_NAME = '.cloud-offloaded.json'


def _safe_rel(value):
    if not isinstance(value, str) or not value or '\\' in value or ':' in value:
        return ''
    parts = PurePosixPath(value).parts
    if PurePosixPath(value).is_absolute() or any(p in {'', '.', '..'} for p in parts):
        return ''
    return value


def read_ledger(folder):
    data = read_json(Path(folder) / LEDGER_NAME)
    files = data.get('files') if data.get('schema') == 1 else None
    return files if isinstance(files, dict) else {}


def offloaded_entry(folder, relative):
    rel = _safe_rel(relative)
    if not rel:
        return None
    entry = read_ledger(folder).get(rel)
    if not isinstance(entry, dict):
        return None
    sha, size = entry.get('sha256', ''), entry.get('bytes', 0)
    bundle = _safe_rel(entry.get('bundle', ''))
    if (not isinstance(sha, str) or not re.fullmatch(r'[a-f0-9]{64}', sha)
            or type(size) is not int or size <= 0
            or not bundle.startswith('恢复包/') or not bundle.endswith('.zip')):
        return None
    return entry


def cloud_offloaded_valid(folder, item):
    """True when an absent local media file has a verified cloud-bundle record."""
    if item.get('status') != 'saved' or not item.get('path'):
        return False
    rel = _safe_rel(item['path'])
    if not rel.startswith('media/'):
        return False
    entry = offloaded_entry(folder, rel)
    if not entry:
        return False
    if item.get('sha256') and item['sha256'] != entry['sha256']:
        return False
    if item.get('bytes') and item['bytes'] != entry['bytes']:
        return False
    return True


def verify_bundle_contains_snapshot(destination, library_id, destination_id, receipt, snapshot):
    from shiguangji.storage.cloud_backup import check_mount, verify_destination
    destination = Path(destination)
    check_mount(destination)
    verify_destination(destination, library_id, destination_id)
    bundle_rel = _safe_rel(receipt.get('bundle', ''))
    if not bundle_rel.startswith('恢复包/') or not bundle_rel.endswith('.zip'):
        raise ValueError('恢复包路径无效，未清理本地文件。')
    bundle_path = (destination / bundle_rel).resolve()
    if bundle_path.is_symlink() or not bundle_path.is_relative_to(destination.resolve()) or not bundle_path.is_file():
        raise ValueError('网盘恢复包不存在，未清理本地文件。')
    expected_bundle_bytes = receipt.get('bytes')
    if type(expected_bundle_bytes) is not int or expected_bundle_bytes <= 0 or bundle_path.stat().st_size != expected_bundle_bytes:
        raise ValueError('网盘恢复包大小与校验记录不一致，未清理本地文件。')
    pointer = read_json(destination / (snapshot['handle'] + '.bundle.json'))
    if pointer.get('revision') != receipt.get('revision') or pointer.get('sha256') != receipt.get('sha256'):
        raise ValueError('网盘恢复包索引不一致，未清理本地文件。')
    with zipfile.ZipFile(bundle_path) as archive:
        members = {info.filename: info.file_size for info in archive.infolist() if not info.is_dir()}
    if snapshot.get('metadata') not in members:
        raise ValueError('网盘恢复包缺少数据库快照，未清理本地文件。')
    for record in snapshot.get('files', {}).values():
        sha = record.get('sha256', '')
        size = (record.get('fingerprint') or [0])[0]
        member = f'objects/{sha[:2]}/{sha}'
        if members.get(member) != size:
            raise ValueError('网盘恢复包缺少部分媒体对象，未清理本地文件。')


def _prune_empty_dirs(root):
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        return
    for folder in sorted((p for p in root.rglob('*') if p.is_dir() and not p.is_symlink()),
                         key=lambda p: len(p.parts), reverse=True):
        try:
            folder.rmdir()
        except OSError:
            continue


def offload_collection(base, handle, destination, library_id, destination_id, receipt, snapshot):
    base, destination = Path(base).resolve(), Path(destination)
    handle = collection_key(handle)
    folder = base / handle
    if not (folder / 'manifest.json').is_file() or collection_is_busy(folder):
        return {'files_removed': 0, 'bytes_freed': 0, 'skipped': True}
    try:
        with collection_lock(folder):
            manifest = read_json(folder / 'manifest.json')
            if not manifest or manifest.get('status') == 'running':
                return {'files_removed': 0, 'bytes_freed': 0, 'skipped': True}
            verify_bundle_contains_snapshot(destination, library_id, destination_id, receipt, snapshot)
            ledger = dict(read_ledger(folder))
            prefix = handle + '/'
            verified_local = {}
            for full_rel, record in snapshot.get('files', {}).items():
                if not full_rel.startswith(prefix):
                    continue
                rel = _safe_rel(full_rel[len(prefix):])
                if not rel or not (rel.startswith('media/') or rel.startswith('raw/')):
                    continue
                sha = record['sha256']
                size = int(record['fingerprint'][0])
                verified_local[rel] = (sha, size)
                ledger[rel] = {
                    'sha256': sha,
                    'bytes': size,
                    'bundle': receipt['bundle'],
                    'bundle_bytes': receipt['bytes'],
                    'destination': str(destination),
                    'library_id': library_id,
                    'destination_id': destination_id,
                }
            atomic_write_text(folder / LEDGER_NAME, json.dumps({'schema': 1, 'files': ledger}, ensure_ascii=False))
            removed = freed = 0
            for rel, (sha, expected_size) in verified_local.items():
                logical = folder / rel
                if logical.is_symlink() or not logical.resolve().is_relative_to(folder.resolve()):
                    continue
                if rel.startswith('raw/'):
                    candidates = [logical, stored.packed_path(logical)]
                    if not stored.exists(logical) or not stored.matches(logical, sha):
                        continue
                    for phys in candidates:
                        if phys.is_file() and not phys.is_symlink():
                            size = phys.stat().st_size
                            phys.unlink()
                            removed += 1
                            freed += size
                elif logical.is_file():
                    if logical.stat().st_size != expected_size or stored.digest_stored(logical) != sha:
                        continue
                    size = logical.stat().st_size
                    logical.unlink()
                    removed += 1
                    freed += size
            hls_cache = folder / '.hls-cache'
            if hls_cache.is_dir() and not hls_cache.is_symlink() and hls_cache.resolve().is_relative_to(folder.resolve()):
                cache_bytes = sum(p.stat().st_size for p in hls_cache.rglob('*') if p.is_file() and not p.is_symlink())
                shutil.rmtree(hls_cache, ignore_errors=True)
                freed += cache_bytes
            export_zip = base / f'{handle}-合集.zip'
            sidecar = export_zip.with_suffix('.zip.json')
            if export_zip.is_file() and not export_zip.is_symlink():
                freed += export_zip.stat().st_size
                export_zip.unlink(missing_ok=True)
                removed += 1
            sidecar.unlink(missing_ok=True)
            _prune_empty_dirs(folder / 'media')
            _prune_empty_dirs(folder / 'raw')
            return {'files_removed': removed, 'bytes_freed': freed, 'skipped': False}
    except CollectionBusy:
        return {'files_removed': 0, 'bytes_freed': 0, 'skipped': True}


def offload_synced_library(base, destination, library_id, control, *, pulse=None):
    from shiguangji.storage.cloud_backup import backup_root, checked_snapshot, destination_binding, verify_destination
    base = Path(base).resolve()
    destination = Path(destination)
    control = Path(control)
    bkp_root = backup_root(base)
    bindings, _, key = destination_binding(control, destination)
    destination_id = bindings.get(key, {}).get('destination_id', '')
    verify_destination(destination, library_id, destination_id)
    receipts = read_json(control / 'receipts.json')
    protected_hashes = set()
    protected_zips = set()
    synced = []
    for index in sorted(bkp_root.glob('*.json')):
        try:
            snapshot, _, revision = checked_snapshot(index)
        except Exception:
            continue
        receipt = receipts.get(index.stem, {})
        if (isinstance(receipt, dict) and receipt.get('format') == 'collection_zip'
                and receipt.get('revision') == revision and receipt.get('destination') == str(destination)):
            synced.append((index.stem, receipt, snapshot))
        else:
            protected_zips.add(snapshot.get('metadata', ''))
            protected_hashes.update(r.get('sha256', '') for r in snapshot.get('files', {}).values())
    collections_cleaned = files_removed = bytes_freed = skipped = 0
    verified_handles = set()
    for idx, (handle, receipt, snapshot) in enumerate(synced, 1):
        if pulse:
            pulse(message=f'正在校验网盘恢复包并释放本地空间 ({idx}/{len(synced)}) · @{handle}', force=True)
        try:
            res = offload_collection(base, handle, destination, library_id, destination_id, receipt, snapshot)
        except (OSError, ValueError, zipfile.BadZipFile):
            skipped += 1
            protected_zips.add(snapshot.get('metadata', ''))
            protected_hashes.update(r.get('sha256', '') for r in snapshot.get('files', {}).values())
            continue
        if res['skipped']:
            skipped += 1
            protected_zips.add(snapshot.get('metadata', ''))
            protected_hashes.update(r.get('sha256', '') for r in snapshot.get('files', {}).values())
            continue
        verified_handles.add(handle)
        if res['files_removed'] or res['bytes_freed']:
            collections_cleaned += 1
        files_removed += res['files_removed']
        bytes_freed += res['bytes_freed']
    backup_removed = backup_freed = 0
    if verified_handles:
        for zip_path in sorted(bkp_root.glob('*.zip')):
            if zip_path.name in protected_zips or zip_path.is_symlink():
                continue
            owner = zip_path.name.rsplit('-', 1)[0]
            if owner in verified_handles:
                try:
                    sz = zip_path.stat().st_size
                    zip_path.unlink()
                    backup_removed += 1
                    backup_freed += sz
                except OSError:
                    pass
        objects_dir = bkp_root / 'objects'
        if objects_dir.is_dir() and not objects_dir.is_symlink():
            for obj in sorted(objects_dir.rglob('*')):
                if not obj.is_file() or obj.is_symlink() or obj.suffix in {'.part', '.tmp'}:
                    continue
                sha = obj.name[:-3] if obj.name.endswith('.gz') else obj.name
                if sha in protected_hashes:
                    continue
                try:
                    sz = obj.stat().st_size
                    obj.unlink()
                    backup_removed += 1
                    backup_freed += sz
                except OSError:
                    pass
            _prune_empty_dirs(objects_dir)
    return {
        'collections_verified': len(verified_handles),
        'collections_cleaned': collections_cleaned,
        'files_removed': files_removed,
        'bytes_freed': bytes_freed,
        'backup_files_removed': backup_removed,
        'backup_bytes_freed': backup_freed,
        'total_bytes_freed': bytes_freed + backup_freed,
        'skipped': skipped,
    }
