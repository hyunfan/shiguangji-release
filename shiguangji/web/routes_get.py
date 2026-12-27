"""GET routes. Each handler is ``handler(h, env, path)`` and writes its own response.

``env`` is the application module; see ``shiguangji.web``.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import parse_qs, urlsplit
import zipfile

from shiguangji.core.app_version import VERSION
from shiguangji.platforms.platform_accounts import account_info, collection_key as username
from shiguangji.storage.collection_export import zip_is_current
from shiguangji.storage.collection_reader import post_page, read_document, read_summary
from shiguangji.storage.media_hub import build_media_hub_zip, query_media_hub
from shiguangji.storage.recent_new_files import dedupe_new_files, read_recent_new_files, read_recent_saved_media, recent_new_files_count
from shiguangji.storage.storage_policy import settings as storage_settings
from shiguangji.system.reliability import settings as reliability_settings
from shiguangji.tasks.task_status import collection_summary
from shiguangji.web.files import STATIC_FILES, collection_file

CAPABILITIES = ["reliability", "repair", "force_recheck", "restart_recovery", "multi_source", "post_discovery",
                "bounded_batches", "auto_batches", "delete_collection", "prevent_sleep", "account_identity", "task_history"]
LATER_CAPABILITIES = ['auto_alias_search', 'task_status', 'task_queue', 'instagram', 'post_pagination', 'new_files_viewer', 'recent_new_files', 'recent_saved_media', 'download_new_files', 'media_hub']


def query(h):
    return {k: v[-1] for k, v in parse_qs(urlsplit(h.path).query).items()}


def state(h, env, path):
    tasks = env.TASKS
    with tasks.lock:
        tasks.refresh_external_job()
        capabilities = list(CAPABILITIES)
        if env.protocol_available(env.ROOT):
            capabilities.append("desktop_launcher")
        if os.name == "nt" and hasattr(os, "startfile"):
            capabilities.append("open_folder")
        identity = env.identity_snapshot(tasks.base, tasks.job['username']) if tasks.job.get('username') else {}
        alias = tasks.job.get('alias_discovery', {}) if tasks.job.get('running') and tasks.job.get('stage') == 'identity_search' else identity.get('search') or tasks.job.get('alias_discovery', {})
        job = {**tasks.job, **account_info(tasks.job.get('username','')), 'identity': identity, 'task_summary': tasks.reconcile_summary(env.task_summary(tasks.job, alias=alias))}
        live_handle = tasks.job.get('username', '') if tasks.job.get('running') else ''
        live_items = tasks.job.get('new_files_list') or ()
        return h.json({"app": "x-wayback-library", "version": VERSION, "capabilities": capabilities + LATER_CAPABILITIES, "token": env.TOKEN, "job": job, "queue": tasks.task_queue().public(), "stages": {**env.STAGES,'backup':env.STABILITY_STAGE}, "data_dir": str(tasks.base),
                       'health':tasks.health_snapshot(), 'guard':env.guard_status(env.ROOT,h.server.server_address[1]), 'reliability':reliability_settings(tasks.base),
                       'cloud_backup':env.CLOUD.snapshot() if env.CLOUD else None, 'storage':env.storage_service().snapshot(),
                       'recent_new_files_count': recent_new_files_count(tasks.base, live_handle=live_handle, live_items=live_items)})


def recent_new_files(h, env, path):
    tasks = env.TASKS
    with tasks.lock:
        live_handle = tasks.job.get('username', '') if tasks.job.get('running') else ''
        live_items = list(tasks.job.get('new_files_list') or ())
    return h.json(read_recent_new_files(tasks.base, live_handle=live_handle, live_items=live_items))


def recent_saved_media(h, env, path):
    return h.json(read_recent_saved_media(env.TASKS.base))


def media_hub(h, env, path):
    return h.json(query_media_hub(env.TASKS.base, query(h)))


def media_hub_export(h, env, path):
    params = query(h)
    tmp_path = None
    try:
        tmp_path, added, _ = build_media_hub_zip(
            env.TASKS.base,
            params,
            collection_file_fn=collection_file,
            open_media_fn=env.open_media,
        )
        if tmp_path is None or not added:
            return h.json({'error': '当前筛选条件下没有可导出的媒体文件。'}, 404)
        acct = (params.get('account') or 'all').strip()
        safe_acct = username(acct) if acct and acct.lower() != 'all' else 'all'
        zip_name = f'shiguangji-hub-{safe_acct}.zip'
        return h.file(tmp_path, attachment=zip_name, mime='application/zip')
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def download_new_files(h, env, path):
    tasks = env.TASKS
    params = query(h)
    mode = params.get('mode', 'single')
    kind_filter = params.get('kind', 'all')
    account_filter = params.get('account', 'all')
    entries = []
    if mode == 'recent':
        with tasks.lock:
            live_handle = tasks.job.get('username', '') if tasks.job.get('running') else ''
            live_items = list(tasks.job.get('new_files_list') or ())
        data = read_recent_new_files(tasks.base, live_handle=live_handle, live_items=live_items, limit=300)
        entries = [(it['handle'], it) for it in data['items']]
        zip_name = 'shiguangji-recent-new-files.zip'
    elif mode == 'saved':
        data = read_recent_saved_media(tasks.base, limit=150)
        entries = [(it['handle'], it) for it in data['items']]
        zip_name = 'shiguangji-recent-saved-media.zip'
    else:
        handle = username(params.get('handle', ''))
        with tasks.lock:
            if tasks.job.get('username') == handle and tasks.job.get('new_files_list'):
                raw_items = list(tasks.job.get('new_files_list') or ())
            else:
                target = tasks.base / handle / 'manifest.json'
                if not target.is_file():
                    return h.json({'error': '未找到该合集。'}, 404)
                raw_items = list((read_summary(target.parent).get('last_run') or {}).get('new_media_files') or ())
        entries = [(it['handle'], it) for it in dedupe_new_files(handle, raw_items)]
        zip_name = f'{handle}-new-files.zip'
    if account_filter != 'all':
        wanted_acct = username(account_filter)
        entries = [(hdl, it) for hdl, it in entries if hdl == wanted_acct]
    if kind_filter == 'video':
        entries = [(hdl, it) for hdl, it in entries if it.get('kind') == 'video']
    elif kind_filter == 'image':
        entries = [(hdl, it) for hdl, it in entries if it.get('kind') != 'video']
    if not entries:
        return h.json({'error': '当前筛选下没有可打包的新增文件。'}, 404)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(prefix='sgj-new-', suffix='.zip', delete=False) as tmp:
            tmp_path = Path(tmp.name)
        added, used_names, total_bytes = 0, set(), 0
        with zipfile.ZipFile(tmp_path, 'w', compression=zipfile.ZIP_STORED) as archive:
            for hdl, it in entries[:300]:
                rel = it.get('path', '')
                if not isinstance(rel, str) or not rel.startswith('media/') or '\\' in rel or any(p in {'', '.', '..'} for p in rel.split('/')):
                    continue
                disk_file = collection_file(tasks.base, f'{hdl}/{rel}')
                arc_base = f'{hdl}/{Path(rel).name}' if mode in {'recent', 'saved'} else Path(rel).name
                arc_name = arc_base
                suffix_n = 2
                p_arc = Path(arc_base)
                while arc_name in used_names:
                    arc_name = p_arc.with_name(f'{p_arc.stem}_{suffix_n}{p_arc.suffix}').as_posix()
                    suffix_n += 1
                if disk_file is not None and disk_file.is_file():
                    sz = disk_file.stat().st_size
                    if total_bytes + sz > 1024 * 1024 * 1024:
                        break
                    archive.write(disk_file, arc_name)
                    used_names.add(arc_name)
                    total_bytes += sz
                    added += 1
                else:
                    try:
                        with env.open_media(tasks.base, hdl, rel) as (cached, record, _):
                            sz = int(record.get('bytes') or cached.stat().st_size)
                            if total_bytes + sz > 1024 * 1024 * 1024:
                                break
                            archive.write(cached, arc_name)
                            used_names.add(arc_name)
                            total_bytes += sz
                            added += 1
                    except (OSError, ValueError, KeyError):
                        continue
        if not added:
            return h.json({'error': '新增文件均不可读取，无法打包下载。'}, 404)
        return h.file(tmp_path, attachment=zip_name, mime='application/zip')
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def cloud_media(h, env, path):
    parts = path[len('/api/cloud-media/'):].split('/',1)
    if len(parts) != 2:
        return h.json({'error':'媒体地址无效。'},400)
    try:
        with env.open_media(env.TASKS.base,username(parts[0]),parts[1]) as (cached,record,_):
            return h.file(cached,mime=record['mime'])
    except (OSError,ValueError,KeyError) as error:
        return h.json({'error':str(error)},503)


def history(h, env, path):
    try:
        return h.json(env.TASKS.history_result(query(h)))
    except ValueError as error:
        return h.json({'error':str(error)}, 400)


def identity(h, env, path):
    return h.json(env.identity_snapshot(env.TASKS.base, username(path.rsplit("/", 1)[1])))


def collection_entry(env, folder, *, summary_doc=None, ident=None):
    tasks = env.TASKS
    m = summary_doc if summary_doc is not None else read_summary(folder)
    key = username(m['username'])
    busy = tasks.collection_active(m['username'], key)
    if ident is None:
        ident = env.identity_snapshot(tasks.base, key)
    m['identity'] = ident
    entry_summary = tasks.reconcile_summary(collection_summary(m, tasks.job, busy))
    if m["status"] == "running" and not busy:
        m["status"] = "paused"
    last_run = m.get('last_run') if isinstance(m.get('last_run'), dict) else {}
    new_count = int(last_run.get('new_media_total') or len(last_run.get('new_media_files') or []))
    return {
        **account_info(m['username']),
        **{k: m[k] for k in ("username", "status", "updated_at", "counts")},
        'identity': {k: ident[k] for k in ('status', 'user_id', 'aliases', 'search')},
        'task_summary': entry_summary,
        'new_files_count': new_count,
    }


def collections(h, env, path):
    base = env.TASKS.base
    folders = []
    try:
        with os.scandir(base) as entries:
            for e in entries:
                if not e.is_dir(follow_symlinks=False) or e.name.startswith('.'):
                    continue
                folder = Path(e.path)
                mpath = folder / 'manifest.json'
                try:
                    st = mpath.stat()
                except OSError:
                    continue
                folders.append((st.st_mtime_ns, folder))
    except OSError:
        return h.json([])
    folders.sort(key=lambda pair: pair[0], reverse=True)
    ordered_folders = [f for _, f in folders]

    def _safe_summary(folder):
        try:
            return folder, read_summary(folder)
        except (OSError, ValueError, KeyError):
            return folder, None

    if len(ordered_folders) >= 8:
        with ThreadPoolExecutor(max_workers=min(8, len(ordered_folders))) as pool:
            loaded = list(pool.map(_safe_summary, ordered_folders))
    else:
        loaded = [_safe_summary(f) for f in ordered_folders]

    valid = []
    for folder, doc in loaded:
        if doc is None:
            continue
        try:
            key = username(doc['username'])
        except (KeyError, ValueError, TypeError):
            continue
        valid.append((folder, doc, key))

    bulk_ident = None
    if getattr(env.identity_snapshot, '_is_default', False) and hasattr(env, 'identity_snapshots_bulk'):
        try:
            bulk_ident = env.identity_snapshots_bulk(base, [k for _, _, k in valid])
        except Exception:
            bulk_ident = None

    result = []
    for folder, doc, key in valid:
        try:
            ident = bulk_ident.get(key) if bulk_ident is not None else None
            result.append(collection_entry(env, folder, summary_doc=doc, ident=ident))
        except (OSError, ValueError, KeyError):
            continue
    return h.json(result)


def posts(h, env, path):
    handle = username(path.rsplit('/',1)[1])
    if not (env.TASKS.base / handle / 'manifest.json').is_file():
        return h.json({'error':'尚未生成合集。'},404)
    try:
        return h.json(post_page(env.TASKS.base / handle, query(h)))
    except ValueError as error:
        return h.json({'error':str(error)},400)


def collection_etag(m, raw, paginated, flags, identity, outcome):
    return '"' + hashlib.sha256((m['content_revision'].encode() if paginated else raw) + str(flags).encode()
                                + json.dumps([identity, outcome], sort_keys=True).encode()).hexdigest() + '"'


def collection(h, env, path):
    tasks = env.TASKS
    handle = username(path.rsplit("/", 1)[1])
    target = tasks.base / handle / "manifest.json"
    if not target.exists():
        return h.json({"error": "尚未生成合集。"}, 404)
    paginated = parse_qs(urlsplit(h.path).query).get('view') == ['summary']
    if paginated:
        m = read_summary(target.parent)
        raw = None
    else:
        document, raw = read_document(target.parent)
        m = dict(document)
    # Evidence can arrive through another collection after this manifest
    # was exported. Serve the current catalog and invalidate its ETag.
    identity = env.identity_snapshot(tasks.base, handle)
    m['identity'] = identity
    running = tasks.collection_active(handle)
    outcome = tasks.reconcile_summary(collection_summary(m, tasks.job, running))
    interrupted = m.get("status") == "running" and not running
    ready = not running and not interrupted and zip_is_current(tasks.base / handle, raw, manifest_sha256=m.get('content_revision') if paginated else None)
    offline_ready = all((target.parent / name).is_file() for name in ('index.html', 'data.js'))
    zip_on_demand = storage_settings(tasks.base)['zip_on_demand']
    etag = collection_etag(m, raw, paginated, (ready, offline_ready, running, interrupted, zip_on_demand), identity, outcome)
    if h.headers.get("If-None-Match") == etag:
        return h.not_modified(etag)
    if interrupted:
        m["status"] = "paused"
    m.update(zip_ready=ready, zip_on_demand=zip_on_demand, offline_ready=offline_ready, collecting=running, interrupted=interrupted, identity=identity, task_summary=outcome)
    return h.json(m, etag=etag)


def download(h, env, path):
    tasks = env.TASKS
    handle = username(path.rsplit("/", 1)[1])
    if tasks.collection_active(handle):
        return h.json({"error": "合集正在更新，请稍后下载。"}, 409)
    manifest_path = tasks.base / handle / "manifest.json"
    manifest_running = manifest_path.exists() and json.loads(manifest_path.read_text(encoding="utf-8")).get("status") == "running"
    if manifest_running or not zip_is_current(tasks.base / handle):
        return h.json({"error": "ZIP 尚未生成或未包含最新结果，请点击“重新生成 ZIP”。"}, 409)
    return h.file(tasks.base / (handle + "-合集.zip"), attachment=f"{handle}-wayback.zip")


def collection_files(h, env, path):
    rel = path[len("/collections/"):]
    target = collection_file(env.TASKS.base, rel)
    if target is None:
        return h.json({"error": "文件不可访问。"}, 403)
    if not target.is_file() and "/" in rel:
        handle_part, inner = rel.split("/", 1)
        if inner.startswith("media/"):
            try:
                with env.open_media(env.TASKS.base, username(handle_part), inner) as (cached, record, _):
                    return h.file(cached, mime=record["mime"])
            except (OSError, ValueError, KeyError):
                pass
    return h.file(target)


def static(h, env, path):
    filename = "index.html" if path == "/" else path.removeprefix("/static/")
    if filename not in STATIC_FILES:
        return h.json({"error": "未找到页面。"}, 404)
    return h.file(env.ROOT / "static" / filename)


EXACT = {
    "/api/state": state,
    "/api/history": history,
    "/api/collections": collections,
    "/api/recent-new-files": recent_new_files,
    "/api/recent-saved-media": recent_saved_media,
    "/api/download-new-files": download_new_files,
    "/api/media-hub": media_hub,
    "/api/media-hub/export": media_hub_export,
}
# Checked in order after the exact routes; the first matching prefix wins.
PREFIXES = (
    ("/api/cloud-media/", cloud_media),
    ("/api/identity/", identity),
    ("/api/posts/", posts),
    ("/api/collection/", collection),
    ("/download/", download),
    ("/collections/", collection_files),
)


def route(path):
    if path in EXACT:
        return EXACT[path]
    for prefix, handler in PREFIXES:
        if path.startswith(prefix):
            return handler
    return static
