"""Bounded text/attachment fallback for exact, publicly accessible X posts."""
from concurrent.futures import ThreadPoolExecutor
import time
from datetime import datetime
from shiguangji.sources.public_sources import discover
from shiguangji.sources.source_http import SourceClient
from shiguangji.platforms.extractor import merge_post, blank_post
from shiguangji.core.archive_support import now


def recent_check(post, force=False):
    if force or not post.get('public_text_checked_at'):return False
    checks=post.get('source_checks',{})
    reports=list(checks.values()) if isinstance(checks,dict) else []
    if not reports:return False
    definitive = [checks[s] for s in ('syndication', 'fxtwitter', 'vxtwitter')
                  if isinstance(checks, dict) and checks.get(s, {}).get('status') in {'not_found', 'no_media', 'found', 'restricted'}]
    # Failed/deferred primary sources remain retryable; a secondary mirror's non-JSON
    # error page (or syndication 403 when fxtwitter confirmed 404) must not defeat 24h caching.
    relevant = definitive if definitive else reports
    if any(r.get('status') in {'unavailable', 'rate_limited', 'pending'} for r in relevant):return False
    try:
        # Media discovery shares source_checks and can refresh it independently.
        # It must not extend the lifetime of an older text-only lookup.
        dates=[post['public_text_checked_at'], *(r['checked_at'] for r in reports)]
        current=time.time()
        return all(0 <= current-datetime.fromisoformat(date.replace('Z','+00:00')).timestamp() < 86400 for date in dates)
    except (KeyError,TypeError,ValueError):return False


def recover_posts(collector):
    if not collector.options.get('multi_source') or collector.options.get('mode','full') not in {'full','discover'}:
        return
    http=SourceClient(collector.stop,collector.log,collector.options.get('proxy',''),budget=collector.budget)
    http.retry_policy=collector.retry_policy
    candidates=[p for p in collector.ordered_posts('content') if not p.get('text')
                and p.get('content_reason')!='restricted' and not recent_check(p,collector.options.get('force_recheck'))]
    report={'checked':0,'text_recovered':0,'media_discovered':0,'requests':0,'pending':len(candidates)}
    collector.run_info['post_recovery']=report
    start=time.monotonic()
    total=min(12,len(candidates))
    collector.progress(stage='content',completed=0,total=total)
    from shiguangji.sources.archived_sources import ArchivedSources
    archived_embeds = None
    if hasattr(collector, 'client') and hasattr(collector.client, 'text_with_meta'):
        archived_embeds = ArchivedSources(
            lambda url, limit: collector.client.text_with_meta(url, limit=limit),
            http.check, collector.log, max_queries=5, max_captures=1,
        )
    live_dead_streak = 0
    live_disabled = False
    batch_candidates = candidates[:12]
    idx = 0
    while idx < len(batch_candidates) and report['checked'] < 12 and time.monotonic() - start < 90:
        wave_size = 1 if live_disabled else min(4, len(batch_candidates) - idx, 12 - report['checked'])
        wave = batch_candidates[idx:idx + wave_size]
        idx += len(wave)
        for post in wave:
            http.check()
            collector.visit_post('content', post)

        def _probe_live(post):
            before = len(post['media'])
            items, cur_statuses = [], set()
            if not live_disabled:
                prev_checks = dict(post.get('source_checks', {}))
                items = discover(post, http.fetch, http.check, collector.log,
                                 enable_mirrors=collector.options.get('public_mirrors', True),
                                 recover_text=True, fast_stop=True)
                cur_statuses = {r.get('status') for s, r in post.get('source_checks', {}).items()
                                if r is not prev_checks.get(s) and isinstance(r, dict)}
            return post, before, items, cur_statuses

        if len(wave) >= 2 and not live_disabled:
            try:
                with ThreadPoolExecutor(max_workers=len(wave)) as pool:
                    probed = list(pool.map(_probe_live, wave))
            except BaseException:
                if hasattr(collector.store, 'save_posts'):
                    collector.store.save_posts(wave)
                else:
                    for post in wave:
                        collector.store.save_post(post)
                raise
        else:
            probed = [_probe_live(p) for p in wave]

        saved_wave = []
        for post, before, items, cur_statuses in probed:
            try:
                if not live_disabled:
                    if items or post.get('text') or (cur_statuses & {'found', 'no_media'}):
                        live_dead_streak = 0
                    elif 'not_found' in cur_statuses and cur_statuses <= {'not_found', 'unavailable', 'restricted'}:
                        live_dead_streak += 1
                        if live_dead_streak >= 8:
                            live_disabled = True
                            collector.log('正文补取：现网接口连续 8 条失效，本批后续直接转查 Wayback 历史嵌入归档。')
                fresh = blank_post(post['id'], post['username'])
                fresh['media'] = items
                if (not post.get('text') and not items and post.get('content_reason') != 'restricted'
                        and archived_embeds is not None
                        and (not getattr(collector, 'retry_policy', None) or collector.retry_policy.host_allowed('web.archive.org'))):
                    arch_text, arch_items = archived_embeds.discover_post(post, max_queries=5)
                    if arch_text:
                        fresh['text'], fresh['text_source'] = arch_text, 'json'
                    if arch_items:
                        fresh['media'] = list(fresh['media']) + arch_items
                post = merge_post(post, fresh)
                report['checked'] += 1
                report['text_recovered'] += int(bool(post.get('text')))
                report['media_discovered'] += max(0, len(post['media']) - before)
                post['public_text_checked_at'] = now()
            finally:
                report['requests'] = http.requests
                if post.get('text') or recent_check(post):
                    report['pending'] = max(0, report['pending'] - 1)
                saved_wave.append(post)
        if hasattr(collector.store, 'save_posts'):
            collector.store.save_posts(saved_wave)
        else:
            for post in saved_wave:
                collector.store.save_post(post)
        collector.checkpoint('running')
        collector.progress(stage='content', completed=report['checked'], total=total)
    collector.log(f"正文补取：检查 {report['checked']} 条，补回 {report['text_recovered']} 条正文，发现 {report['media_discovered']} 项媒体。")
