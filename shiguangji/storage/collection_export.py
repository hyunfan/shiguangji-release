"""Offline generation and ZIP publication; independent of collectors."""
from concurrent.futures import ThreadPoolExecutor
import csv
import hashlib
import io
import json
import os
import zipfile
from pathlib import Path
from shiguangji.core.atomic_io import atomic_write_bytes, publish_if_changed, read_json, replace_file, write_json
from shiguangji.storage.collection_lock import collection_lock
from shiguangji.core.archive_support import ROOT, now
from shiguangji.core.task_summary import summary
from shiguangji.platforms.account_identity import snapshot as identity_snapshot
from shiguangji.media.media_inventory import inventory
from shiguangji.storage.storage_guard import require_space

_README_TEXT = (
    "解压全部文件后，双击 index.html 浏览。媒体按发帖年月存放，所有时间使用 UTC。\n"
    "manifest.json / posts.jsonl 保留完整数据及正文版本；posts.csv 可导入表格。\n"
    "missing-media.json 为未恢复媒体；errors.json 为本轮错误；captures.json 为快照读取状态。\n"
    "raw 中是原始页面文本，不执行其中脚本。数据库保留在本地用于继续任务。\n"
    "仅整理已发现的帖子与可访问媒体，不代表该用户发帖全量；视频分片（HLS）需完整合并并通过解码校验才计为已保存；无法恢复时保留入口。\n"
    "媒体卡片及清单保留实际来源、存档时间与逐来源检查结果；从原始CDN补回的当前文件不等同于历史快照。\n"
).encode('utf-8')
_README_SHA = hashlib.sha256(_README_TEXT).hexdigest()


_STATIC_CACHE = {}


def _static_asset(src_rel):
    path = ROOT / src_rel
    st = path.stat()
    key = (st.st_size, st.st_mtime_ns)
    cached = _STATIC_CACHE.get(src_rel)
    if cached and cached[0] == key:
        return cached[1], cached[2]
    data = path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    _STATIC_CACHE[src_rel] = (key, data, sha)
    return data, sha


