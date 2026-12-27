"""Wayback indexing, checkpoints, media downloads, and offline export."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit
from shiguangji.collect.run_budget import RunBudget, RunLimit
from shiguangji.core.archive_support import (DATA, HOSTS, PARSER_CACHE_VERSION, SECONDARY_HOSTS, age_seconds, media_context,
    missing_cache_valid, neighboring_handle, now, raw_snapshot_name, replay)
from shiguangji.core.archive_support import INDEX_POLICY_VERSION, write_json  # noqa: F401
from shiguangji.core.atomic_io import temporary_lock
from shiguangji.core.core_errors import ArchiveError, Cancelled, failure_kind
from shiguangji.media.media_files import media_destination, saved_file_valid
from shiguangji.media.media_files import media_extension  # noqa: F401
from shiguangji.media.media_inventory import new_media_records, reuse_sibling_video, video_identity
from shiguangji.platforms.account_identity import Catalog, revision, search_handles
from shiguangji.platforms.extractor import belongs, blank_post, extract, image_stem, media_item, merge_post, post_id
from shiguangji.sources.archive_http import Client, corrupt_page, media_search_prefix, video_search_prefix
from shiguangji.sources.archive_http import archive_only, decode_page, parse_cdx, validate_replay_target  # noqa: F401
from shiguangji.sources.retry_policy import DeferredRequest, RetryPolicy
from shiguangji.storage import compressed_files as raw_files
from shiguangji.storage.cloud_offload import cloud_offloaded_valid
from shiguangji.storage.collection_export import export_collection
from shiguangji.storage.collection_export import make_zip, zip_is_current  # noqa: F401
from shiguangji.storage.collection_lock import collection_lock
from shiguangji.storage.collection_store import Store
from shiguangji.storage.storage_guard import StorageLow, require_space, rotate_log


class _MediaAttempt:
    """Download attempts for one media item; each replay URL is requested at most once."""
    def __init__(self, collector, post, item, saved, max_bytes):
        self.collector, self.post, self.item, self.saved, self.max_bytes = collector, post, item, saved, max_bytes
        self.tried, self.failures = set(), []

    def __call__(self, url):
        if url in self.tried:
            return False
        self.tried.add(url)
        p, m, collector = self.post, self.item, self.collector
        m["attempts"] = m.get("attempts", 0) + 1
        try:
            result = collector.client.download(url, media_destination(collector.folder, p, m), self.max_bytes)
            m.update(status="saved", path=result["file"].relative_to(collector.folder).as_posix(),
                     bytes=result["bytes"], sha256=result["sha256"], archive_url=result["archive_url"],
                     error="", error_kind="", checked_at=now())
            self.saved[m["key"]] = dict(m)
            collector.mark_saved(m)
            return True
        except ArchiveError as e:
            self.failures.append((failure_kind(e), str(e)))
            return False


class Collector:
    def __init__(self, handle, options=None, progress=lambda **k: None, stop=None, base=DATA, client=None):
        self.handle, self.options = handle, options or {}
        self.budget = RunBudget(self.options.get('max_minutes', 10), self.options.get('max_requests', 200))
        self.progress_callback, self.stop = progress, stop or threading.Event()
        self._log_lock = threading.RLock()
        self.client = client or Client(self.stop, self.log, self.options.get("proxy", ""), budget=self.budget)
        with collection_lock(Path(base) / handle):
            self.store = Store(Path(base) / handle, handle)
        self.folder = self.store.folder
        try:
            self.retry_policy = RetryPolicy(self.folder / '.network-retry.json',
                force_run=(self.options.get('_run_id') or now()) if self.options.get('force_recheck') else '')
            self.client.retry_policy = self.retry_policy
            self.identities = Catalog(base)
            self.store.identity_catalog = self.identities
            self.identity = self.identities.snapshot(handle)
            self.index_expected = len(HOSTS) * len(search_handles(self.identity))
            self.errors, self.index_ok, self.processed = [], 0, 0
            self.last_checkpoint, self.checkpoint_deferred, self.started = 0, False, time.monotonic()
            self.run_info = {"cached_missing": 0, "force_recheck": bool(self.options.get("force_recheck")),
                             'run_id': self.options.get('_run_id', ''),
                             'options': {k: self.options[k] for k in ('mode', 'multi_source', 'common_crawl',
                                        'public_mirrors', 'max_pages') if k in self.options}}
            self.local_alias_pending = self.alias_search_pending = False
            self.resource_captures, self.neighbor_handles = set(), set()
            posts = self.store.posts()
            self.original_paths = {m.get('path') for p in posts for m in p['media'] if self.media_saved(m)}
            if self.options.get('mode') not in {'repair', 'rescue'}:
                self.run_info['discovery'] = {
                    'posts_before': len(posts), 'text_before': sum(bool(p['text']) for p in posts),
                    'captures_before': self.store.db.execute('SELECT COUNT(*) FROM captures').fetchone()[0],
                    'resource_captures': 0, 'queried_hosts': 0, 'failed_hosts': 0}
        except BaseException:
            self.store.close()
            raise

    def identity_check(self):
        self.client.check()
        self.budget.before_work()

    def identity_pending(self):
        identity = self.identities.snapshot(self.handle)
        aliases = [a['username'] for a in identity['aliases'] if a['state'] in {'verified', 'reused'}]
        return bool(aliases and (revision(identity) != self.setting('parsed_identity') or any(
            not self.store.db.execute("SELECT 1 FROM queries WHERE url=? AND error=''", (f"twitter.com/{h}",)).fetchone()
            for h in aliases)))

    def parse_capture(self, raw, url, timestamp, raw_name, stat=None):
        self.identities.record(self.handle, raw_name, raw, timestamp, url, stat)
        self.identity = self.identities.snapshot(self.handle)
        result, anchor = [], self.identity['user_id']
        for handle in search_handles(self.identity):
            for post in extract(raw, url, timestamp, handle):
                ids = set(post.get('author_ids', []))
                if handle != self.handle:
                    alias = next(a for a in self.identity['aliases'] if a['username'] == handle)
                    if alias['state'] not in {'verified', 'reused'} or not anchor or ids != {anchor}:
                        continue
                elif anchor and ids and ids != {anchor}:
                    continue
                result.append(post)
        return result

    def progress(self, **updates):
        updates['batch'] = self.budget.snapshot()
        self.progress_callback(**updates)

    def mark_saved(self, item, local=False):
        if item.get('path') and item['path'] not in self.original_paths:
            self.budget.saved(item['path'], local=local)

    def setting(self, key, value=None):
        if value is not None:
            with self.store.db:
                self.store.db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (key, value))
            return value
        row = self.store.db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return row[0] if row else ''

    def ordered_posts(self, phase):
        posts, previous = self.store.posts(), self.setting('batch_cursor_' + phase)
        for index, post in enumerate(posts):
            if post['id'] == previous:
                return posts[index + 1:] + posts[:index + 1]
        return posts

    def visit_post(self, phase, post):
        self.budget.before_work()
        self.setting('batch_cursor_' + phase, post['id'])

    def log(self, message):
        with self._log_lock:
            try:
                rotate_log(self.folder / 'run-log.jsonl')
                with (self.folder / "run-log.jsonl").open("a", encoding="utf-8") as log:
                    log.write(json.dumps({"time": now(), "text": message}, ensure_ascii=False) + "\n")
            except OSError as error:
                if not temporary_lock(error):
                    raise
                self.run_info['log_entries_ui_only'] = self.run_info.get('log_entries_ui_only', 0) + 1
        self.progress(message=message)

    def issue(self, stage, source, error):
        entry = {"stage": stage, "source": source, "error": str(error)}
        if entry not in self.errors:
            self.errors.append(entry)
        self.log(f"{stage}：{error}")

    def checkpoint(self, status):
        if status == "running" and time.monotonic() - self.last_checkpoint < 12:
            return
        self.last_checkpoint = time.monotonic()
        self.run_info['retry_policy'] = self.retry_policy.snapshot()
        self.progress(retry_policy=self.run_info['retry_policy'])
        self.clear_resolved_errors()
        self.run_info.update(network_requests=getattr(self.client, "requests", None),
                             elapsed_seconds=round(time.monotonic() - self.started, 2),
                             batch=self.budget.snapshot(),
                             scope={'identity_pending': int(self.identity_pending()),
                                    'alias_search_pending': int(self.alias_search_pending),
                                    'local_alias_pending': int(self.local_alias_pending)})
        posts = self.store.posts()
        if 'discovery' in self.run_info:
            info = self.run_info['discovery']
            info.update(posts_after=len(posts), text_after=sum(bool(p['text']) for p in posts),
                        captures_after=self.store.db.execute('SELECT COUNT(*) FROM captures').fetchone()[0],
                        resource_captures=len(self.resource_captures),
                        nearby_handles=sorted(self.neighbor_handles)[:3] if not posts else [])
            info.update(new_posts=max(0, info['posts_after'] - info['posts_before']),
                        new_text=max(0, info['text_after'] - info['text_before']))
        new_files = new_media_records(posts, self.budget.saved_order, reused_paths=self.budget.reused_paths) if self.budget.saved_paths else []
        new_total = len(self.budget.saved_paths)
        self.run_info['new_media_files'] = new_files
        self.run_info['new_media_total'] = new_total
        try:
            manifest = export_collection(self.store, status, self.errors,
                                         full=status != "running" and self.budget.code != 'storage_low' and not self.options.get('_defer_offline_export'),
                                         run_info=self.run_info, posts=posts)
        except OSError as error:
            if status != 'running' or not temporary_lock(error):
                raise
            self.run_info['deferred_checkpoints'] = self.run_info.get('deferred_checkpoints', 0) + 1
            if not self.checkpoint_deferred:
                self.checkpoint_deferred = True
                self.log('进度展示文件暂被占用，下载记录已保存在数据库；继续下载，稍后重试更新页面。')
            return
        if self.checkpoint_deferred:
            self.checkpoint_deferred = False
            self.log('进度展示文件已恢复保存。')
        self.progress(counts={**manifest['counts'], 'hls_segments': int(self.setting('hls_segments') or 0),
                              'identity_pending': int(self.identity_pending()),
                              'alias_search_pending': int(self.alias_search_pending),
                              'alias_search_checked': int(self.identities.search_report(self.handle).get('checked', 0)),
                              'local_alias_pending': int(self.local_alias_pending),
                              'local_alias_checked': int(self.setting('local_alias_checked') or 0)},
                      new_files_list=new_files, new_files_total=new_total)

    def clear_resolved_errors(self):
        self.errors = [e for e in self.errors if e["stage"] != "快照读取失败"
                       or self.store.db.execute("SELECT 1 FROM captures WHERE original=? AND status!='done' LIMIT 1", (e["source"],)).fetchone()]

    def repair_cache(self):
        """Reparse once after parser upgrades, then reuse unchanged local cache checks."""
        damaged = reparsed = reused = 0
        self.identity = self.identities.snapshot(self.handle)
        parsed_revision = revision(self.identity)
        identity_changed = parsed_revision != self.setting("parsed_identity")
        rows = self.store.db.execute("SELECT * FROM captures WHERE status='done'").fetchall()
        raw_checks = {r[0]: (r[1], r[2], r[3]) for r in self.store.db.execute("SELECT name,size,mtime_ns,parser_version FROM raw_checks")}
        raw_dir, phys_mtime = self.folder / "raw", {}
        if raw_dir.is_dir():
            try:
                with os.scandir(raw_dir) as entries:
                    for e in entries:
                        if not e.is_file(follow_symlinks=False):
                            continue
                        if e.name.endswith(".txt"):
                            phys_mtime[e.name] = (e.stat(follow_symlinks=False).st_mtime_ns, False)
                        elif e.name.endswith(".txt.gz") and e.name[:-3] not in phys_mtime:
                            phys_mtime[e.name[:-3]] = (e.stat(follow_symlinks=False).st_mtime_ns, True)
            except OSError:
                pass
        for number, row in enumerate(rows, 1):
            self.client.check()
            if number == len(rows) or number % 50 == 1:
                self.progress(completed=number, total=len(rows))
            raw_name = raw_snapshot_name(row["timestamp"], row["original"])
            if raw_name not in phys_mtime:
                continue
            raw_path = raw_dir / raw_name
            try:
                mt, is_gz = phys_mtime[raw_name]
                checked = raw_checks.get(raw_name)
                if not identity_changed and checked and checked[1] == mt and checked[2] == PARSER_CACHE_VERSION and (is_gz or raw_path.stat().st_size == checked[0]):
                    reused += 1
                    continue
                stat = raw_files.logical_stat(raw_path)
                if not identity_changed and checked == (stat.st_size, stat.st_mtime_ns, PARSER_CACHE_VERSION):
                    reused += 1
                    continue
                raw = raw_files.read_text(raw_path)
            except (OSError, ValueError, EOFError) as error:
                self.store.db.execute("UPDATE captures SET status='pending',error=? WHERE timestamp=? AND original=?", ('本地网页损坏，需重新读取。', row['timestamp'], row['original']))
                self.issue('缓存读取失败', row['original'], error)
                damaged += 1
                continue
            if corrupt_page(raw):
                self.store.db.execute("UPDATE captures SET status='pending',error=? WHERE timestamp=? AND original=?", ("旧版缓存未正确解压，需要重新读取。", row["timestamp"], row["original"]))
                damaged += 1
            else:
                try:
                    self.store.put_posts(self.parse_capture(raw, row["original"], row["timestamp"], raw_name, stat))
                    self.store.db.execute("INSERT OR REPLACE INTO raw_checks VALUES(?,?,?,?)", (raw_name, stat.st_size, stat.st_mtime_ns, PARSER_CACHE_VERSION))
                    reparsed += 1
                except (ValueError, RecursionError) as error:
                    self.issue("缓存解析失败", row['original'], error)
            if number % 100 == 0:
                self.run_info.update(cache_reparsed=reparsed, cache_reused=reused)
                self.log(f"重新检查本地快照 {number}/{len(rows)}，已用新版解析器处理 {reparsed} 份。")
                self.checkpoint('running')
        self.store.db.commit()
        reused_siblings = upgraded_hls = 0
        for p in self.store.posts():
            updated = False
            for m in p["media"]:
                if m.get("checked_at") and "checked_context" not in m:
                    m["checked_context"], updated = media_context(p, m), True
                if m["kind"] == "hls" and m.get("status") != "saved" and m.get("error_kind") == "unsupported_hls":
                    m.update(error_kind="hls_pending", error="发现 HLS 播放列表，多源恢复阶段将检查并合并完整分片。")
                    if "recovery_checks" in m:
                        m["recovery_checks"] = [c for c in m["recovery_checks"] if not (c.get("source") == "hls" and c.get("status") == "unsupported")]
                    m.pop("recovery_checked_at", None)
                    m.pop("recovery_context", None)
                    upgraded_hls += 1
                    updated = True
                if m.get("reference_only"):
                    continue
                variants = list(m["urls"])
                for url in list(m["urls"]):
                    if normalized := media_item(url):
                        variants.extend(normalized["urls"])
                        if m["key"] != normalized["key"]:
                            m["key"], updated = normalized["key"], True
                if m["urls"] != (deduped := list(dict.fromkeys(variants))):
                    m["urls"], updated = deduped, True
            for m in p["media"]:
                if self._reuse_saved_sibling_video(p, m):
                    reused_siblings += 1
                    updated = True
            if updated:
                self.store.save_post(p)
        self.setting("parsed_identity", parsed_revision)
        self.run_info.update(cache_reparsed=reparsed, cache_reused=reused, reused_siblings=reused_siblings, upgraded_hls=upgraded_hls)
        extra = (f"；复用同视频已存文件 {reused_siblings} 项" if reused_siblings else "") + (f"；激活旧版 HLS 待恢复 {upgraded_hls} 项" if upgraded_hls else "")
        self.log(f"缓存检查完成：重解析 {reparsed} 份，复用 {reused} 份；{damaged} 份损坏快照需要重新读取{extra}。")

    def _record_cdx_records(self, records, handle, handles, index_url=None, next_key=""):
        self.neighbor_handles.update(c for r in records if (c := neighboring_handle(r.get('original'), handle)))
        self.resource_captures.update((r['timestamp'], r['original']) for r in records if r.get('statuscode') == '-' and belongs(r['original'], handle))
        self.store.add_captures(records, index_url=index_url, next_key=next_key, handles=handles)
        self.progress(captures=self.store.db.execute("SELECT COUNT(*) FROM captures").fetchone()[0])

    def index(self):
        for row in self.store.db.execute('SELECT updated FROM index_progress').fetchall():
            try:
                age = age_seconds(row[0])
            except (TypeError, ValueError):
                age = 8 * 86400
            if not 0 <= age < 7 * 86400:
                self.store.db.execute('DELETE FROM index_progress')
                self.store.db.commit()
                self.log('旧索引续页记录已超过 7 天，将重新检索；已保存的帖子和媒体仍会复用。')
                break
        self.identity = self.identities.snapshot(self.handle)
        handles = search_handles(self.identity)
        self.index_expected = len(HOSTS) * len(handles)
        for handle in handles:
            for host in HOSTS:
                self.client.check()
                url = f"{host}/{handle}"
                checkpoint = self.store.db.execute("SELECT resume_key,completed FROM index_progress WHERE url=?", (url,)).fetchone()
                if checkpoint and checkpoint['completed']:
                    self.index_ok += 1
                    self.log(f"复用本轮已完成的 {host} 索引。")
                    continue
                is_secondary = host in SECONDARY_HOSTS
                if is_secondary and not self.retry_policy.host_allowed("web.archive.org"):
                    self.log(f"Wayback 处于冷却期，跳过低频镜像域名 {host}。")
                    continue
                self.log(f"检索 @{handle} 在 {host} 的历史页面…")
                if (discovery := self.run_info.get('discovery')) is not None:
                    discovery['queried_hosts'] += 1
                saved_attempts = getattr(self.client, "attempts", None)
                saved_host_state = None
                if is_secondary:
                    if isinstance(saved_attempts, int) and saved_attempts > 1:
                        self.client.attempts = 1
                    hosts_map = getattr(self.retry_policy, "data", {}).get("hosts")
                    if isinstance(hosts_map, dict) and "web.archive.org" in hosts_map:
                        saved_host_state = dict(hosts_map["web.archive.org"])
                    elif isinstance(hosts_map, dict):
                        saved_host_state = False
                try:
                    if hasattr(self.client, "cdx_pages"):
                        resume = checkpoint['resume_key'] if checkpoint else ""
                        if resume:
                            self.log("从上次已保存的索引页继续。")
                        for attempt in range(2):
                            try:
                                for records, next_key in self.client.cdx_pages(url, "prefix", resume=resume):
                                    self._record_cdx_records(records, handle, handles, index_url=url, next_key=next_key)
                                    self.checkpoint('running')
                                break
                            except ArchiveError as error:
                                if attempt == 0 and resume and '400' in str(error):
                                    resume = ''
                                    self.store.db.execute('DELETE FROM index_progress WHERE url=?', (url,))
                                    self.store.db.commit()
                                    self.log('服务不再接受旧续页标记，正在安全地重查该域名索引。')
                                else:
                                    raise
                    else:
                        for records in self.client.cdx(url, "prefix"):
                            self._record_cdx_records(records, handle, handles)
                    self.index_ok += 1
                    self.store.db.execute("INSERT OR REPLACE INTO queries VALUES(?,?,?)", (url, now(), ""))
                except ArchiveError as e:
                    if is_secondary and saved_host_state is not None:
                        hosts_map = getattr(self.retry_policy, "data", {}).get("hosts")
                        if isinstance(hosts_map, dict):
                            if saved_host_state is False:
                                hosts_map.pop("web.archive.org", None)
                            else:
                                hosts_map["web.archive.org"] = saved_host_state
                    if discovery is not None:
                        discovery['failed_hosts'] += 1
                    self.issue("索引失败", url, e)
                    self.store.db.execute("INSERT OR REPLACE INTO queries VALUES(?,?,?)", (url, now(), str(e)))
                finally:
                    if is_secondary and saved_attempts is not None:
                        self.client.attempts = saved_attempts
                self.store.db.commit()
        if self.index_ok == self.index_expected:
            self.store.db.execute('DELETE FROM index_progress')
            self.store.db.commit()

    def _ingest_snapshot(self, r, raw, raw_folder):
        if corrupt_page(raw):
            raise ArchiveError("快照未正确解码，等待重新读取。")
        raw_name = raw_snapshot_name(r["timestamp"], r["original"])
        raw_path = raw_folder / raw_name
        require_space(raw_folder, len(raw.encode('utf-8')))
        raw_files.write_text(raw_path, raw)
        stat = raw_files.logical_stat(raw_path)
        self.store.put_posts(self.parse_capture(raw, r["original"], r["timestamp"], raw_name, stat))
        self.store.db.execute("INSERT OR REPLACE INTO raw_checks VALUES(?,?,?,?)", (raw_name, stat.st_size, stat.st_mtime_ns, PARSER_CACHE_VERSION))
        self.store.db.execute("UPDATE captures SET status='done',error='' WHERE timestamp=? AND original=?", (r["timestamp"], r["original"]))

    def pages(self):
        rows = self.store.db.execute("SELECT * FROM captures WHERE status!='done' ORDER BY (status='failed'),timestamp,original").fetchall()
        total = self.store.db.execute('SELECT COUNT(*) FROM captures').fetchone()[0]
        parsed = total - len(rows)
        ready = [r for r in rows if self.retry_policy.allowed(replay(r['timestamp'], r['original']))]
        if len(ready) < len(rows):
            self.log(f'暂缓 {len(rows) - len(ready)} 份失败快照，冷却结束后可重试；继续处理其他内容。')
        rows = ready
        self.progress(completed=parsed, total=total, page_progress={'parsed': parsed, 'total': total, 'batch_checked': 0})
        if (limit := int(self.options.get("max_pages", 0))) and len(rows) > limit:
            rows = rows[:limit]
            self.issue("扫描范围", "", f"本轮最多读取 {limit} 份快照；其余可继续整理。")
        raw_folder = self.folder / "raw"
        raw_folder.mkdir(exist_ok=True)
        can_parallel = (isinstance(self.client, Client) or getattr(self.client, '_parallel_safe', False)) and len(rows) >= 2
        number = 0
        try:
            if can_parallel:
                idx = 0
                while idx < len(rows):
                    chunk = rows[idx:idx + 6]
                    idx += len(chunk)
                    to_fetch = []
                    for r in chunk:
                        self.client.check()
                        number += 1
                        if not r["error"] and r["digest"] != "-" and self.store.db.execute(
                                "SELECT 1 FROM captures WHERE original=? AND digest=? AND status='done'", (r["original"], r["digest"])).fetchone():
                            self.store.db.execute("UPDATE captures SET status='done',error='' WHERE timestamp=? AND original=?", (r["timestamp"], r["original"]))
                            parsed += 1
                            self.progress(completed=parsed, total=total, page_progress={'parsed': parsed, 'total': total, 'batch_checked': number})
                        else:
                            to_fetch.append((number, r))
                    if not to_fetch:
                        self.store.db.commit()
                        continue
                    self.progress(completed=parsed, total=total)
                    self.log(f"并发读取快照 {to_fetch[0][0]}–{to_fetch[-1][0]}/{len(rows)} · {to_fetch[0][1]['timestamp'][:8]}")
                    def _fetch_one(pair):
                        num, row = pair
                        if self.stop.is_set():
                            return num, row, None, Cancelled()
                        if not self.retry_policy.host_allowed("web.archive.org"):
                            return num, row, None, DeferredRequest(time.time() + 60)
                        try:
                            return num, row, self.client.text(replay(row["timestamp"], row["original"])), None
                        except Exception as err:
                            return num, row, None, err
                    with ThreadPoolExecutor(max_workers=min(3, len(to_fetch))) as pool:
                        fetched = list(pool.map(_fetch_one, to_fetch))
                    cooled_down = False
                    for num, r, raw, err in fetched:
                        if err is not None:
                            if type(err).__name__ in {"Cancelled", "CancelledError"} or getattr(err, "batch_stop", False):
                                self.store.db.commit()
                                raise err
                            if isinstance(err, DeferredRequest):
                                if not self.retry_policy.host_allowed("web.archive.org"):
                                    cooled_down = True
                                    break
                                continue
                            if isinstance(err, (ArchiveError, ValueError, RecursionError)):
                                self.issue("快照读取失败", r["original"], err)
                                self.store.db.execute("UPDATE captures SET status='failed',error=? WHERE timestamp=? AND original=?", (str(err), r["timestamp"], r["original"]))
                            else:
                                self.store.db.commit()
                                raise err
                        else:
                            try:
                                self._ingest_snapshot(r, raw, raw_folder)
                                parsed += 1
                            except (ArchiveError, ValueError, RecursionError) as e:
                                self.issue("快照读取失败", r["original"], e)
                                self.store.db.execute("UPDATE captures SET status='failed',error=? WHERE timestamp=? AND original=?", (str(e), r["timestamp"], r["original"]))
                        self.progress(completed=parsed, total=total, page_progress={'parsed': parsed, 'total': total, 'batch_checked': num})
                        self.processed += 1
                    self.store.db.commit()
                    self.clear_resolved_errors()
                    self.checkpoint("running")
                    if cooled_down:
                        self.log(f"Wayback 进入临时冷却，保留剩余 {len(rows) - idx} 份快照待后续读取。")
                        break
            else:
                for number, r in enumerate(rows, 1):
                    self.client.check()
                    if not r["error"] and r["digest"] != "-" and self.store.db.execute(
                            "SELECT 1 FROM captures WHERE original=? AND digest=? AND status='done'", (r["original"], r["digest"])).fetchone():
                        self.store.db.execute("UPDATE captures SET status='done',error='' WHERE timestamp=? AND original=?", (r["timestamp"], r["original"]))
                        parsed += 1
                        self.progress(completed=parsed, total=total, page_progress={'parsed': parsed, 'total': total, 'batch_checked': number})
                        continue
                    try:
                        self.progress(completed=parsed, total=total)
                        self.log(f"读取快照 {number}/{len(rows)} · {r['timestamp'][:8]}")
                        raw = self.client.text(replay(r["timestamp"], r["original"]))
                        self._ingest_snapshot(r, raw, raw_folder)
                        parsed += 1
                    except DeferredRequest as e:
                        if not self.retry_policy.host_allowed("web.archive.org"):
                            self.log(f"Wayback 进入临时冷却，保留剩余 {len(rows) - number + 1} 份快照待后续读取：{e}")
                            break
                        continue
                    except (ArchiveError, ValueError, RecursionError) as e:
                        self.issue("快照读取失败", r["original"], e)
                        self.store.db.execute("UPDATE captures SET status='failed',error=? WHERE timestamp=? AND original=?", (str(e), r["timestamp"], r["original"]))
                    self.progress(completed=parsed, total=total, page_progress={'parsed': parsed, 'total': total, 'batch_checked': number})
                    self.processed += 1
                    if self.processed % 10 == 0:
                        self.store.db.commit()
                        self.clear_resolved_errors()
                        self.checkpoint("running")
        finally:
            self.store.db.commit()
            self.clear_resolved_errors()

    def linked_pages(self):
        known = {post_id(r[0]) for r in self.store.db.execute("SELECT original FROM captures")}
        handles = search_handles(self.identity)
        for p in self.store.posts():
            if p["id"] in known or p["content_status"] != "link_only":
                continue
            if not self.retry_policy.host_allowed("web.archive.org"):
                self.log("Wayback 处于冷却期，暂缓补充帖子快照检索。")
                break
            self.client.check()
            post_handles = list(dict.fromkeys(h for h in (p["username"], self.handle) if h))
            found_any = False
            for h in post_handles:
                for host in ("twitter.com", "x.com", "mobile.twitter.com", "mobile.x.com"):
                    try:
                        for records in self.client.cdx(f"{host}/{h}/status/{p['id']}"):
                            if records:
                                found_any = True
                            self.store.add_captures(records, handles=handles)
                    except DeferredRequest:
                        if not self.retry_policy.host_allowed("web.archive.org"):
                            return
                    except ArchiveError as e:
                        self.issue("帖子链接检索失败", p["url"], e)
                if found_any:
                    break

    def download_media(self):
        max_bytes, posts = int(self.options.get("max_media_mb", 512)) * 1024 * 1024, self.ordered_posts('media')
        saved = {m["key"]: m for p in posts for m in p["media"] if self.media_saved(m)}
        self.run_info["cached_missing"] = sum(self.cached(p, m) for p in posts for m in p["media"] if m["key"] not in saved)
        if self.run_info["cached_missing"]:
            self.log(f"复用 24 小时内的空索引检查：{self.run_info['cached_missing']} 项暂不重复请求；可勾选“重新检查暂无存档项”立即复查。")
        pending_posts = [p for p in posts if any(m["key"] not in saved and not self.cached(p, m) for m in p["media"])]
        self.progress(completed=0, total=len(pending_posts))
        failed_cache, failed_videos, cdx_cache = {}, {}, {}
        cache_lock = threading.RLock()
        for number, p in enumerate(pending_posts, 1):
            self.client.check()
            if not self.retry_policy.host_allowed("web.archive.org"):
                self.log(f"Wayback 处于临时冷却，暂不推进媒体游标，保留剩余 {len(pending_posts) - number + 1} 条帖子并交由多源恢复继续处理。")
                break
            self.visit_post('media', p)
            self.progress(completed=number - 1, total=len(pending_posts))
            self.log(f"补全媒体 · {number}/{len(pending_posts)} 条含未恢复媒体的帖子")
            self.discover_video_files(p)
            to_download = []
            for m in p["media"]:
                self.client.check()
                if m["key"] in saved:
                    m.update(saved[m["key"]])
                    continue
                if self._reuse_saved_sibling_video(p, m) or self.cached(p, m) or m.get("reference_only"):
                    continue
                if m["key"] in failed_cache:
                    m.update(failed_cache[m["key"]], checked_context=media_context(p, m))
                    continue
                vid_id, vid_conflict = video_identity(m) if m.get("kind") == "video" else ("", False)
                if vid_id and not vid_conflict and vid_id in failed_videos:
                    m.update(failed_videos[vid_id], checked_context=media_context(p, m))
                    continue
                if m["kind"] == "hls":
                    ts = m.get("hint_timestamp") or next((c["timestamp"] for c in p["captures"]), "*")
                    m.update(status="link_only", error="发现 HLS 播放列表，多源恢复阶段将检查并合并完整分片。",
                             error_kind="hls_pending", checked_at=now(), archive_url=replay(ts, m["urls"][0], raw=False))
                    continue
                to_download.append(m)
            if len(to_download) >= 2 and all(m["kind"] == "image" for m in to_download) and len({m["key"] for m in to_download}) == len(to_download):
                def _dl_one(item):
                    if not self.retry_policy.host_allowed("web.archive.org"):
                        return
                    self.download_media_item(p, item, saved, failed_cache, max_bytes, cdx_cache, failed_videos, cache_lock=cache_lock)
                try:
                    with ThreadPoolExecutor(max_workers=min(3, len(to_download))) as pool:
                        list(pool.map(_dl_one, to_download))
                finally:
                    self.store.save_post(p)
            else:
                for m in to_download:
                    self.client.check()
                    if not self.retry_policy.host_allowed("web.archive.org"):
                        break
                    if m["key"] in saved:
                        m.update(saved[m["key"]])
                        continue
                    if self._reuse_saved_sibling_video(p, m):
                        continue
                    if m["key"] in failed_cache:
                        m.update(failed_cache[m["key"]], checked_context=media_context(p, m))
                        continue
                    vid_id, vid_conflict = video_identity(m) if m.get("kind") == "video" else ("", False)
                    if vid_id and not vid_conflict and vid_id in failed_videos:
                        m.update(failed_videos[vid_id], checked_context=media_context(p, m))
                        continue
                    self.download_media_item(p, m, saved, failed_cache, max_bytes, cdx_cache, failed_videos, cache_lock=cache_lock)
                    self.store.save_post(p)
            self.store.save_post(p)
            self.progress(completed=number, total=len(pending_posts))
            self.checkpoint("running")
        self.progress(completed=len(pending_posts), total=len(pending_posts))

    def _reuse_saved_sibling_video(self, p, m):
        return reuse_sibling_video(p, m, self.media_saved)

    @staticmethod
    def _same_asset(target, candidate):
        if not candidate or candidate.get("kind") == "hls":
            return False
        if candidate["key"] == target["key"]:
            return True
        if target.get("kind") == candidate.get("kind") == "image" and target["key"].startswith("pbs.twimg.com/"):
            return image_stem(target["key"]) == image_stem(candidate["key"])
        if target.get("kind") == candidate.get("kind") == "video":
            ident, conflict = video_identity(target)
            return bool(ident and not conflict and video_identity(candidate) == (ident, False))
        return False

    @staticmethod
    def _variant_rank(record):
        url = record.get("original", "")
        size = re.search(r"/(\d{2,5})x(\d{2,5})/", url)
        return (int(size[1]) * int(size[2]) if size else 0, record.get("timestamp", ""))

    @staticmethod
    def _image_variant_rank(record):
        url = record.get("original", "").lower()
        tier = (4 if (":orig" in url or "name=orig" in url)
                else 3 if (":large" in url or "name=large" in url)
                else 1 if (":medium" in url or "name=medium" in url)
                else 0 if any(s in url for s in (":small", "name=small", ":thumb", "name=thumb", "name=360x360", "name=240x240"))
                else 2)
        return (tier, record.get("timestamp", ""))

    def download_media_item(self, p, m, saved, failed_cache, max_bytes, cdx_cache=None, failed_videos=None, *, cache_lock=None):
        timestamps = sorted({c["timestamp"] for c in p["captures"]}, reverse=True)
        if m.get("hint_timestamp"):
            timestamps = list(dict.fromkeys([m["hint_timestamp"]] + timestamps))
        attempt = _MediaAttempt(self, p, m, saved, max_bytes)
        indexed, success = None, any(attempt(replay(ts, url)) for url in m["urls"][:2] for ts in timestamps[:2])
        if not success:
            success, indexed = self.download_indexed_variant(m, attempt, cdx_cache, cache_lock=cache_lock)
        if not success:
            self.record_media_failure(p, m, timestamps, attempt.failures, indexed, failed_cache, failed_videos, cache_lock=cache_lock)

    def download_indexed_variant(self, m, attempt, cdx_cache=None, *, cache_lock=None):
        prefixes, indexed = list(dict.fromkeys(filter(None, [media_search_prefix(m), video_search_prefix(m)]))), False
        for prefix in prefixes:
            try:
                rows = None
                if cdx_cache is not None:
                    if cache_lock:
                        with cache_lock:
                            rows = cdx_cache.get(prefix)
                    else:
                        rows = cdx_cache.get(prefix)
                if rows is None:
                    rows = []
                    for records in self.client.cdx(prefix, "prefix"):
                        rows.extend(records)
                        if len(rows) >= 200:
                            break
                    if cdx_cache is not None:
                        if cache_lock:
                            with cache_lock:
                                cdx_cache[prefix] = rows
                        else:
                            cdx_cache[prefix] = rows
                if matched := [r for r in rows if self._same_asset(m, media_item(r["original"]))]:
                    indexed = True
                    rank = self._variant_rank if m.get("kind") == "video" else self._image_variant_rank
                    ordered = sorted(matched, key=rank, reverse=True)
                    net_errors = 0
                    for r in ordered[:12]:
                        if not self.retry_policy.host_allowed("web.archive.org"):
                            break
                        before = len(attempt.failures)
                        if attempt(replay(r["timestamp"], r["original"])):
                            return True, indexed
                        if len(attempt.failures) > before and attempt.failures[-1][0] == "network":
                            net_errors += 1
                            if net_errors >= 3:
                                break
                        else:
                            net_errors = 0
            except ArchiveError as e:
                attempt.failures.append((failure_kind(e), str(e)))
                return False, None
        return False, indexed

    def record_media_failure(self, p, m, timestamps, failures, indexed, failed_cache, failed_videos=None, *, cache_lock=None):
        uncertain = [entry for entry in failures if entry[0] != 'not_found']
        failure, reason = uncertain[-1] if uncertain else failures[-1] if failures else ('not_found', "没有找到可下载的媒体存档。")
        category = "not_indexed" if indexed is False and failure == "not_found" else failure
        if category == "not_indexed":
            reason = "原链接返回 404，当前索引也未找到同一媒体的其他尺寸存档。"
        m.update(status="failed", path="", error=reason, error_kind=category, checked_at=now(),
                 checked_context=media_context(p, m),
                 archive_url=replay(timestamps[0], m["urls"][0], raw=False) if timestamps else "")
        snapshot = {k: m[k] for k in ("status", "path", "error", "error_kind", "checked_at", "archive_url")}
        if cache_lock:
            with cache_lock:
                failed_cache[m["key"]] = snapshot
                if failed_videos is not None and category == "not_indexed" and m.get("kind") == "video":
                    vid_id, vid_conflict = video_identity(m)
                    if vid_id and not vid_conflict:
                        failed_videos[vid_id] = snapshot
        else:
            failed_cache[m["key"]] = snapshot
            if failed_videos is not None and category == "not_indexed" and m.get("kind") == "video":
                vid_id, vid_conflict = video_identity(m)
                if vid_id and not vid_conflict:
                    failed_videos[vid_id] = snapshot

    def saved_file_valid(self, m):
        return saved_file_valid(self.folder, m, self.client.check)

    def media_saved(self, m):
        return self.saved_file_valid(m) or cloud_offloaded_valid(self.folder, m)

    def cached(self, p, m):
        return missing_cache_valid(p, m, self.options.get("force_recheck", False))

    def discover_video_files(self, p):
        prefixes = set()
        for m in p["media"]:
            for url in m.get("urls", []):
                path = urlsplit(url).path
                if match := re.match(r"/(ext_tw_video|amplify_video)_thumb/(\d+)/", path):
                    prefixes.add(f"video.twimg.com/{match[1]}/{match[2]}/")
                elif match := re.match(r"/tweet_video_thumb/([\w-]+)(?:\.|$)", path):
                    prefixes.add(f"video.twimg.com/tweet_video/{match[1]}.mp4")
        for prefix in prefixes:
            if (any(m['kind'] == 'video' and m['key'].startswith(prefix) and self.media_saved(m) for m in p['media'])
                    or any(not m.get("reference_only") and m["kind"] == "video" and m["key"].startswith(prefix) for m in p["media"])
                    or any(m.get("reference_only") and m["key"] == prefix and self.cached(p, m) for m in p["media"])):
                continue
            found, reason, error_kind = [], "页面留有视频封面，但未检索到对应的 MP4 存档。", "not_indexed"
            try:
                for records in self.client.cdx(prefix, "prefix"):
                    for record in records:
                        item = media_item(record["original"])
                        if item and item["key"].startswith(prefix) and item["kind"] in {"video", "hls"}:
                            found.append({**item, "hint_timestamp": record["timestamp"]})
            except ArchiveError as e:
                reason, error_kind = str(e), "network"
            p["media"] = [m for m in p["media"] if not (m.get("reference_only") and m["key"] == prefix)]
            if found:
                merge_post(p, {**blank_post(p["id"], self.handle), "media": found})
            else:
                ref = {"key": prefix, "kind": "video", "urls": ["https://" + prefix], "status": "link_only", "path": "",
                       "error": reason, "reference_only": True, "archive_url": f"https://web.archive.org/web/*/https://{prefix}*",
                       "error_kind": error_kind, "checked_at": now()}
                ref["checked_context"] = media_context(p, ref)
                p["media"].append(ref)
            self.store.save_post(p)

    def run(self):
        try:
            with collection_lock(self.folder):
                return self._run_locked()
        finally:
            self.store.close()
            self.identities.close()

    def _scan_identities(self):
        try:
            previous = json.loads((self.folder / 'manifest.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            previous = {}
        status, report = 'complete', {}
        try:
            self.progress(stage='identity', completed=0, total=0)
            report = self.identities.scan(self.identity_check, self.progress, seconds=self.budget.seconds, max_files=1000000)
            if report.get('remaining'):
                status = 'paused'
                self.budget.code, self.budget.reason = 'time_limit', '达到本批本地检查范围，已保存进度'
            self.log('历史用户名检查已保存；已检查现有本地快照。')
        except (RunLimit, Cancelled) as error:
            status = 'paused'
            if isinstance(error, Cancelled):
                self.budget.code, self.budget.reason = 'user_pause', '已请求暂停并保存'
            self.log('已保存历史用户名检查进度，下次从未检查的快照继续。')
        finally:
            self.progress(stage='export')
            manifest = export_collection(self.store, previous.get('status', 'partial'), previous.get('errors', []),
                                         run_info={**previous.get('last_run', {}), 'identity_scan': report})
            self.progress(counts=manifest['counts'], work_pending=bool(report.get('remaining') or status == 'paused'))
        return status

    def _run_locked(self):
        mode = self.options.get("mode", "full")
        if mode == "identity":
            return self._scan_identities()
        status = "complete"
        mode_labels = {'discover': '扩展查找帖子（先整理正文，媒体可随后补全）', 'rescue': '多源深度恢复', 'repair': '仅补全未恢复内容'}
        try:
            self.log("开始本轮任务：" + mode_labels.get(mode, "完整检索与整理"))
            self.log(f'本批最多检索 {self.budget.seconds / 60:g} 分钟 / {self.budget.max_requests} 次请求；媒体阶段连续 3 分钟无新增会提前结束。'
                     + ('后台会按自动继续规则安排下一批。' if self.options.get('auto_continue') else '之后保存并打包，不自动开启下一批。'))
            self.checkpoint("running")
            self.progress(stage="repair", completed=0, total=0)
            if mode in {'full', 'discover'}:
                self.progress(stage='identity', completed=0, total=0)
                self.run_info['identity_scan'] = self.identities.scan(self.identity_check, self.progress)
            self.progress(stage='repair', completed=0, total=0)
            self.repair_cache()
            if mode in {'full', 'discover'}:
                from shiguangji.collect.identity_discovery import discover_aliases
                discover_aliases(self)
            from shiguangji.collect.local_aliases import reuse_local_aliases
            reuse_local_aliases(self)
            if mode not in {"repair", "rescue"}:
                if self.options.get('_skip_index') and not self.identity_pending():
                    self.index_ok = self.index_expected
                else:
                    self.progress(stage="index", completed=0, total=0)
                    self.index()
                if self.options.get('multi_source'):
                    from shiguangji.collect.mirror_archives import discover_mirror_archives
                    discover_mirror_archives(self)
            self.checkpoint("running")
            if not self.index_ok and not self.store.db.execute("SELECT 1 FROM captures LIMIT 1").fetchone() and not self.store.posts():
                if mode in {'repair', 'rescue'}:
                    self.issue('未发现帖子', self.handle, '此合集还没有可补全的帖子。请先点击“扩展查找帖子”或“开始整理”。')
                status = "failed"
            else:
                if not self.options.get('_skip_pages'):
                    from shiguangji.collect.post_recovery import recover_posts
                    recover_posts(self)
                    self.progress(stage="pages", completed=0, total=0)
                    self.pages()
                    if not self.options.get("max_pages") and mode not in {"repair", "rescue"}:
                        self.linked_pages()
                        self.pages()
                if mode in {'full', 'discover'}:
                    discover_aliases(self)
                self.checkpoint("running")
                phases = [p for p, ok in (('media', mode not in {'rescue', 'discover'}),
                                          ('sources', mode != 'discover' and (self.options.get('multi_source') or mode == 'rescue'))) if ok]
                if len(phases) == 2 and self.setting('batch_next_phase') == 'sources':
                    phases.reverse()
                for phase in phases:
                    self.budget.before_work()
                    self.budget.media_phase()
                    self.setting('batch_next_phase', 'sources' if phase == 'media' else 'media')
                    self.progress(stage=phase, completed=0, total=0)
                    if phase == 'media':
                        self.download_media()
                    else:
                        from shiguangji.media.media_recovery import RecoveryEngine
                        RecoveryEngine(self).run()
                self.clear_resolved_errors()
                if self.errors or any(p["content_status"] == "link_only" or any(m["status"] != "saved" for m in p["media"]) for p in self.store.posts()):
                    status = "partial"
        except StorageLow as error:
            status = 'paused'
            self.budget.code, self.budget.reason = 'storage_low', str(error)
            self.progress(message=str(error))
        except RunLimit as error:
            status = 'paused'
            self.log(f'{error}；本批新增 {len(self.budget.saved_paths)} 个媒体文件。'
                     + ('未完成项目已保留，后台将判断是否自动继续。' if self.options.get('auto_continue') else '未完成项目已保留，手动点击补全可继续。'))
        except Cancelled:
            status = "paused"
            self.budget.code, self.budget.reason = 'user_pause', '已请求暂停并保存'
        except Exception as e:
            self.issue("任务异常", "", e)
            status = "failed"
        finally:
            self.progress(stage="export")
            self.checkpoint(status)
        return status
