"""Incremental local backup with SQLite online snapshots and verified fresh restore."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import gzip
import sys
import zlib
if __package__ in (None, ''):
    # 以文件路径运行（自身子进程或命令行）时，从应用根目录导入 shiguangji 包。
    _here, _root = Path(__file__).resolve().parent, str(Path(__file__).resolve().parents[2])
    if sys.path and sys.path[0] and Path(sys.path[0]).resolve() == _here:del sys.path[0]
    if _root not in sys.path:sys.path.insert(0, _root)

from shiguangji import APP_ROOT
from shiguangji.core.atomic_io import atomic_write_text, replace_file
from shiguangji.storage.collection_lock import collection_lock
from shiguangji.platforms.platform_accounts import collection_key
from shiguangji.storage.storage_guard import require_space
from shiguangji.storage import compressed_files as stored


def digest(path):
    return stored.file_sha256(path)


def sqlite_copy(source,destination,timeout=30):
    with closing(sqlite3.connect(Path(source).resolve().as_uri()+'?mode=ro',uri=True,timeout=5)) as reader, closing(sqlite3.connect(destination)) as writer:
        deadline=time.monotonic()+timeout
        def check(status,remaining,total):
            if time.monotonic()>deadline:raise TimeoutError('数据库备份等待超时，原数据库未修改，请稍后重试。')
        reader.backup(writer,pages=1024,sleep=0.005,progress=check)
        if writer.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise ValueError('数据库备份校验失败')


def _hash_item(item):
    relative, source = item
    size, mtime_ns, sha, raw_gz = stored.stat_and_digest(source)
    return relative, source, [size, mtime_ns], sha, raw_gz


def _object_matches(object_path, sha, raw_gz=None):
    if raw_gz is not None:
        packed = stored.packed_path(object_path)
        try:
            if not packed.is_symlink() and packed.stat().st_size == len(raw_gz) and packed.read_bytes() == raw_gz:
                return True
        except OSError:
            pass
    return stored.matches(object_path, sha)


def _store_object(destination, relative, source, size, sha):
    object_path = destination / 'objects' / sha[:2] / sha
    require_space(destination, size)
    object_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=sha + '.', suffix='.part', dir=object_path.parent)
    os.close(descriptor)
    temp = Path(temporary)
    try:
        if not source.is_file() and '/raw/' in relative and not object_path.exists():
            shutil.copyfile(stored.packed_path(source), temp)
            if temp.stat().st_size <= 4 * 1024 * 1024:
                got = hashlib.sha256(zlib.decompress(temp.read_bytes(), 16 + zlib.MAX_WBITS)).hexdigest()
            else:
                with gzip.open(temp, 'rb') as reader:
                    got = hashlib.file_digest(reader, 'sha256').hexdigest() if hasattr(hashlib, 'file_digest') else hashlib.sha256(reader.read()).hexdigest()
            if got != sha:
                raise ValueError('媒体备份内容发生变化，请重试')
            replace_file(temp, stored.packed_path(object_path))
        else:
            if source.is_file():
                shutil.copyfile(source, temp)
            else:
                stored.copy_stored(source, temp)
            if digest(temp) != sha:
                raise ValueError('媒体备份内容发生变化，请重试')
            if '/raw/' in relative and not object_path.exists():
                stored.compress_file(temp, destination, expected=sha, sync=False)
            if temp.exists():
                replace_file(temp, object_path)
            else:
                replace_file(stored.packed_path(temp), stored.packed_path(object_path))
    finally:
        temp.unlink(missing_ok=True)
        stored.packed_path(temp).unlink(missing_ok=True)


def backup_collection(base,handle,destination,progress=lambda text:None):
    base,destination=Path(base).resolve(),Path(destination).resolve()
    handle=collection_key(handle)
    folder=base/handle
    if destination.is_relative_to(base):raise ValueError('备份目录必须位于资料库之外')
    require_space(destination)
    destination.mkdir(parents=True,exist_ok=True)
    with collection_lock(folder):
        json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
        files={}
        for subtree in ('media','raw'):
            sources = stored.logical_files(folder/subtree) if subtree == 'raw' else (folder/subtree).rglob('*')
            for source in sources:
                if stored.exists(source) and source.suffix not in {'.part','.tmp'}:
                    if source.is_symlink() or not source.resolve().is_relative_to(folder):raise ValueError('备份文件超出合集目录')
                    files[source.relative_to(base).as_posix()]=source
        state_path=destination/(handle+'.json')
        items = list(files.items())
        workers = min(8, max(2, os.cpu_count() or 4))
        if len(items) > 4:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                hashed = list(pool.map(_hash_item, items))
                unique_gz = {}
                for _, _, _, sha, raw_gz in hashed:
                    if sha not in unique_gz or (unique_gz[sha] is None and raw_gz is not None):
                        unique_gz[sha] = raw_gz
                unique_pairs = sorted(unique_gz.items())
                ok_map = dict(zip((s for s, _ in unique_pairs),
                                  pool.map(lambda kv: _object_matches(destination/'objects'/kv[0][:2]/kv[0], kv[0], kv[1]), unique_pairs),
                                  strict=True))
                missing = {}
                for relative, source, fp, sha, _ in hashed:
                    if not ok_map.get(sha) and sha not in missing:
                        missing[sha] = (relative, source, fp[0], sha)
                if len(missing) > 4:
                    list(pool.map(lambda row: _store_object(destination, *row), missing.values()))
                else:
                    for row in missing.values():
                        _store_object(destination, *row)
        else:
            hashed = [_hash_item(it) for it in items]
            unique_gz = {}
            for _, _, _, sha, raw_gz in hashed:
                if sha not in unique_gz or (unique_gz[sha] is None and raw_gz is not None):
                    unique_gz[sha] = raw_gz
            ok_map = {s: _object_matches(destination/'objects'/s[:2]/s, s, gz) for s, gz in unique_gz.items()}
            missing = {}
            for relative, source, fp, sha, _ in hashed:
                if not ok_map.get(sha) and sha not in missing:
                    missing[sha] = (relative, source, fp[0], sha)
                    _store_object(destination, relative, source, fp[0], sha)
        added = len(missing)
        records = {relative: {'sha256': sha, 'fingerprint': fp} for relative, _, fp, sha, _ in hashed}
        if len(records) >= 100:
            progress(f'备份文件 {len(records)}/{len(records)}，新增复制 {added} 个')
        with tempfile.TemporaryDirectory(prefix='snapshot-',dir=destination) as temporary:
            temp=Path(temporary)
            sources={handle+'/archive.sqlite':folder/'archive.sqlite'}
            sources.update({p.name:p for p in base.glob('*.sqlite') if p.is_file()})
            # Hidden SQLite catalogs are included by glob on Python/Windows.
            metadata={}
            for relative,source in sources.items():
                require_space(destination,source.stat().st_size*2)
                out=temp/relative;out.parent.mkdir(parents=True,exist_ok=True)
                sqlite_copy(source,out);metadata[relative]=out
            for relative in (handle+'/manifest.json',handle+'/.network-retry.json',handle+'/.cloud-offloaded.json','.task-queue.json'):
                source=base/relative
                if source.is_file():
                    out=temp/relative;out.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copyfile(source,out);metadata[relative]=out
            name=handle+'-'+str(time.time_ns())+'.zip'
            archive=destination/name
            require_space(destination,sum(p.stat().st_size for p in metadata.values())*2)
            hashes={relative:digest(path) for relative,path in metadata.items()}
            snapshot={'schema':1,'handle':handle,'metadata':name,'metadata_files':hashes,'files':records,
                      'created_at':time.time(),'coverage':'one_collection_and_library_catalogs'}
            with zipfile.ZipFile(archive.with_suffix('.part'),'w',zipfile.ZIP_DEFLATED) as output:
                for relative,path in metadata.items():output.write(path,relative)
                output.writestr('snapshot.json',json.dumps(snapshot,ensure_ascii=False))
            with zipfile.ZipFile(archive.with_suffix('.part')) as check:
                if check.testzip() is not None:raise ValueError('备份 ZIP 校验失败')
            replace_file(archive.with_suffix('.part'),archive)
            snapshot['metadata_sha256']=digest(archive)
            atomic_write_text(state_path,json.dumps(snapshot,ensure_ascii=False))
        # Keep the configured number of metadata snapshots. Immutable media objects are
        # retained; their deletion is never needed to publish a valid backup.
        pattern = re.compile(re.escape(handle)+r'-[0-9]+\.zip')
        from shiguangji.storage.storage_policy import settings
        keep=settings(base)['backup_versions']
        older = sorted((p for p in destination.iterdir() if pattern.fullmatch(p.name)), key=lambda p:p.name, reverse=True)[keep:]
        for candidate in older:
            if candidate.resolve().parent == destination:
                try:candidate.unlink()
                except OSError:pass
        return {'path':str(state_path),'files':len(records),'copied':added,'verified':True}


def collection_needs_backup(base, handle, destination):
    """True when a finished collection has local files not yet captured in its backup index."""
    base, destination = Path(base).resolve(), Path(destination).resolve()
    handle = collection_key(handle)
    folder = base / handle
    if not (folder / 'manifest.json').is_file():
        return False
    state_path = destination / (handle + '.json')
    local_files = {}
    for subtree in ('media', 'raw'):
        sub = folder / subtree
        if not sub.is_dir():
            continue
        sources = stored.logical_files(sub) if subtree == 'raw' else sub.rglob('*')
        for source in sources:
            if stored.exists(source) and source.suffix not in {'.part', '.tmp'} and not source.is_symlink():
                local_files[source.relative_to(base).as_posix()] = source
    if not state_path.is_file():
        return True
    if not local_files and (folder / '.cloud-offloaded.json').is_file():
        return False
    try:
        snapshot = json.loads(state_path.read_text(encoding='utf-8'))
        recorded = snapshot.get('files', {})
        if set(local_files) - set(recorded):
            return True
        for rel, source in local_files.items():
            st = stored.logical_stat(source)
            if recorded.get(rel, {}).get('fingerprint') != [st.st_size, st.st_mtime_ns]:
                return True
        return False
    except (OSError, ValueError, TypeError):
        return True


def restore_backup(state_path,target):
    state_path,target=Path(state_path).resolve(),Path(target).resolve()
    if target.exists():raise ValueError('仅允许恢复到尚不存在的新目录，防止覆盖原资料')
    snapshot=json.loads(state_path.read_text(encoding='utf-8'))
    root=state_path.parent
    name=snapshot['metadata']
    if not isinstance(name,str) or Path(name).name!=name or ':' in name or not name.endswith('.zip'):raise ValueError('备份名称无效')
    archive=root/name
    if digest(archive)!=snapshot['metadata_sha256']:raise ValueError('数据库备份摘要不匹配')
    for relative in list(snapshot['files'])+list(snapshot['metadata_files']):
        parts=PurePosixPath(relative).parts
        if not parts or '..' in parts or '\\' in relative or ':' in relative or relative.startswith('/'):
            raise ValueError('备份路径无效')
    for record in snapshot['files'].values():
        sha=record['sha256']
        if not re.fullmatch('[a-f0-9]{64}',sha) or not stored.matches(root/'objects'/sha[:2]/sha,sha):
            raise ValueError('媒体备份缺失或损坏')
    require_space(target,sum(r['fingerprint'][0] for r in snapshot['files'].values())+archive.stat().st_size*4)
    # Validate every metadata entry before publishing any restored directory.
    with zipfile.ZipFile(archive) as zipped:
        for relative,sha in snapshot['metadata_files'].items():
            if hashlib.sha256(zipped.read(relative)).hexdigest()!=sha:raise ValueError('数据库备份内容校验失败')
        target.mkdir(parents=True)
        for relative in snapshot['metadata_files']:
            out=target/relative;out.parent.mkdir(parents=True,exist_ok=True);out.write_bytes(zipped.read(relative))
    for relative,record in snapshot['files'].items():
        out=target/relative;out.parent.mkdir(parents=True,exist_ok=True)
        stored.copy_stored(root/'objects'/record['sha256'][:2]/record['sha256'],out)
    return target


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base',type=Path,default=APP_ROOT/'collections')
    parser.add_argument('--output',type=Path,default=APP_ROOT/'collections-backups')
    parser.add_argument('--username')
    parser.add_argument('--restore',type=Path)
    parser.add_argument('--restore-to',type=Path)
    args=parser.parse_args()
    if args.restore:
        if not args.restore_to:parser.error('--restore-to is required')
        print(restore_backup(args.restore,args.restore_to))
    else:
        handles=[args.username] if args.username else [p.parent.name for p in args.base.glob('*/manifest.json')]
        for handle in handles:print(json.dumps(backup_collection(args.base,handle,args.output,print),ensure_ascii=False))