def publish_manifest(folder, manifest, offline=True):
    """Publish metadata/assets without replacing content from a missing database."""
    folder = Path(folder)
    manifest['media_inventory'] = inventory(manifest.get('posts', []))
    if offline:
        raw = json.dumps(manifest, ensure_ascii=False, indent=2).encode('utf-8')
    else:
        raw = json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    raw_sha = hashlib.sha256(raw).hexdigest()
    atomic_write_bytes(folder / 'manifest.json', raw, sync=offline)
    from shiguangji.storage.collection_reader import publish_summary
    publish_summary(folder, manifest, raw, revision=raw_sha)
    from shiguangji.storage.media_hub import invalidate_media_hub
    invalidate_media_hub(folder.parent)
    hashes = {'manifest.json': raw_sha}
    if not offline:
        return hashes
    require_space(folder, len(raw) * 3)
    data_js = ('window.ARCHIVE_DATA=' + json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c').replace('\u2028', '\\u2028').replace('\u2029', '\\u2029') + ';').encode('utf-8')
    atomic_write_bytes(folder / 'data.js', data_js, sync=False)
    hashes['data.js'] = hashlib.sha256(data_js).hexdigest()
    for target_name, src_rel in (('gallery.js', 'static/gallery.js'), ('style.css', 'static/style.css'), ('index.html', 'static/offline.html')):
        asset, sha = _static_asset(src_rel)
        dest = folder / target_name
        if not (dest.is_file() and dest.stat().st_size == len(asset) and hashlib.sha256(dest.read_bytes()).hexdigest() == sha):
            publish_if_changed(dest, asset, sync=False)
        hashes[target_name] = sha
    return hashes


def export_collection(store, status, errors, full=True, run_info=None, *, posts=None):
    if posts is None:
        posts = store.posts()
    media = [m for p in posts for m in p["media"]]
    recoverable = [m for m in media if m['status'] != 'saved' and m['kind'] in {'image', 'video','hls'}]
    counts = {"posts": len(posts), "text": sum(bool(p["text"]) for p in posts),
              "media": len(media), "saved": sum(m["status"] == "saved" for m in media),
              "missing": sum(m["status"] != "saved" for m in media),
              "captures": store.db.execute("SELECT COUNT(*) FROM captures").fetchone()[0],
              "parsed": store.db.execute("SELECT COUNT(*) FROM captures WHERE status='done'").fetchone()[0],
              "text_missing": sum(not p["text"] for p in posts),
              "restricted_posts": sum(p.get("content_reason") == "restricted" for p in posts),
              "not_indexed": sum(m.get("error_kind") == "not_indexed" for m in media if m["status"] != "saved"),
              "retryable": sum(m.get("error_kind") in {"network", "not_found"} for m in media if m["status"] != "saved"),
              "live_recovered": sum(m.get('source')=='live_cdn' and m['status']=='saved' for m in media),
              "cc_recovered": sum(m.get('source')=='common_crawl' and m['status']=='saved' for m in media),
              "cc_pending": sum(bool(m.get('cc_pending_indexes') or (m.get('cc_more') and m.get('cc_remaining_indexes'))) for m in recoverable if m['kind'] != 'hls'),
              "media_retry_pending": sum(m.get('error_kind') == 'network' for m in recoverable),
              "source_retry_pending": sum(m.get('recovery_error_kind') == 'network' for m in recoverable)}
    from shiguangji.platforms.platform_accounts import account_info, is_instagram, empty_identity
    manifest = {"version": 2, **account_info(store.handle), "username": store.handle, "updated_at": now(), "status": status, "counts": counts,
                "errors": errors, "posts": posts, "last_run": dict(run_info or {}),
                "identity": empty_identity(store.handle) if is_instagram(store.handle) else identity_snapshot(store.folder.parent, store.handle),
                "scope_note": "历史页面与公开来源补全的媒体会分别标注来源；当前原始链接不等于历史快照。恢复范围取决于可访问资料，时间按发帖时间排列。"}
    if is_instagram(store.handle):
        manifest["scope_note"] = "Instagram 仅恢复公开历史快照中可核实归属的帖子和媒体。没有留下可访问存档的已删除内容无法恢复；不代表全部发帖，也不判断帖子当前是否已删除。未知发帖日期单独列出。"
    last = manifest['last_run']
    counts['text_recovery_pending'] = int(last.get('post_recovery',{}).get('pending',0))
    from shiguangji.storage.recovery_report import report
    manifest['recovery_report'] = report(posts,store.db.execute('SELECT original,status FROM captures'))
    counts.update({k: last['scope'][k] for k in ('identity_pending', 'alias_search_pending', 'local_alias_pending')
                   if k in last.get('scope', {})})
    manifest['run_id'] = last.get('run_id', '')
    manifest['task_summary'] = summary(manifest, running=status == 'running')
    hashes = publish_manifest(store.folder, manifest, offline=full)
    if not full:
        return manifest
    captures = [dict(r) for r in store.db.execute("SELECT * FROM captures ORDER BY timestamp,original")]
    export_offline(store.folder, manifest, captures, known_hashes=hashes)
    return manifest


def _write_post_file(item):
    dest, data, existed = item
    if existed:
        publish_if_changed(dest, data, sync=False)
    else:
        dest.write_bytes(data)


def _scan_post_sizes(folder):
    """Collect existing posts/<month>/<id>.txt sizes in a handful of scandir calls."""
    sizes = {}
    posts_root = folder / 'posts'
    if not posts_root.is_dir():
        return sizes
    stack = [(posts_root, 'posts')]
    while stack:
        current, prefix = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    rel = f'{prefix}/{entry.name}'
                    if entry.is_dir(follow_symlinks=False):
                        stack.append((Path(entry.path), rel))
                    elif entry.is_file(follow_symlinks=False):
                        sizes[rel] = entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
    return sizes


def export_offline(folder, manifest, captures=None, *, known_hashes=None):
    folder = Path(folder)
    posts, errors = manifest['posts'], manifest.get('errors', [])
    prev_files = read_json(folder / 'generation.json').get('files', {})
    if not isinstance(prev_files, dict):
        prev_files = {}
    existing_post_sizes = _scan_post_sizes(folder)
    gen_files = dict(known_hashes or {})

    def _emit(name, data):
        digest_hex = hashlib.sha256(data).hexdigest()
        dest = folder / name
        if not (prev_files.get(name) == digest_hex and dest.is_file() and dest.stat().st_size == len(data)):
            publish_if_changed(dest, data, sync=False)
        gen_files[name] = digest_hex

    _emit("posts.jsonl", ''.join(json.dumps(p, ensure_ascii=False) + '\n' for p in posts).encode('utf-8'))
    pending_writes = []
    needed_dirs = set()
    for p in posts:
        month = p["created_at"][:7].replace("-", "/") if p["created_at"] else "unknown-date"
        rel = f"posts/{month}/{p['id']}.txt"
        content = (
            f"@{p['username']}\n发帖时间（UTC）：{p['created_at'] or '未知'}\n时间来源：{p['date_source']}\n{p['url']}\n\n"
            f"{p['text'] or '[未恢复正文]'}\n\n" + "\n".join(m.get("path") or m["urls"][0] for m in p["media"])
        ).encode('utf-8')
        sha = hashlib.sha256(content).hexdigest()
        gen_files[rel] = sha
        old_size = existing_post_sizes.get(rel)
        if old_size == len(content) and prev_files.get(rel) == sha:
            continue
        dest = folder / rel
        if old_size is None:
            needed_dirs.add(dest.parent)
        pending_writes.append((dest, content, old_size is not None))
    for directory in needed_dirs:
        directory.mkdir(parents=True, exist_ok=True)
    if len(pending_writes) > 32:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(_write_post_file, pending_writes))
    else:
        for item in pending_writes:
            _write_post_file(item)

    csv_data = io.StringIO(newline='')
    writer = csv.writer(csv_data)
    writer.writerow(["id", "username", "created_at_utc", "date_source", "text", "url", "media_saved", "media_missing"])
    for p in posts:
        cells = [p["id"], p["username"], p["created_at"], p["date_source"], p["text"], p["url"], sum(m["status"] == "saved" for m in p["media"]), sum(m["status"] != "saved" for m in p["media"])]
        writer.writerow(["'" + c if isinstance(c, str) and c.startswith(("=", "+", "-", "@", "\t", "\r")) else c for c in cells])
    _emit("posts.csv", csv_data.getvalue().encode('utf-8-sig'))
    missing = [{"post_id": p["id"], **m} for p in posts for m in p["media"] if m["status"] != "saved"]
    _emit("missing-media.json", json.dumps(missing, ensure_ascii=False, indent=2).encode('utf-8'))
    _emit("errors.json", json.dumps(errors, ensure_ascii=False, indent=2).encode('utf-8'))
    if captures is not None:
        _emit("captures.json", json.dumps(captures, ensure_ascii=False, indent=2).encode('utf-8'))
    elif (folder / "captures.json").is_file() and "captures.json" not in gen_files:
        gen_files["captures.json"] = hashlib.sha256((folder / "captures.json").read_bytes()).hexdigest()
    readme_dest = folder / "说明.txt"
    if not (prev_files.get("说明.txt") == _README_SHA and readme_dest.is_file() and readme_dest.stat().st_size == len(_README_TEXT)):
        publish_if_changed(readme_dest, _README_TEXT, sync=False)
    gen_files["说明.txt"] = _README_SHA

    for name in ('manifest.json', 'data.js', 'index.html', 'gallery.js', 'style.css'):
        if name not in gen_files and (folder / name).is_file():
            gen_files[name] = hashlib.sha256((folder / name).read_bytes()).hexdigest()

    # Commit marker written last with sync=True; readers can identify the exact exported set.
    generation = {'schema': 2, 'files': gen_files}
    write_json(folder / 'generation.json', generation, indent=2)
    return generation


