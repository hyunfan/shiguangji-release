"""Finite, resumable lookup of handle history through numeric account evidence."""
from __future__ import annotations
from datetime import datetime, timezone
import json
import re
import time
from urllib.parse import parse_qs, urlsplit

from shiguangji.core.archive_support import now as utc_now, raw_snapshot_name, replay as replay_url
from shiguangji.core.atomic_io import atomic_write_text
from shiguangji.core.core_errors import ArchiveError
from shiguangji.platforms.account_identity import observations, user_id
from shiguangji.platforms.extractor import original_url, username
from shiguangji.sources.cancellation import safe_http_url

POLICY = 1
SUCCESS_TTL = 7 * 86400
ERROR_TTL = 86400
MAX_UNITS = 8
MAX_SECONDS = 90


class SearchLimit(Exception):
    pass


class SearchBudget:
    """Keep the ordinary batch limit and a smaller identity-search allowance."""
    def __init__(self, parent):
        self.parent, self.started, self.requests, self.units = parent, time.monotonic(), 0, 0

    def check(self):
        self.parent.check()
        if time.monotonic() - self.started >= MAX_SECONDS or self.units >= MAX_UNITS:
            raise SearchLimit()

    def timeout(self, suggested):
        self.check()
        return min(self.parent.timeout(suggested), 10, MAX_SECONDS - (time.monotonic() - self.started))

    def before_request(self):
        self.check()
        if self.requests >= MAX_UNITS:
            raise SearchLimit()
        self.parent.before_request()
        self.requests += 1


def endpoints(handle, uid):
    if not uid:
        return [f'https://twitter.com/{handle}', f'https://x.com/{handle}']
    return [f'https://twitter.com/intent/user?user_id={uid}', f'https://mobile.twitter.com/intent/user?user_id={uid}',
            f'https://twitter.com/i/user/{uid}', f'https://x.com/i/user/{uid}',
            f'https://api.twitter.com/1.1/users/show.json?user_id={uid}', f'https://api.twitter.com/1/users/show.json?user_id={uid}',
            f'https://cdn.syndication.twimg.com/widgets/followbutton/info.json?user_ids={uid}']


def same_endpoint(expected, actual):
    b = safe_http_url(actual)
    if b is None:
        return False
    try:
        a = urlsplit(expected)
        return (a.hostname, a.path.rstrip('/'), parse_qs(a.query)) == (b.hostname, b.path.rstrip('/'), parse_qs(b.query))
    except (TypeError, ValueError):
        return False


def safe_replay_source(expected, actual, anchor):
    if same_endpoint(expected, actual):
        return True
    u = safe_http_url(actual)
    return bool(anchor and u and not u.query
                and u.hostname in {'twitter.com', 'x.com', 'mobile.twitter.com', 'mobile.x.com', 'm.twitter.com', 'm.x.com'}
                and re.fullmatch(r'/[A-Za-z0-9_]{1,15}/?', u.path))


def fresh(entry, now):
    try:
        return 0 <= now - float(entry['at']) < (ERROR_TTL if entry.get('status') == 'unavailable' else SUCCESS_TTL)
    except (KeyError, TypeError, ValueError):
        return False


def profile_pairs(raw, handle='', uid=''):
    try:
        data = json.loads(raw)
        profile = data['user']
        if data.get('code') != 200 or profile.get('type') != 'profile':
            return []
        name, found = username(profile['screen_name']), user_id(profile['id'])
        if not found or (uid and found != uid) or (handle and name != handle):
            return []
        return [(found, name, 'current_profile')]
    except (ValueError, KeyError, TypeError, AttributeError):
        return []


