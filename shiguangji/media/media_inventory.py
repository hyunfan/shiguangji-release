"""Read-only media grouping from explicit asset IDs, never visual similarity.

Counts describe saved metadata, not a fresh disk integrity check or proof of
exhaustive recovery. Group within each post; retain all original records/files.
"""
import re
from urllib.parse import urlsplit

SCHEMA = 1
NEW_MEDIA_LIMIT = 500


def address(value):
    if not isinstance(value, str):
        return None
    if re.match(r'^(?:video|pbs)\.twimg\.com/', value, re.I):
        value = 'https://' + value
    try:
        url = urlsplit(value)
        if url.scheme not in {'http', 'https'}:
            return None
        if url.hostname == 'web.archive.org':
            replay = re.fullmatch(r'/web/(?:\d{1,14}|\*)[a-z_]*/(https?://.+)', url.path, re.I)
            if not replay:
                return None
            url = urlsplit(replay[1])
        return url
    except ValueError:
        return None


def values(media):
    urls = media.get('urls')
    provenance = media.get('provenance')
    provenance = provenance if isinstance(provenance, dict) else {}
    return [media.get('key'), *(urls if isinstance(urls, list) else []),
            media.get('source_url'), provenance.get('source_url'), media.get('archive_url')]


def video_identity(media):
    identities = set()
    for value in values(media):
        url = address(value)
        if not url or url.hostname != 'video.twimg.com':
            continue
        match = re.match(r'^/(ext_tw_video|amplify_video)/(\d+)/', url.path)
        if match:
            identities.add('/'.join(match.groups()))
    return (next(iter(identities)) if len(identities) == 1 else '', len(identities) > 1)


def media_asset_key(media):
    """Explicit shared asset ID linking a video and its cover thumbnail (never fuzzy)."""
    keys = set()
    kind = media.get('kind')
    for value in values(media):
        url = address(value)
        if not url:
            continue
        if kind in {'video', 'hls'} and url.hostname == 'video.twimg.com':
            if m := re.match(r'^/(ext_tw_video|amplify_video)/(\d+)/', url.path):
                keys.add(f'{m[1]}/{m[2]}')
            elif m := re.match(r'^/tweet_video/([\w-]+)(?:\.|$)', url.path):
                keys.add(f'tweet_video/{m[1]}')
        elif kind == 'image' and url.hostname == 'pbs.twimg.com':
            if m := re.match(r'^/(ext_tw_video|amplify_video)_thumb/(\d+)/', url.path):
                keys.add(f'{m[1]}/{m[2]}')
            elif m := re.match(r'^/tweet_video_thumb/([\w-]+)(?:\.|$)', url.path):
                keys.add(f'tweet_video/{m[1]}')
    return next(iter(keys)) if len(keys) == 1 else ''


def is_cover(media):
    if media.get('kind') != 'image':
        return False
    for value in values(media):
        url = address(value)
        if url and url.hostname == 'pbs.twimg.com' and re.match(
                r'^/(ext_tw_video_thumb|amplify_video_thumb|tweet_video_thumb)/', url.path):
            return True
    return False


def is_saved(media):
    path = media.get('path')
    return (media.get('status') == 'saved' and isinstance(path, str)
            and path.startswith('media/') and '\\' not in path
            and all(part not in {'', '.', '..'} for part in path.split('/')))


def file_identity(media):
    digest, size = media.get('sha256'), media.get('bytes')
    if isinstance(digest, str) and re.fullmatch(r'[a-fA-F0-9]{64}', digest) and type(size) is int and size > 0:
        return digest.lower(), size
    return None


def reuse_sibling_video(post, item, is_saved_fn):
    """Reuse an already-saved MP4 of the same explicit video ID within the same post."""
    if item.get('kind') not in {'video', 'hls'} or is_saved_fn(item):
        return False
    ident, conflict = video_identity(item)
    if not ident or conflict:
        return False
    for other in post.get('media', []):
        if other is not item and other.get('kind') == 'video' and video_identity(other) == (ident, False) and is_saved_fn(other):
            item.update({k: other[k] for k in ('path', 'bytes', 'sha256', 'source', 'source_url', 'archive_url') if k in other})
            item.update(kind='video', status='saved', error='', error_kind='', reused_variant=True)
            return True
    return False