def make_zip(folder):
    with collection_lock(folder):
        return _make_zip_locked(folder)

def _iter_files_fast(folder: Path):
    """Walk all files under folder using os.scandir (much faster than Path.rglob on Windows)."""
    result = []
    stack = [(folder, '')]
    while stack:
        cur, rel_prefix = stack.pop()
        try:
            with os.scandir(cur) as entries:
                for entry in entries:
                    rel = f'{rel_prefix}{entry.name}'
                    if entry.is_dir(follow_symlinks=False):
                        stack.append((Path(entry.path), f'{rel}/'))
                    elif entry.is_file(follow_symlinks=False):
                        result.append((rel, Path(entry.path), entry.stat(follow_symlinks=False).st_size))
        except OSError:
            continue
    result.sort(key=lambda item: item[0])
    return result


_STORED_MEDIA_SUFFIXES = {'.jpg', '.jpeg', '.png', '.gif', '.mp4', '.webm', '.webp', '.avif', '.mov'}


def _make_zip_locked(folder):
    from shiguangji.storage.compressed_files import open_stored
    import shutil
    folder = Path(folder)
    files = _iter_files_fast(folder)
    require_space(folder, sum(sz for _, _, sz in files))
    manifest_bytes = (folder / 'manifest.json').read_bytes()
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    generation = read_json(folder / 'generation.json')
    if (generation.get('schema') == 2 and isinstance(generation.get('files'), dict)
            and generation['files'].get('manifest.json') == manifest_sha
            and all((folder / name).is_file() for name in ('data.js', 'index.html', 'posts.jsonl', 'posts.csv'))):
        pass
    else:
        manifest = json.loads(manifest_bytes)
        hashes = publish_manifest(folder, manifest)
        generation = export_offline(folder, manifest, known_hashes=hashes)
        manifest_sha = hashes['manifest.json']
        files = _iter_files_fast(folder)
    target = folder.parent / (folder.name + "-合集.zip")
    temp = target.with_suffix(".zip.part")
    try:
        with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True) as z:
            for relative, path, _ in files:
                if relative.startswith('.hls-cache/') or (relative.startswith('posts/') and relative not in generation['files']):
                    continue
                if path.name not in {'summary.json', '.network-retry.json'} and path.suffix.lower() not in {".part", ".tmp", ".sqlite", ".bak", ".lock"}:
                    if relative.startswith('raw/') and path.name.endswith('.txt.gz'):
                        logical = path.with_suffix('')
                        if logical.exists():
                            continue
                        info = zipfile.ZipInfo(folder.name + '/' + logical.relative_to(folder).as_posix())
                        info.compress_type = zipfile.ZIP_DEFLATED
                        with open_stored(logical) as reader, z.open(info, 'w', force_zip64=True) as writer:
                            shutil.copyfileobj(reader, writer, 1024 * 1024)
                        continue
                    compression = zipfile.ZIP_STORED if path.suffix.lower() in _STORED_MEDIA_SUFFIXES else zipfile.ZIP_DEFLATED
                    z.write(path, arcname=folder.name + "/" + relative, compress_type=compression)
        replace_file(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    write_json(target.with_suffix(".zip.json"), {
        "manifest_sha256": manifest_sha,
        "zip_bytes": target.stat().st_size, "zip_mtime_ns": target.stat().st_mtime_ns,
    }, indent=2)
    return target

def zip_is_current(folder, manifest_bytes=None, manifest_sha256=None):
    """A surviving older ZIP must never be offered as the latest export."""
    folder = Path(folder)
    target = folder.parent / (folder.name + "-合集.zip")
    try:
        state = json.loads(target.with_suffix(".zip.json").read_text(encoding="utf-8"))
        stat = target.stat()
        return (state["zip_bytes"] == stat.st_size and state["zip_mtime_ns"] == stat.st_mtime_ns
                and state["manifest_sha256"] == (manifest_sha256 or hashlib.sha256(manifest_bytes if manifest_bytes is not None else (folder / "manifest.json").read_bytes()).hexdigest()))
    except (OSError, ValueError, KeyError, TypeError):
        return False
