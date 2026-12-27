"""Evidence-based handle history. No network, fuzzy matching, or destructive merging."""
from __future__ import annotations
from contextlib import closing
import json
import os
import re
import sqlite3
import threading
import time
from html.parser import HTMLParser
from pathlib import Path
from shiguangji.core.archive_support import raw_snapshot_name
from shiguangji.platforms.extractor import mapping, username, walk_json

VERSION = 1
LIMIT = 12
_SNAP_LOCK = threading.RLock()
_SNAP_CACHE = {}


def user_id(value):
    value = str(value or '')
    return value if re.fullmatch(r'[0-9]{1,20}', value) and 0 < int(value) < 2**64 else ''


class IdentityParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pairs, self.scripts, self.script = set(), [], None

    def pair(self, handle, uid, kind):
        try:
            handle = username(str(handle or ''))
        except ValueError:
            return
        uid = user_id(uid)
        if uid:
            self.pairs.add((uid, handle, kind))

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.pair(attrs.get('data-screen-name'), attrs.get('data-user-id'), 'html')
        if tag == 'script':
            self.script = []

    def handle_data(self, data):
        if self.script is not None:
            self.script.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self.script is not None:
            self.scripts.append(''.join(self.script))
            self.script = None


def observations(source):
    parser = IdentityParser()
    parser.feed(source)
    for raw in [source, *parser.scripts]:
        raw = re.sub(r'^(?:window\.)?__[A-Z_]+__\s*=\s*', '', raw.strip())
        try:
            payload = json.JSONDecoder().raw_decode(raw)[0]
        except (ValueError, RecursionError):
            continue
        for obj in walk_json(payload):
            details = mapping(obj.get('legacy')) or mapping(obj.get('core')) or obj
            handle = details.get('screen_name') or obj.get('screen_name') or obj.get('username')
            uid = obj.get('rest_id') or obj.get('id_str') or details.get('id_str') or obj.get('id') or details.get('id')
            parser.pair(handle, uid, 'json')
    return sorted(parser.pairs)


