"""Verified local space release after cloud bundle read-back confirmation."""
from __future__ import annotations
import json
from pathlib import Path
import re
import shutil
import zipfile

from shiguangji.core.archive_urls import safe_rel as _safe_rel
from shiguangji.core.atomic_io import atomic_write_text, read_json
from shiguangji.platforms.platform_accounts import collection_key
from shiguangji.storage.collection_lock import CollectionBusy, collection_is_busy, collection_lock
from shiguangji.storage import compressed_files as stored

LEDGER_NAME = '.cloud-offloaded.json'


def read_ledger(folder):
    data = read_json(Path(folder) / LEDGER_NAME)
    files = data.get('files') if data.get('schema') == 1 else None
    return files if isinstance(files, dict) else {}


def offloaded_entry(folder, relative):
    rel = _safe_rel(relative)
    entry = read_ledger(folder).get(rel) if rel else None
    if not isinstance(entry, dict):
        return None
    sha, size, bundle = entry.get('sha256', ''), entry.get('bytes', 0), _safe_rel(entry.get('bundle', ''))
    if (isinstance(sha, str) and re.fullmatch(r'[a-f0-9]{64}', sha) and type(size) is int and size > 0
            and bundle.startswith('恢复包/') and bundle.endswith('.zip')):
        return entry
    return None


def cloud_offloaded_valid(folder, item):
    """True when an absent local media file has a verified cloud-bundle record."""
    rel = _safe_rel(item.get('path', '')) if item.get('status') == 'saved' else ''
    entry = offloaded_entry(folder, rel) if rel.startswith('media/') else None
    if not entry:
        return False
    return ((not item.get('sha256') or item['sha256'] == entry['sha256'])
            and (not item.get('bytes') or item['bytes'] == entry['bytes']))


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
    expected_bytes = receipt.get('bytes')
    if type(expected_bytes) is not int or expected_bytes <= 0 or bundle_path.stat().st_size != expected_bytes:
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
        if members.get(f'objects/{sha[:2]}/{sha}') != (record.get('fingerprint') or [0])[0]:
            raise ValueError('网盘恢复包缺少部分媒体对象，未清理本地文件。')


def _prune_empty_dirs(root):
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        return
    for folder in sorted((p for p in root.rglob('*') if p.is_dir() and not p.is_symlink()), key=lambda p: len(p.parts), reverse=True):
        try: folder.rmdir()
        except OSError: pass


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
            ledger, prefix, verified_local = dict(read_ledger(folder)), handle + '/', {}
            meta = {'bundle': receipt['bundle'], 'bundle_bytes': receipt['bytes'],
                    'destination': str(destination), 'library_id': library_id, 'destination_id': destination_id}
            for full_rel, record in snapshot.get('files', {}).items():
                rel = _safe_rel(full_rel[len(prefix):]) if full_rel.startswith(prefix) else ''
                if not rel.startswith(('media/', 'raw/')):
                    continue
                sha, size = record['sha256'], int(record['fingerprint'][0])
                verified_local[rel] = (sha, size)
                ledger[rel] = {'sha256': sha, 'bytes': size, **meta}
            atomic_write_text(folder / LEDGER_NAME, json.dumps({'schema': 1, 'files': ledger}, ensure_ascii=False))
            removed = freed = 0
            resolved_folder = folder.resolve()
            for rel, (sha, expected_size) in verified_local.items():
                logical = folder / rel
                if logical.is_symlink() or not logical.resolve().is_relative_to(resolved_folder):
                    continue
                if rel.startswith('raw/'):
                    if not stored.exists(logical) or not stored.matches(logical, sha):
                        continue
                    for phys in (logical, stored.packed_path(logical)):
                        if phys.is_file() and not phys.is_symlink():
                            freed += phys.stat().st_size; phys.unlink(); removed += 1
                elif logical.is_file() and logical.stat().st_size == expected_size and stored.digest_stored(logical) == sha:
                    freed += logical.stat().st_size; logical.unlink(); removed += 1
            hls_cache = folder / '.hls-cache'
            if hls_cache.is_dir() and not hls_cache.is_symlink() and hls_cache.resolve().is_relative_to(resolved_folder):
                freed += sum(p.stat().st_size for p in hls_cache.rglob('*') if p.is_file() and not p.is_symlink())
                shutil.rmtree(hls_cache, ignore_errors=True)
            export_zip = base / f'{handle}-合集.zip'
            if export_zip.is_file() and not export_zip.is_symlink():
                freed += export_zip.stat().st_size; export_zip.unlink(missing_ok=True); removed += 1
            export_zip.with_suffix('.zip.json').unlink(missing_ok=True)
            _prune_empty_dirs(folder / 'media'); _prune_empty_dirs(folder / 'raw')
            return {'files_removed': removed, 'bytes_freed': freed, 'skipped': False}
    except CollectionBusy:
        return {'files_removed': 0, 'bytes_freed': 0, 'skipped': True}


