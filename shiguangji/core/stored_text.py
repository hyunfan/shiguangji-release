"""Read side of lossless text storage: a plain file or its verified .gz sibling."""
from contextlib import contextmanager
import gzip
import hashlib
import os
from pathlib import Path
import shutil
import struct
from types import SimpleNamespace
import zlib

CHUNK = 4 * 1024 * 1024
MAX_TEXT = 64 * CHUNK
_FAST_BYTES = 4 * 1024 * 1024


def packed_path(path):
    return Path(str(path) + '.gz')


def safe(path, root):
    path, root = Path(path), Path(root).resolve()
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        raise ValueError('压缩文件路径超出资料目录')
    return path


def _decompress_fast(raw_gz):
    try:
        return zlib.decompress(raw_gz, 16 + zlib.MAX_WBITS)
    except zlib.error as error:
        raise gzip.BadGzipFile(str(error)) from error


def _hash_stream(stream, chunk=CHUNK, on_chunk=None):
    if on_chunk is None and hasattr(hashlib, 'file_digest'):
        return hashlib.file_digest(stream, 'sha256').hexdigest()
    h = hashlib.sha256()
    for block in iter(lambda: stream.read(chunk), b''):
        h.update(block)
        if on_chunk is not None:
            on_chunk()
    return h.hexdigest()


@contextmanager
def open_stored(path):
    """Prefer a plain copy after interruption; tolerate atomic migration races."""
    path = Path(path)
    safe(path, path.parent)
    try:
        reader = path.open('rb')
    except FileNotFoundError:
        reader = gzip.open(safe(packed_path(path), path.parent), 'rb')
    with reader:
        yield reader


def exists(path):
    return Path(path).is_file() or packed_path(path).is_file()


def logical_stat(path):
    path = Path(path)
    safe(path, path.parent)
    try:
        return path.stat()
    except FileNotFoundError:
        with safe(packed_path(path), path.parent).open('rb') as reader:
            st = os.fstat(reader.fileno())
            if reader.read(2) != b'\x1f\x8b':
                raise ValueError('压缩网页格式无效') from None
            reader.seek(-4, 2)
            size = struct.unpack('<I', reader.read(4))[0]
        return SimpleNamespace(st_size=size, st_mtime_ns=st.st_mtime_ns)


def read_bytes(path):
    path = Path(path)
    safe(path, path.parent)
    try:
        if path.stat().st_size > MAX_TEXT:
            raise ValueError('历史网页超过安全读取大小')
        return path.read_bytes()
    except FileNotFoundError:
        compressed = safe(packed_path(path), path.parent)
        if compressed.stat().st_size <= _FAST_BYTES:
            data = _decompress_fast(compressed.read_bytes())
        else:
            with gzip.open(compressed, 'rb') as reader:
                data = reader.read(MAX_TEXT + 1)
        if len(data) > MAX_TEXT:
            raise ValueError('历史网页超过安全读取大小') from None
        return data


def read_text(path):
    return read_bytes(path).decode('utf-8', errors='replace').replace('\r\n', '\n').replace('\r', '\n')


def stat_and_digest(path):
    """Return (logical_size, mtime_ns, sha256_hex, raw_gz_bytes_or_None) in one read."""
    path = Path(path)
    try:
        with path.open('rb') as reader:
            st = os.fstat(reader.fileno())
            sha = hashlib.sha256(reader.read()).hexdigest() if st.st_size <= _FAST_BYTES else _hash_stream(reader)
            return st.st_size, st.st_mtime_ns, sha, None
    except FileNotFoundError:
        compressed = packed_path(path)
        with compressed.open('rb') as reader:
            st = os.fstat(reader.fileno())
            if st.st_size <= _FAST_BYTES:
                raw_gz = reader.read()
                plain = _decompress_fast(raw_gz)
                return len(plain), st.st_mtime_ns, hashlib.sha256(plain).hexdigest(), raw_gz
            if reader.read(2) != b'\x1f\x8b':
                raise ValueError('压缩网页格式无效') from None
            reader.seek(-4, 2)
            size = struct.unpack('<I', reader.read(4))[0]
        with gzip.open(compressed, 'rb') as reader:
            return size, st.st_mtime_ns, _hash_stream(reader), None


def digest_stored(path):
    path = Path(path)
    safe(path, path.parent)
    if not path.exists():
        safe(packed_path(path), path.parent)
    return stat_and_digest(path)[2]


def file_stamp(path):
    s = Path(path).stat()
    return [s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino]


def file_sha256(path, chunk=CHUNK, on_chunk=None):
    with Path(path).open('rb') as stream:
        return _hash_stream(stream, chunk=chunk, on_chunk=on_chunk)


def matches(path, expected):
    try:
        return digest_stored(path) == expected
    except (OSError, ValueError, EOFError):
        return False


def copy_stored(source, target):
    with open_stored(source) as reader, Path(target).open('wb') as writer:
        shutil.copyfileobj(reader, writer, CHUNK)