class Catalog:
    def __init__(self, base):
        self.base = Path(base)
        self.base.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.base / '.account-identities.sqlite', timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA synchronous=NORMAL')
        self.db.execute('PRAGMA temp_store=MEMORY')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS observations(collection TEXT, name TEXT, uid TEXT,
                handle TEXT, kind TEXT, timestamp TEXT, source TEXT,
                PRIMARY KEY(collection,name,uid,handle,kind));
            CREATE INDEX IF NOT EXISTS identities_handle ON observations(handle,uid);
            CREATE INDEX IF NOT EXISTS identities_uid ON observations(uid,handle);
            CREATE TABLE IF NOT EXISTS checked(collection TEXT,name TEXT,size INTEGER,
                mtime INTEGER,version INTEGER,PRIMARY KEY(collection,name));
            CREATE TABLE IF NOT EXISTS choices(collection TEXT,handle TEXT,state TEXT,
                PRIMARY KEY(collection,handle));
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
        ''')

    def close(self):
        self.db.close()

    def record(self, collection, name, raw, timestamp, source, stat=None):
        self.record_pairs(collection, name, observations(raw), timestamp, source, stat)

    def record_pairs(self, collection, name, pairs, timestamp, source, stat=None):
        pairs = [(user_id(uid), username(handle), kind) for uid, handle, kind in pairs if user_id(uid)]
        with self.db:
            self.db.execute('DELETE FROM observations WHERE collection=? AND name=?', (collection, name))
            self.db.executemany('INSERT INTO observations VALUES(?,?,?,?,?,?,?)',
                                [(collection, name, uid, handle, kind, timestamp, source) for uid, handle, kind in pairs])
            if stat:
                self.db.execute('INSERT OR REPLACE INTO checked VALUES(?,?,?,?,?)',
                                (collection, name, stat.st_size, stat.st_mtime_ns, VERSION))

    def choice(self, collection, handle, state):
        collection, handle = username(collection), username(handle)
        if collection == handle:
            raise ValueError('不能移除合集的主要用户名。')
        if state not in {'candidate', 'excluded', 'auto'}:
            raise ValueError('无法识别的历史用户名操作。')
        if state == 'candidate':
            count = self.db.execute("SELECT COUNT(*) FROM choices WHERE collection=? AND state='candidate'", (collection,)).fetchone()[0]
            if count >= LIMIT and not self.db.execute('SELECT 1 FROM choices WHERE collection=? AND handle=?', (collection, handle)).fetchone():
                raise ValueError(f'最多补充 {LIMIT} 个待核对名字，请先移除无关候选。')
        with self.db:
            if state == 'auto':
                self.db.execute('DELETE FROM choices WHERE collection=? AND handle=?', (collection, handle))
            else:
                self.db.execute('INSERT OR REPLACE INTO choices VALUES(?,?,?)', (collection, handle, state))

    def snapshot(self, handle):
        choices = dict(self.db.execute('SELECT handle,state FROM choices WHERE collection=?', (handle,)))
        ids = [r[0] for r in self.db.execute('SELECT DISTINCT uid FROM observations WHERE handle=? ORDER BY uid', (handle,))]
        anchor = ids[0] if len(ids) == 1 else ''
        names = set(choices)
        if anchor:
            names.update(r[0] for r in self.db.execute('SELECT DISTINCT handle FROM observations WHERE uid=?', (anchor,)))
        names.discard(handle)
        aliases = []
        for name in sorted(names):
            other_ids = [r[0] for r in self.db.execute('SELECT DISTINCT uid FROM observations WHERE handle=? ORDER BY uid', (name,))]
            state = ('excluded' if choices.get(name) == 'excluded' else
                     'verified' if anchor and other_ids == [anchor] else
                     'reused' if anchor and anchor in other_ids else
                     'conflict' if other_ids else 'candidate')
            proofs = [dict(r) for r in self.db.execute('SELECT DISTINCT uid,timestamp,source,kind FROM observations WHERE handle=? ORDER BY timestamp LIMIT 3', (name,))]
            aliases.append({'username': name, 'state': state, 'user_ids': other_ids, 'evidence': proofs})
        primary_proofs = [dict(r) for r in self.db.execute('SELECT DISTINCT uid,timestamp,source,kind FROM observations WHERE handle=? ORDER BY timestamp LIMIT 3', (handle,))]
        return {'username': handle, 'user_id': anchor, 'user_ids': ids,
                'status': 'verified' if anchor else 'conflict' if ids else 'unknown',
                'aliases': aliases, 'evidence': primary_proofs,
                'checked_files': self.db.execute('SELECT COUNT(*) FROM checked').fetchone()[0],
                'search': self.search_report(handle)}

    def search_report(self, handle):
        row = self.db.execute('SELECT value FROM settings WHERE key=?', ('alias_search:' + handle,)).fetchone()
        try:
            state = json.loads(row[0]) if row else {}
            return {key: state[key] for key in ('status', 'checked', 'updated_at', 'new_aliases', 'errors',
                'state', 'reason', 'verified_aliases', 'checked_items', 'pending_items', 'failed_items',
                'checked_at', 'next_retry_at') if key in state}
        except (ValueError, TypeError):
            return {}

    def scan(self, check=lambda: None, progress=lambda **kw: None, seconds=12, max_files=200):
        """Incremental scan of existing local captures; bounded and resumable."""
        started = time.monotonic()
        row = self.db.execute("SELECT value FROM settings WHERE key='scan_cursor'").fetchone()
        cursor = row[0] if row else ''
        folder_stamps = {r[0][12:]: r[1] for r in self.db.execute(
            "SELECT key,value FROM settings WHERE key LIKE 'scan_folder:%'")}
        entries, pending_stamps, raw_index = [], {}, {}
        for folder in sorted(self.base.iterdir()):
            check()
            if (folder.is_symlink() or folder.resolve().parent != self.base.resolve()
                    or not folder.is_dir() or not re.fullmatch(r'[a-z0-9_]{1,15}', folder.name)):
                continue
            dbpath = folder / 'archive.sqlite'
            if not dbpath.is_file():
                continue
            try:
                db_st = dbpath.stat()
                raw_dir = folder / 'raw'
                raw_mtime = raw_dir.stat().st_mtime_ns if raw_dir.is_dir() else 0
                stamp = json.dumps([db_st.st_size, db_st.st_mtime_ns, raw_mtime, VERSION])
            except OSError:
                continue
            if not cursor and folder_stamps.get(folder.name) == stamp:
                continue
            pending_stamps[folder.name] = stamp
            if raw_dir.is_dir():
                phys = {}
                try:
                    with os.scandir(raw_dir) as dir_entries:
                        for e in dir_entries:
                            if not e.is_file(follow_symlinks=False):
                                continue
                            if e.name.endswith('.txt'):
                                st = e.stat(follow_symlinks=False)
                                phys[e.name] = (st.st_size, st.st_mtime_ns, False)
                            elif e.name.endswith('.txt.gz') and e.name[:-3] not in phys:
                                st = e.stat(follow_symlinks=False)
                                phys[e.name[:-3]] = (st.st_size, st.st_mtime_ns, True)
                except OSError:
                    pass
                raw_index[folder.name] = phys
            try:
                with closing(sqlite3.connect(f'file:{dbpath.as_posix()}?mode=ro', uri=True, timeout=2)) as db:
                    for ts, url in db.execute("SELECT timestamp,original FROM captures WHERE status='done'"):
                        name = raw_snapshot_name(ts, url)
                        entries.append((folder.name + '/' + name, folder, name, ts, url))
            except sqlite3.OperationalError:
                pending_stamps.pop(folder.name, None)
                continue
        entries.sort()
        pending = [row for row in entries if row[0] > cursor]
        checked_map = {(r[0], r[1]): (r[2], r[3], r[4]) for r in self.db.execute('SELECT collection,name,size,mtime,version FROM checked')}
        processed, last_key = 0, None
        for number, (key, folder, name, ts, url) in enumerate(pending):
            check()
            if time.monotonic() - started >= seconds or processed >= max_files:
                if last_key is not None:
                    with self.db:
                        self.db.execute("INSERT OR REPLACE INTO settings VALUES('scan_cursor',?)", (last_key,))
                return {'processed': processed, 'remaining': len(pending) - number}
            phys_map = raw_index.get(folder.name)
            if phys_map is not None:
                phys = phys_map.get(name)
                if phys is None:
                    last_key = key
                    continue
                prev = checked_map.get((folder.name, name))
                if prev and prev[1] == phys[1] and prev[2] == VERSION and (phys[2] or prev[0] == phys[0]):
                    last_key = key
                    continue
            path = folder / 'raw' / name
            try:
                from shiguangji.core.stored_text import logical_stat, read_text
                stat = logical_stat(path)
                if checked_map.get((folder.name, name)) != (stat.st_size, stat.st_mtime_ns, VERSION):
                    self.record(folder.name, name, read_text(path), ts, url, stat)
                    checked_map[(folder.name, name)] = (stat.st_size, stat.st_mtime_ns, VERSION)
                    processed += 1
            except (OSError, ValueError, RecursionError, EOFError):
                pass
            last_key = key
            if number % 25 == 0:
                with self.db:
                    self.db.execute("INSERT OR REPLACE INTO settings VALUES('scan_cursor',?)", (key,))
                progress(completed=len(entries) - len(pending) + number + 1, total=len(entries))
        with self.db:
            self.db.execute("DELETE FROM settings WHERE key='scan_cursor'")
            for name, stamp in pending_stamps.items():
                self.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ('scan_folder:' + name, stamp))
        return {'processed': processed, 'remaining': 0}


_SEARCH_KEYS = ('status', 'checked', 'updated_at', 'new_aliases', 'errors',
                 'state', 'reason', 'verified_aliases', 'checked_items', 'pending_items', 'failed_items',
                 'checked_at', 'next_retry_at')


def _clone_snapshot(value):
    return {
        **value,
        'user_ids': list(value['user_ids']),
        'aliases': [{**a, 'user_ids': list(a['user_ids']), 'evidence': [dict(e) for e in a['evidence']]} for a in value['aliases']],
        'evidence': [dict(e) for e in value['evidence']],
        'search': dict(value['search']),
    }


def _parse_search(raw):
    try:
        state = json.loads(raw) if raw else {}
        return {k: state[k] for k in _SEARCH_KEYS if k in state} if isinstance(state, dict) else {}
    except (ValueError, TypeError):
        return {}


def _chunked_in_query(db, sql_template, values, chunk_size=400):
    rows = []
    vals = list(values)
    for i in range(0, len(vals), chunk_size):
        chunk = vals[i:i + chunk_size]
        placeholders = ','.join('?' * len(chunk))
        rows.extend(db.execute(sql_template.format(placeholders=placeholders), chunk).fetchall())
    return rows


def _build_bulk_snapshots(db, handles):
    """Build exact Catalog.snapshot() dicts for many handles using indexed IN queries."""
    checked_files = db.execute('SELECT COUNT(*) FROM checked').fetchone()[0]
    choices_by_col = {}
    for col, hdl, st in _chunked_in_query(
            db, 'SELECT collection,handle,state FROM choices WHERE collection IN ({placeholders})', handles):
        choices_by_col.setdefault(col, {})[hdl] = st
    search_keys = ['alias_search:' + h for h in handles]
    search_by_handle = {}
    for k, v in _chunked_in_query(
            db, 'SELECT key,value FROM settings WHERE key IN ({placeholders})', search_keys):
        search_by_handle[k[13:]] = _parse_search(v)

    # Step 1: Indexed handle -> uid lookup for requested handles + chosen alias names.
    seed_handles = set(handles)
    for ch in choices_by_col.values():
        seed_handles.update(ch.keys())
    uids_by_handle = {}
    for handle, uid in _chunked_in_query(
            db, 'SELECT DISTINCT handle,uid FROM observations WHERE handle IN ({placeholders})', seed_handles):
        uids_by_handle.setdefault(handle, set()).add(uid)

    # Step 2: Indexed uid -> handle lookup only for single-UID anchors.
    anchors = {next(iter(uids)) for h in handles if len(uids := uids_by_handle.get(h, ())) == 1}
    handles_by_uid = {}
    if anchors:
        for uid, handle in _chunked_in_query(
                db, 'SELECT DISTINCT uid,handle FROM observations WHERE uid IN ({placeholders})', anchors):
            handles_by_uid.setdefault(uid, set()).add(handle)

    # Step 3: Fetch UIDs for newly discovered alias handles + top-3 proofs only for relevant handles.
    all_relevant = set(seed_handles)
    for hset in handles_by_uid.values():
        all_relevant.update(hset)
    new_handles = all_relevant - seed_handles
    if new_handles:
        for handle, uid in _chunked_in_query(
                db, 'SELECT DISTINCT handle,uid FROM observations WHERE handle IN ({placeholders})', new_handles):
            uids_by_handle.setdefault(handle, set()).add(uid)

    proofs_by_handle = {}
    if all_relevant:
        raw_proofs = _chunked_in_query(
            db,
            'SELECT DISTINCT handle,uid,timestamp,source,kind FROM observations WHERE handle IN ({placeholders})',
            all_relevant,
        )
        raw_proofs.sort(key=lambda r: r[2])
        seen_proof = {}
        for handle, uid, ts, src, kind in raw_proofs:
            plist = proofs_by_handle.setdefault(handle, [])
            if len(plist) < 3:
                pkey = (uid, ts, src, kind)
                pset = seen_proof.setdefault(handle, set())
                if pkey not in pset:
                    pset.add(pkey)
                    plist.append({'uid': uid, 'timestamp': ts, 'source': src, 'kind': kind})

    results = {}
    for handle in handles:
        choices = choices_by_col.get(handle, {})
        ids = sorted(uids_by_handle.get(handle, ()))
        anchor = ids[0] if len(ids) == 1 else ''
        names = set(choices)
        if anchor:
            names.update(handles_by_uid.get(anchor, ()))
        names.discard(handle)
        aliases = []
        for name in sorted(names):
            other_ids = sorted(uids_by_handle.get(name, ()))
            state = ('excluded' if choices.get(name) == 'excluded' else
                     'verified' if anchor and other_ids == [anchor] else
                     'reused' if anchor and anchor in other_ids else
                     'conflict' if other_ids else 'candidate')
            aliases.append({'username': name, 'state': state, 'user_ids': other_ids,
                            'evidence': list(proofs_by_handle.get(name, ()))})
        results[handle] = {
            'username': handle,
            'user_id': anchor,
            'user_ids': ids,
            'status': 'verified' if anchor else 'conflict' if ids else 'unknown',
            'aliases': aliases,
            'evidence': list(proofs_by_handle.get(handle, ())),
            'checked_files': checked_files,
            'search': search_by_handle.get(handle, {}),
        }
    return results


def snapshots_bulk(base, handles):
    """Fetch identity snapshots for many handles in one read-only SQLite open with dict caching."""
    handles = list(dict.fromkeys(handles))
    if not handles:
        return {}
    base, db_path = Path(base), Path(base) / '.account-identities.sqlite'
    if not db_path.is_file():
        return {h: {'username': h, 'user_id': '', 'user_ids': [], 'status': 'unknown',
                    'aliases': [], 'evidence': [], 'checked_files': 0, 'search': {}} for h in handles}
    try:
        st = db_path.stat()
        resolved = str(db_path.resolve())
        stamp = (resolved, st.st_size, st.st_mtime_ns)
    except OSError:
        stamp = None
    out, missing = {}, []
    if stamp is not None:
        with _SNAP_LOCK:
            for h in handles:
                cached = _SNAP_CACHE.get((stamp[0], h))
                if cached and cached[0] == stamp:
                    out[h] = _clone_snapshot(cached[1])
                else:
                    missing.append(h)
    else:
        missing = handles
    if not missing:
        return out
    try:
        with closing(sqlite3.connect(f'file:{db_path.as_posix()}?mode=ro', uri=True, timeout=15)) as db:
            fresh = _build_bulk_snapshots(db, missing)
    except sqlite3.OperationalError:
        catalog = Catalog(base)
        try:
            fresh = {h: catalog.snapshot(h) for h in missing}
        finally:
            catalog.close()
    try:
        st = db_path.stat()
        stamp = (str(db_path.resolve()), st.st_size, st.st_mtime_ns)
        with _SNAP_LOCK:
            if len(_SNAP_CACHE) > 1024:
                _SNAP_CACHE.clear()
            for h, val in fresh.items():
                _SNAP_CACHE[(stamp[0], h)] = (stamp, val)
    except OSError:
        pass
    for h, val in fresh.items():
        out[h] = _clone_snapshot(val)
    return out


def snapshot(base, handle):
    base, db_path = Path(base), Path(base) / '.account-identities.sqlite'
    try:
        st = db_path.stat()
        stamp = (str(db_path.resolve()), st.st_size, st.st_mtime_ns)
        with _SNAP_LOCK:
            cached = _SNAP_CACHE.get((stamp[0], handle))
            if cached and cached[0] == stamp:
                return _clone_snapshot(cached[1])
    except OSError:
        pass
    catalog = Catalog(base)
    try:
        result = catalog.snapshot(handle)
    finally:
        catalog.close()
    try:
        st = db_path.stat()
        stamp = (str(db_path.resolve()), st.st_size, st.st_mtime_ns)
        with _SNAP_LOCK:
            if len(_SNAP_CACHE) > 1024:
                _SNAP_CACHE.clear()
            _SNAP_CACHE[(stamp[0], handle)] = (stamp, result)
    except OSError:
        pass
    return _clone_snapshot(result)


def search_handles(identity):
    return [identity['username']] + [a['username'] for a in identity['aliases']
                                    if a['state'] in {'verified', 'reused', 'candidate'}]


def revision(identity):
    return json.dumps([identity['user_ids'], [(a['username'], a['state']) for a in identity['aliases']]], sort_keys=True)


def canonical_handle(base, handle):
    """Reuse a single existing verified collection; never merge existing folders."""
    base = Path(base)
    if (base / handle / 'manifest.json').is_file() or not (base / '.account-identities.sqlite').is_file():
        return handle
    catalog = Catalog(base)
    try:
        matches = [p.parent.name for p in base.glob('*/manifest.json')
                   if re.fullmatch(r'[a-z0-9_]{1,15}', p.parent.name)
                   and any(a['username'] == handle and a['state'] == 'verified' for a in catalog.snapshot(p.parent.name)['aliases'])]
        if len(matches) > 1:
            raise ValueError('这个名字关联了多个已有合集，请先从左侧选择要继续的合集：' + '、'.join('@' + h for h in matches))
        return matches[0] if matches else handle
    finally:
        catalog.close()