def offload_synced_library(base, destination, library_id, control, *, pulse=None):
    from shiguangji.storage.cloud_backup import backup_root, checked_snapshot, destination_binding, verify_destination
    base, destination, control = Path(base).resolve(), Path(destination), Path(control)
    bkp_root = backup_root(base)
    bindings, _, key = destination_binding(control, destination)
    destination_id = bindings.get(key, {}).get('destination_id', '')
    verify_destination(destination, library_id, destination_id)
    receipts = read_json(control / 'receipts.json')
    protected_hashes, protected_zips, synced = set(), set(), []
    def protect(snap):
        protected_zips.add(snap.get('metadata', ''))
        protected_hashes.update(r.get('sha256', '') for r in snap.get('files', {}).values())
    for index in sorted(bkp_root.glob('*.json')):
        try: snapshot, _, revision = checked_snapshot(index)
        except Exception: continue
        receipt = receipts.get(index.stem, {})
        if (isinstance(receipt, dict) and receipt.get('format') == 'collection_zip'
                and receipt.get('revision') == revision and receipt.get('destination') == str(destination)):
            synced.append((index.stem, receipt, snapshot))
        else:
            protect(snapshot)
    collections_cleaned = files_removed = bytes_freed = skipped = 0
    verified_handles = set()
    for idx, (handle, receipt, snapshot) in enumerate(synced, 1):
        if pulse:
            pulse(message=f'正在校验网盘恢复包并释放本地空间 ({idx}/{len(synced)}) · @{handle}', force=True)
        try:
            res = offload_collection(base, handle, destination, library_id, destination_id, receipt, snapshot)
        except (OSError, ValueError, zipfile.BadZipFile):
            res = {'skipped': True}
        if res['skipped']:
            skipped += 1; protect(snapshot); continue
        verified_handles.add(handle)
        collections_cleaned += int(bool(res['files_removed'] or res['bytes_freed']))
        files_removed += res['files_removed']; bytes_freed += res['bytes_freed']
    backup_removed = backup_freed = 0
    if verified_handles:
        for zip_path in sorted(bkp_root.glob('*.zip')):
            if zip_path.name not in protected_zips and not zip_path.is_symlink() and zip_path.name.rsplit('-', 1)[0] in verified_handles:
                try: backup_freed += zip_path.stat().st_size; zip_path.unlink(); backup_removed += 1
                except OSError: pass
        objects_dir = bkp_root / 'objects'
        if objects_dir.is_dir() and not objects_dir.is_symlink():
            for obj in sorted(objects_dir.rglob('*')):
                if not obj.is_file() or obj.is_symlink() or obj.suffix in {'.part', '.tmp'}:
                    continue
                if obj.name.removesuffix('.gz') not in protected_hashes:
                    try: backup_freed += obj.stat().st_size; obj.unlink(); backup_removed += 1
                    except OSError: pass
            _prune_empty_dirs(objects_dir)
    return {'collections_verified': len(verified_handles), 'collections_cleaned': collections_cleaned,
            'files_removed': files_removed, 'bytes_freed': bytes_freed, 'backup_files_removed': backup_removed,
            'backup_bytes_freed': backup_freed, 'total_bytes_freed': bytes_freed + backup_freed, 'skipped': skipped}