def inventory(posts):
    result = dict(schema=SCHEMA, video_groups=0, video_saved=0, video_missing=0,
                  video_unidentified=0, video_identity_conflicts=0, variant_records=0,
                  groups_with_missing_variants=0, image_records=0, image_saved=0,
                  cover_records=0, cover_saved=0, duplicate_saved_records=0,
                  invalid_saved_records=0, records=0)
    # Duplicate files across posts remain attached to each post. This count is
    # diagnostic only; it never changes either ownership or download status.
    files = set()
    for post in posts:
        groups = {}
        for index, media in enumerate(post.get('media', [])):
            result['records'] += 1
            saved = is_saved(media)
            if media.get('status') == 'saved' and not saved:
                result['invalid_saved_records'] += 1
            if saved and (identity := file_identity(media)):
                if identity in files:
                    result['duplicate_saved_records'] += 1
                files.add(identity)
            if media.get('kind') in {'video', 'hls'}:
                identity, conflict = video_identity(media)
                result['video_identity_conflicts'] += int(conflict)
                result['video_unidentified'] += int(not identity)
                result['variant_records'] += 1
                group = groups.setdefault(('asset', identity) if identity else ('record', index), [])
                # An HLS playlist alone does not constitute a saved video file.
                group.append(saved and media.get('kind') == 'video')
            elif media.get('kind') == 'image':
                prefix = 'cover' if is_cover(media) else 'image'
                result[prefix + '_records'] += 1
                result[prefix + '_saved'] += int(saved)
        for saved in groups.values():
            result['video_groups'] += 1
            result['video_saved'] += int(any(saved))
            result['video_missing'] += int(not any(saved))
            result['groups_with_missing_variants'] += int(any(saved) and not all(saved))
    return result


def new_media_records(posts, saved_paths, *, reused_paths=(), limit=NEW_MEDIA_LIMIT):
    """Build bounded, deduplicated metadata for files newly saved during a run."""
    order, seen = [], set()
    items = sorted(saved_paths) if isinstance(saved_paths, (set, frozenset)) else (saved_paths or ())
    for raw in items:
        if isinstance(raw, str) and raw.startswith('media/') and '\\' not in raw and raw not in seen:
            if all(part not in {'', '.', '..'} for part in raw.split('/')):
                seen.add(raw)
                order.append(raw)
    if not order:
        return []
    reused = set(reused_paths or ())
    found = {}
    for post in posts:
        pid = str(post.get('id') or '')
        shortcode = str(post.get('shortcode') or '')
        created_at = str(post.get('created_at') or '')
        text = ' '.join(str(post.get('text') or '').split())[:140]
        media_list = post.get('media', [])
        saved_vid_keys = {k for m in media_list if m.get('kind') == 'video' and is_saved(m) and (k := media_asset_key(m))}
        cover_by_key = {}
        for m in media_list:
            if m.get('kind') == 'image' and is_saved(m) and is_cover(m) and (k := media_asset_key(m)):
                cover_by_key.setdefault(k, m['path'])
        for media in media_list:
            path = media.get('path')
            if path not in seen or path in found or not is_saved(media):
                continue
            akey = media_asset_key(media)
            cov = is_cover(media)
            sha = media.get('sha256')
            sha_clean = sha.lower() if isinstance(sha, str) and re.fullmatch(r'[a-fA-F0-9]{64}', sha) else ''
            found[path] = {
                'path': path,
                'kind': 'video' if media.get('kind') == 'video' else 'image',
                'is_cover': cov,
                'asset_key': akey,
                'poster_path': cover_by_key.get(akey, '') if media.get('kind') == 'video' and akey else '',
                'post_id': pid,
                'shortcode': shortcode,
                'created_at': created_at,
                'text': text,
                'bytes': int(media['bytes']) if isinstance(media.get('bytes'), int) and media['bytes'] > 0 else 0,
                'sha256': sha_clean,
                'source': str(media.get('source') or 'wayback'),
                'reused': path in reused or bool(media.get('reused_variant')),
            }
    deduped, seen_sig = [], set()
    for path in reversed(order):
        rec = found.get(path)
        if not rec:
            continue
        sig = ('sha', rec['sha256'], rec['bytes']) if (rec['sha256'] and rec['bytes'] > 0) else ('path', rec['path'])
        if sig in seen_sig:
            continue
        seen_sig.add(sig)
        deduped.append(rec)
        if len(deduped) >= limit:
            break
    return deduped