class _AliasSearch:
    """One batch of the persistent, finite handle-history search for runner.handle."""
    def __init__(self, runner, public):
        self.runner, self.public, self.catalog, self.handle = runner, public, runner.identities, runner.handle
        self.key = 'alias_search:' + self.handle
        self.state = self.load()
        self.entries = self.state['entries']
        if not hasattr(runner, '_alias_search_budget'):
            runner._alias_search_budget = SearchBudget(runner.budget)
        self.budget = runner._alias_search_budget
        self.transport = runner.client.identity_client(self.budget)

    def load(self):
        row = self.catalog.db.execute('SELECT value FROM settings WHERE key=?', (self.key,)).fetchone()
        try:
            state = json.loads(row[0]) if row else {}
        except (ValueError, TypeError):
            state = {}
        return state if state.get('policy') == POLICY else {'policy': POLICY, 'entries': {}, 'checked': 0}

    def save(self):
        self.state['updated_at'] = utc_now()
        with self.catalog.db:
            self.catalog.db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (self.key, json.dumps(self.state)))

    def verified(self, identity=None):
        identity = identity or self.catalog.snapshot(self.handle)
        return {a['username'] for a in identity['aliases'] if a['state'] in {'verified', 'reused'}}

    def tasks(self):
        identity = self.catalog.snapshot(self.handle)
        if identity['status'] == 'conflict':
            return []
        uid, todo = identity['user_id'], []
        if self.runner.options.get('public_mirrors', True):
            todo.append(('public', 'https://api.fxtwitter.com/2/profile/' + ('id:' + uid if uid else self.handle), '', uid))
        for url in endpoints(self.handle, uid):
            for side in ('first', 'last'):
                todo.append(('index', url, side, uid))
                entry = self.entries.get(f'index|{url}|{side}', {})
                if fresh(entry, time.time()):
                    todo.extend(('replay', c['original'], c['timestamp'], uid) for c in entry.get('records', []))
        return todo

    @staticmethod
    def task_key(task):
        return '|'.join(task[:3])

    def record(self, raw, pairs, timestamp, source):
        if not pairs:
            return
        name = 'network-' + raw_snapshot_name(timestamp, source)
        path = self.runner.folder / 'identity-evidence' / name
        path.parent.mkdir(exist_ok=True)
        atomic_write_text(path, raw)
        self.catalog.record_pairs(self.handle, name, pairs, timestamp, source)

    def public_client(self):
        if self.public is None:
            from shiguangji.sources.source_http import SourceClient
            r = self.runner
            self.public = SourceClient(r.stop, r.log, r.options.get('proxy', ''), max_requests=MAX_UNITS, budget=self.budget)
            self.public.retry_policy = getattr(r, 'retry_policy', None)
        return self.public

    def check_source(self, task, entry):
        kind, url, side, anchor = task
        if kind == 'public':
            raw = self.public_client().fetch(url, 1024 * 1024)[0].decode('utf-8')
            pairs = profile_pairs(raw, uid=anchor, handle='' if anchor else self.handle)
            self.record(raw, pairs, datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S'), url)
            entry['matches'] = len(pairs)
        elif kind == 'index':
            rows = self.transport.identity_index(url, latest=side == 'last')
            entry['records'] = [{'original': r['original'], 'timestamp': r['timestamp']} for r in rows
                                if r.get('statuscode') == '200' and re.fullmatch(r'[0-9]{14}', r.get('timestamp', ''))
                                and same_endpoint(url, r.get('original'))][:3]
        else:
            raw, meta = self.transport.text_with_meta(replay_url(side, url), limit=4 * 1024 * 1024)
            actual = meta.get('url', replay_url(side, url))
            if not safe_replay_source(url, original_url(actual), anchor):
                raise ArchiveError('身份快照跳转到无关来源，未采用。')
            ts = re.search(r'/web/([0-9]{14})', actual)
            pairs = [p for p in observations(raw) if (p[0] == anchor if anchor else p[1] == self.handle)]
            self.record(raw, pairs, ts[1] if ts else side, original_url(actual))
            entry['matches'] = len(pairs)

    def run(self):
        runner, budget = self.runner, self.budget
        while available := [t for t in self.tasks() if not fresh(self.entries.get(self.task_key(t), {}), time.time())]:
            runner.client.check()
            budget.check()
            task, entry = available[0], {'at': time.time(), 'status': 'checked'}
            try:
                self.check_source(task, entry)
            except (ArchiveError, ValueError, RecursionError) as error:
                entry.update(status='unavailable', error=str(error)[:240])
                runner.log('历史用户名来源暂未完成：' + str(error)[:160] + '；已缓存本次结果，继续其他整理。')
            self.entries[self.task_key(task)] = entry
            self.state['checked'] += 1
            budget.units += 1
            self.save()
            runner.progress(completed=budget.units, total=MAX_UNITS)

    def finish(self, before):
        runner, entries, current = self.runner, self.entries, time.time()
        planned = {self.task_key(task) for task in self.tasks()}
        pending_items = sum(not fresh(entries.get(k, {}), current) for k in planned)
        pending = bool(pending_items)
        failures = [entries[k] for k in planned if k in entries and entries[k].get('status') == 'unavailable' and fresh(entries[k], current)]
        identity = self.catalog.snapshot(self.handle)
        after, conflict, no_uid = self.verified(identity), identity['status'] == 'conflict', not identity['user_id']
        self.state.update(
            status='searching' if pending else 'conflict' if conflict else 'no_id' if no_uid else 'checked' if after else 'not_found',
            new_aliases=sorted(after - before), errors=len(failures), checked_items=len(planned) - pending_items,
            pending_items=pending_items, failed_items=len(failures), verified_aliases=sorted(after),
            state='blocked' if conflict else 'pending' if pending else 'blocked' if no_uid else 'partial' if failures else 'completed',
            reason='uid_conflict' if conflict else 'uid_missing' if no_uid else 'sources_unavailable' if failures else '',
            checked_at='' if pending else utc_now(),
            next_retry_at=datetime.fromtimestamp(min(float(e['at']) + ERROR_TTL for e in failures), timezone.utc).isoformat().replace('+00:00', 'Z') if failures else '',
        )
        self.save()
        runner.alias_search_pending, runner.identity = pending, identity
        runner.run_info['alias_search'] = self.catalog.search_report(self.handle)
        runner.progress(alias_discovery=runner.run_info['alias_search'])
        return after


def discover_aliases(runner, public=None):
    if not hasattr(runner.client, 'identity_client'):
        return {}
    search = _AliasSearch(runner, public)
    before = search.verified()
    try:
        runner.progress(stage='identity_search', completed=0, total=0,
                        alias_discovery={**search.catalog.search_report(search.handle), 'state': 'running'})
        search.run()
    except SearchLimit:
        pass
    finally:
        after = search.finish(before)
    if after - before:
        runner.log('自动核实同一账号的其他用户名：' + '、'.join('@' + name for name in sorted(after - before)) + '；将一起检索。')
    return runner.run_info['alias_search']
