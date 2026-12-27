"""Copy verified snapshots to a sync folder or mount in an isolated process.

The local backup indexes are the durable queue. A receipt means mount read-back
verified, NOT provider upload confirmed. No cloud files are pruned or mirrored.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import threading
import time
import uuid
import zipfile

if __package__ in (None, ''):
    _here, _root = Path(__file__).resolve().parent, str(Path(__file__).resolve().parents[2])
    if sys.path and sys.path[0] and Path(sys.path[0]).resolve() == _here:
        del sys.path[0]
    if _root not in sys.path:
        sys.path.insert(0, _root)

from shiguangji.core.atomic_io import atomic_write_bytes, atomic_write_text, read_json, write_json
from shiguangji.core.stored_text import file_sha256, open_stored, read_bytes
from shiguangji.platforms.platform_accounts import collection_key
from shiguangji.storage.collection_lock import collection_lock
from shiguangji.storage.storage_guard import require_space
from shiguangji.system.power_guard import prevent_idle_sleep

CHUNK = 4 * 1024 * 1024
STALL_SECONDS = 180
SCAN_SECONDS = 60
RETRY_SECONDS = 300
DEFAULT_DESTINATION = r'H:\时光集备份'
NOTICE = '已复制并校验表示目标目录读回校验通过；实际上传是否完成，请在所用网盘客户端或服务端确认。'
RESTORE_NOTE = '''时光集恢复备份

“恢复包”文件夹里的每个 ZIP 保存一个博主的完整恢复备份。
先下载并完整解压所需 ZIP，再使用时光集的 shiguangji/storage/backup_library.py，
将 --restore 指向解压目录中的博主 JSON，--restore-to 指向新的空目录。
示例：python shiguangji/storage/backup_library.py --restore "解压目录/alice.json" --restore-to "新的恢复目录"
请保留解压后的 objects 文件夹和数据库 ZIP；不要只取出博主 JSON。
便携版使用包内 python/python.exe，无需另行安装 Python。

早期版本直接保存的 objects、博主 JSON 和数据库 ZIP 仍保留，可按原方法恢复。
恢复包按快照保留，不联动删除。挂载盘读回通过不等于网盘已上传完毕，
请在所用网盘客户端或服务端核实，并保留本地原始资料。
'''


def _is_hex(value, length):
    return isinstance(value, str) and len(value) == length and all(c in '0123456789abcdef' for c in value)


def backup_root(base):
    base = Path(base)
    return base.parent / (base.name + '-backups')


def config(base):
    saved = read_json(Path(base) / '.cloud-backup.json')
    return {'enabled': saved.get('enabled') is True, 'destination': saved.get('destination', ''),
            'cleanup_local': saved.get('cleanup_local') is True, 'library_id': saved.get('library_id', '')}


def validate_destination(base, destination):
    if not isinstance(destination, str) or not destination.strip():
        raise ValueError('请填写同步目录或挂载目录中的专用备份文件夹。')
    if not Path(destination.strip()).is_absolute():
        raise ValueError('请填写专用备份文件夹的绝对路径，可使用任意盘符或网络共享路径。')
    destination = Path(os.path.abspath(destination.strip()))
    if not destination.is_absolute() or str(destination) == destination.anchor:
        raise ValueError('请选择网盘内的专用文件夹，不能直接使用整个盘符。')
    for local in (Path(base).absolute(), backup_root(base).absolute()):
        if destination == local or destination in local.parents or local in destination.parents:
            raise ValueError('网盘备份目录不能与本地资料或备份目录重叠。')
    return str(destination)


def save_config(base, values):
    if (not isinstance(values, dict) or not ({'enabled', 'destination'} <= set(values) <= {'enabled', 'destination', 'cleanup_local'})
            or type(values['enabled']) is not bool or ('cleanup_local' in values and type(values['cleanup_local']) is not bool)):
        raise ValueError('网盘备份设置无效。')
    old = config(base)
    result = {'enabled': values['enabled'],
              'destination': validate_destination(base, values['destination']) if values['enabled'] or values['destination'] else '',
              'cleanup_local': values.get('cleanup_local', old['cleanup_local']),
              'library_id': old['library_id'] or uuid.uuid4().hex}
    write_json(Path(base) / '.cloud-backup.json', result)
    return result


def check_mount(destination):
    """Called only by the disposable copy process, never the HTTP service."""
    if not Path(destination.anchor).is_dir():
        raise OSError('目标盘或共享目录不可用；请连接对应客户端或设备，等待自动重试。')
    if not destination.parent.is_dir():
        raise OSError('目标的上级目录不可用，请先连接网盘并建立上级目录。')


def destination_binding(control, destination):
    """Local-only identity pins; malformed state must not reset protection."""
    path = Path(control) / 'destination-bindings.json'
    key = hashlib.sha256(os.path.normcase(str(destination)).encode('utf-8')).hexdigest()
    if not path.exists():
        return {}, path, key
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or any(not isinstance(v, dict) for v in data.values()):
            raise ValueError()
    except (OSError, ValueError) as error:
        raise ValueError('目标目录核对记录无法读取；请保留记录并检查本地备份目录。') from error
    return data, path, key


def verify_destination(destination, library_id, destination_id=''):
    marker = read_json(Path(destination) / '.shiguangji-backup.json')
    if (marker.get('library_id') != library_id or marker.get('kind') != 'shiguangji-backup'
            or (destination_id and marker.get('destination_id') != destination_id)):
        raise ValueError('目标目录标识不匹配或已丢失；请检查挂载、同步状态和路径，未写入备份。')
    return marker


def prepare_destination(destination, library_id, control, *, require_existing=False):
    if not _is_hex(library_id, 32):
        raise ValueError('资料库备份标识无效，请重新保存网盘备份设置。')
    check_mount(destination)
    bindings, binding_path, key = destination_binding(control, destination)
    if (pinned := bindings.get(key)) is not None:
        token = pinned.get('destination_id', '')
        if pinned.get('library_id') != library_id or not _is_hex(token, 32):
            raise ValueError('目标目录核对记录无效，请检查本地备份目录。')
        verify_destination(destination, library_id, token)
        return token
    marker = destination / '.shiguangji-backup.json'
    saved = read_json(marker)
    if require_existing:
        verify_destination(destination, library_id)
    if destination.exists():
        if saved.get('library_id') != library_id and any(destination.iterdir()):
            raise ValueError('目标文件夹已有其他资料或属于另一份资料库，请选择空的专用文件夹。')
        if saved.get('library_id') == library_id and saved.get('kind') != 'shiguangji-backup':
            raise ValueError('目标备份标识无效，请检查目标文件夹。')
    token = saved.get('destination_id') or uuid.uuid4().hex
    if not _is_hex(token, 32):
        raise ValueError('目标备份标识无效，请检查目标文件夹。')
    destination.mkdir(exist_ok=True)
    if saved.get('destination_id') != token:
        write_json(marker, {'schema': 2, 'library_id': library_id, 'kind': 'shiguangji-backup', 'destination_id': token})
    verify_destination(destination, library_id, token)
    bindings[key] = {'library_id': library_id, 'destination_id': token}
    write_json(binding_path, bindings)
    note = destination / '时光集恢复说明.txt'
    if not note.exists():
        atomic_write_text(note, RESTORE_NOTE)
    return token


def checked_snapshot(path):
    raw = path.read_bytes()
    snapshot = json.loads(raw)
    handle, name = collection_key(snapshot['handle']), snapshot['metadata']
    if handle != path.stem or snapshot.get('schema') != 1:
        raise ValueError('本地备份索引无效。')
    if not re.fullmatch(re.escape(handle) + r'-[0-9]+\.zip', name):
        raise ValueError('数据库备份名称无效。')
    if not _is_hex(snapshot['metadata_sha256'], 64):
        raise ValueError('数据库备份摘要无效。')
    for relative, record in snapshot['files'].items():
        parts = PurePosixPath(relative).parts
        if not parts or parts[0] != handle or '..' in parts or '\\' in relative or ':' in relative:
            raise ValueError('媒体备份路径无效。')
        if not _is_hex(record['sha256'], 64):
            raise ValueError('媒体备份摘要无效。')
    return snapshot, raw, hashlib.sha256(raw).hexdigest()


def file_digest(path, pulse):
    return file_sha256(path, chunk=CHUNK, on_chunk=pulse)


def copy_verified(source, target, sha, pulse, *, source_verified=False):
    if target.is_file() and file_digest(target, pulse) == sha:
        return False
    if not source_verified and file_digest(source, pulse) != sha:
        raise ValueError('本地备份文件校验失败，未发布网盘索引：' + source.name)
    target.parent.mkdir(parents=True, exist_ok=True)
    require_space(target.parent, source.stat().st_size)
    streamed = hashlib.sha256()
    with source.open('rb') as reader, target.open('wb') as writer:
        for block in iter(lambda: reader.read(CHUNK), b''):
            streamed.update(block)
            writer.write(block)
            pulse()
        writer.flush()
    if streamed.hexdigest() != sha:
        target.unlink(missing_ok=True)
        raise ValueError('本地备份文件校验失败，未发布网盘索引：' + source.name)
    if file_digest(target, pulse) != sha:
        raise ValueError('网盘挂载读回校验失败，将保留任务重试：' + source.name)
    return True


def bundle_name(snapshot, revision):
    return f"{snapshot['handle']}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime(snapshot['created_at']))}UTC-{revision[:16]}.zip"


def make_bundle(index, pulse):
    """One self-contained ZIP avoids tens of thousands of cloud file requests."""
    snapshot, raw, revision = checked_snapshot(index)
    root = index.parent
    unique = {record['sha256']: record for record in snapshot['files'].values()}
    media = {record['sha256'] for path, record in snapshot['files'].items() if '/media/' in path}
    cache = root / '.cloud' / 'packages'
    cache.mkdir(parents=True, exist_ok=True)
    bundle = cache / bundle_name(snapshot, revision)
    receipt_path = bundle.with_suffix('.sha256')
    if bundle.exists() and receipt_path.exists():
        sha = receipt_path.read_text(encoding='ascii').strip()
        if _is_hex(sha, 64) and file_digest(bundle, pulse) == sha:
            return snapshot, revision, bundle, sha
    meta_size = (root / snapshot['metadata']).stat().st_size
    require_space(root, (sum(r['fingerprint'][0] for r in unique.values()) + meta_size) * 2, reserve=1024 ** 3)
    temporary = bundle.with_suffix('.part')
    zip_time = time.gmtime(max(315532800, snapshot['created_at']))[:6]
    try:
        with zipfile.ZipFile(temporary, 'w', allowZip64=True) as archive:
            sources = [(f'objects/{sha[:2]}/{sha}', sha, sha not in media, unique[sha]['fingerprint'][0]) for sha in sorted(unique)]
            sources.append((snapshot['metadata'], snapshot['metadata_sha256'], False, meta_size))
            for number, (relative, expected, compress, obj_size) in enumerate(sources, 1):
                pulse(message='正在打包 @' + snapshot['handle'], file=number, total_files=len(sources), force=True)
                info = zipfile.ZipInfo(relative, date_time=zip_time)
                info.compress_type = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED
                info._compresslevel = 1
                if obj_size <= CHUNK:
                    data = read_bytes(root / relative)
                    if hashlib.sha256(data).hexdigest() != expected:
                        raise ValueError('本地备份文件校验失败，未发布网盘恢复包：' + relative)
                    archive.writestr(info, data)
                    pulse()
                else:
                    value = hashlib.sha256()
                    with open_stored(root / relative) as reader, archive.open(info, 'w', force_zip64=True) as writer:
                        for block in iter(lambda: reader.read(CHUNK), b''):
                            writer.write(block)
                            value.update(block)
                            pulse()
                    if value.hexdigest() != expected:
                        raise ValueError('本地备份文件校验失败，未发布网盘恢复包：' + relative)
            archive.writestr(zipfile.ZipInfo(index.name, date_time=zip_time), raw)
            archive.writestr(zipfile.ZipInfo('恢复说明.txt', date_time=zip_time), RESTORE_NOTE)
        os.replace(temporary, bundle)
        with zipfile.ZipFile(bundle) as check:
            if len(check.infolist()) < len(sources) + 2:
                raise ValueError('恢复包目录条目不完整，未发布。')
        sha = file_digest(bundle, pulse)
        atomic_write_text(receipt_path, sha, sync=False)
        return snapshot, revision, bundle, sha
    finally:
        temporary.unlink(missing_ok=True)


def copy_snapshot(index, destination, pulse, *, library_id='', destination_id=''):
    snapshot, revision, bundle, sha = make_bundle(index, pulse)
    if library_id:
        verify_destination(destination, library_id, destination_id)
    relative = Path('恢复包') / bundle.name
    pulse(message='正在复制恢复包 @' + snapshot['handle'], file=1, total_files=1, force=True)
    copied = copy_verified(bundle, destination / relative, sha, pulse, source_verified=True)
    if library_id:
        verify_destination(destination, library_id, destination_id)
    receipt = {'revision': revision, 'files': len(snapshot['files']), 'copied': int(copied),
               'submitted_at': time.time(), 'destination': str(destination),
               'format': 'collection_zip', 'bundle': relative.as_posix(), 'sha256': sha, 'bytes': bundle.stat().st_size}
    pointer = destination / (snapshot['handle'] + '.bundle.json')
    raw = json.dumps(receipt, ensure_ascii=False).encode('utf-8')
    atomic_write_bytes(pointer, raw)
    if file_digest(pointer, pulse) != hashlib.sha256(raw).hexdigest():
        raise ValueError('恢复包索引读回校验失败。')
    bundle.unlink(missing_ok=True)
    bundle.with_suffix('.sha256').unlink(missing_ok=True)
    return receipt


def copy_round(base, destination, library_id, control, username=None, *, sync_all=False, cleanup_local=False):
    from shiguangji.storage.backup_library import backup_collection, collection_needs_backup
    from shiguangji.storage.collection_lock import collection_is_busy
    root, destination, control = backup_root(base), Path(destination), Path(control)
    root.mkdir(parents=True, exist_ok=True)
    state = {'state': 'copying', 'total': 0, 'submitted': 0, 'pending': 0,
             'destination': str(destination), 'message': '正在检查本地备份。'}
    last_report = 0.0

    def pulse(force=False, **values):
        nonlocal last_report
        state.update(values)
        if force or time.monotonic() - last_report >= 1:
            state['updated_at'] = time.time()
            write_json(control / 'progress.json', state)
            last_report = time.monotonic()

    pulse(force=True)
    errors = []
    if sync_all and not username:
        candidates = sorted(p.parent.name for p in Path(base).glob('*/manifest.json')
                            if not collection_is_busy(p.parent) and read_json(p).get('status') != 'running')
        need_bkp = [h for h in candidates if collection_needs_backup(base, h, root)]
        for idx, handle in enumerate(need_bkp, 1):
            pulse(handle=handle, message=f'正在生成本地增量备份 ({idx}/{len(need_bkp)}) · @{handle}', force=True)
            try:
                backup_collection(base, handle, root, lambda msg, h=handle: pulse(message=f'@{h}：{msg}'))
            except Exception as error:
                errors.append(f'{handle}：{str(error)[:120]}')
    receipts = read_json(control / 'receipts.json')
    indexes = [root / (collection_key(username) + '.json')] if username else sorted(root.glob('*.json'))
    state.update(total=len(indexes), pending=len(indexes))
    pulse(force=True)
    pending = []
    for index in indexes:
        try:
            _, _, revision = checked_snapshot(index)
        except Exception as error:
            errors.append(f'{index.stem}：{str(error)[:120]}')
            continue
        previous = receipts.get(index.stem, {})
        if previous.get('revision') == revision and previous.get('destination') == str(destination):
            state['submitted'] += 1
        else:
            pending.append(index)
    state['pending'] = len(pending) + len(errors)
    if pending:
        pulse(message='正在核对网盘备份目录。', force=True)
        known = any(r.get('destination') == str(destination) for r in receipts.values() if isinstance(r, dict))
        token = prepare_destination(destination, library_id, control, require_existing=known)
        with prevent_idle_sleep():
            for index in pending:
                pulse(handle=index.stem, message='正在复制 @' + index.stem, force=True)
                try:
                    receipts[index.stem] = copy_snapshot(index, destination, pulse, library_id=library_id, destination_id=token)
                except Exception as error:
                    errors.append(f'{index.stem}：{str(error)[:120]}')
                    continue
                write_json(control / 'receipts.json', receipts)
                state['submitted'] += 1
                state['pending'] -= 1
    offload_note = ''
    if cleanup_local and not username and state['submitted'] > 0:
        try:
            from shiguangji.storage.cloud_offload import offload_synced_library
            with prevent_idle_sleep():
                offload = offload_synced_library(base, destination, library_id, control, pulse=pulse)
            state['offload'] = offload
            if (freed := offload['total_bytes_freed']) > 0:
                gib = freed / (1024 ** 3)
                offload_note = f' 已释放本地空间 {gib:.2f} GiB（保留帖子与云端读取）。' if gib >= 0.1 else f' 已释放本地空间 {freed / (1024 ** 2):.1f} MiB。'
        except Exception as error:
            errors.append('释放本地空间：' + str(error)[:120])
    pulse(state='retrying' if errors else 'submitted' if indexes else 'waiting', handle='', file=0, total_files=0,
          message=('部分备份未复制，将重试：' + '；'.join(errors[:3])) if errors else (NOTICE + offload_note) if indexes else '等待归档任务生成本地备份。', force=True)
    return state


class CloudBackup:
    """Owns one cancellable child. Polling and collection never access the mount."""
    def __init__(self, base):
        self.base = Path(base).absolute()
        self.control = backup_root(self.base) / '.cloud'
        self.lock, self.wake, self.stopped = threading.RLock(), threading.Event(), threading.Event()
        self.current = {'state': 'disabled', 'message': '网盘备份未启用。'}
        self.generation, self.sync_requested, self.thread = 0, False, None

    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True, name='cloud-backup')
        self.thread.start()

    def configure(self, values):
        with self.lock:
            result = save_config(self.base, values)
            self.generation += 1
            self.current = {'state': 'waiting' if result['enabled'] else 'disabled',
                            'message': '设置已保存，正在等待备份检查。' if result['enabled'] else '网盘备份已关闭，已有副本保留。'}
            self.wake.set()
            return self.snapshot()

    def trigger_sync(self):
        with self.lock:
            saved = config(self.base)
            if not saved['enabled'] or not saved['destination']:
                raise ValueError('请先勾选“同时备份到同步或挂载目录”并保存网盘备份文件夹（如 H:\\时光集备份）。')
            self.sync_requested = True
            self.generation += 1
            self.current.update(state='copying', message='正在检查合集备份并同步到网盘目录…')
            self.wake.set()
            return self.snapshot()

    def snapshot(self):
        with self.lock:
            saved = config(self.base)
            return {**self.current, 'enabled': saved['enabled'], 'destination': saved['destination'],
                    'cleanup_local': saved['cleanup_local'], 'default_destination': DEFAULT_DESTINATION, 'notice': NOTICE}

    def update(self, **values):
        with self.lock:
            self.current.update(values)

    def close(self):
        self.stopped.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=5)

    def execute(self, saved, generation, *, sync_all=False):
        self.control.mkdir(parents=True, exist_ok=True)
        progress = self.control / 'progress.json'
        progress.unlink(missing_ok=True)
        command = [sys.executable, str(Path(__file__).absolute()), '--base', str(self.base),
                   '--destination', saved['destination'], '--library-id', saved['library_id'],
                   '--control', str(self.control), '--parent-pid', str(os.getpid()),
                   *(['--sync-all'] if sync_all else []), *(['--cleanup-local'] if saved.get('cleanup_local') else [])]
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        last_change, last_stamp = time.monotonic(), None
        try:
            while child.poll() is None:
                if self.stopped.wait(0.5) or generation != self.generation:
                    return False
                stamp = progress.stat().st_mtime_ns if progress.exists() else None
                if stamp != last_stamp:
                    last_stamp, last_change = stamp, time.monotonic()
                    self.update(**read_json(progress))
                if time.monotonic() - last_change > STALL_SECONDS:
                    raise TimeoutError('网盘连续 3 分钟没有读写进展，已暂停复制，稍后自动重试。')
            state = read_json(progress)
            self.update(**state)
            if child.returncode:
                raise OSError(state.get('message', '网盘复制进程意外退出，稍后重试。'))
            return True
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    try:
                        child.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass

    def run(self):
        failures = 0
        while not self.stopped.is_set():
            with self.lock:
                self.wake.clear()
                saved, generation, sync_all = config(self.base), self.generation, self.sync_requested
                self.sync_requested = False
            delay = SCAN_SECONDS
            if saved['enabled']:
                try:
                    self.execute(saved, generation, sync_all=sync_all)
                    failures = 0
                except Exception as error:
                    failures += 1
                    delay = min(3600, RETRY_SECONDS * 2 ** min(failures - 1, 4))
                    self.update(state='retrying', message=str(error)[:300], next_retry_at=time.time() + delay)
            if generation != self.generation:
                continue
            self.wake.wait(delay)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag, kw in (('--base', {'type': Path, 'required': True}), ('--destination', {'type': Path, 'required': True}),
                     ('--library-id', {'required': True}), ('--control', {'type': Path, 'required': True}),
                     ('--parent-pid', {'type': int}), ('--username', {'help': 'Optional one-collection verification run'}),
                     ('--sync-all', {'action': 'store_true'}), ('--cleanup-local', {'action': 'store_true'})):
        parser.add_argument(flag, **kw)
    args = parser.parse_args()
    if args.parent_pid:
        from shiguangji.system.process_reference import ProcessReference
        parent = ProcessReference(args.parent_pid)
        threading.Thread(target=lambda: (any(time.sleep(1) for _ in iter(parent.alive, False)), os._exit(2)), daemon=True).start()
    try:
        with collection_lock(args.control):
            result = copy_round(args.base, args.destination, args.library_id, args.control, args.username,
                                sync_all=args.sync_all, cleanup_local=args.cleanup_local)
        return 1 if result['state'] == 'retrying' else 0
    except Exception as error:
        state = read_json(args.control / 'progress.json')
        write_json(args.control / 'progress.json', {**state, 'state': 'retrying', 'message': str(error)[:300]})
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
