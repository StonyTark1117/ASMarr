"""Visual-ASMR discovery, ranking, acquisition and atomic import support."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, urlparse, urlunparse

import requests
import acquisition_profiles
import scraper
import youtube_source


VIDEO_EXTENSIONS = {'.mp4', '.mkv', '.webm', '.mov', '.m4v'}
ARTWORK_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp'}
RESOLUTIONS = {'Any': None, '2160p': 2160, '1440p': 1440, '1080p': 1080,
               '720p': 720, '480p': 480}
COMPATIBLE_VIDEO = {'h264', 'hevc', 'av1', 'vp9'}
COMPATIBLE_AUDIO = {'aac', 'ac3', 'eac3', 'mp3', 'opus', 'vorbis', 'flac'}


class VideoUnavailable(ValueError):
    """A permanent source condition that must not enter the retry loop."""


def canonical_url(url):
    p = urlparse(url)
    host = (p.hostname or '').lower()
    if host in {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtu.be'}:
        media_id = p.path.strip('/') if host == 'youtu.be' else parse_qs(p.query).get('v', [''])[0]
        if not media_id and p.path.startswith('/shorts/'):
            media_id = p.path.split('/')[2]
        if media_id:
            return 'https://www.youtube.com/watch?v=' + media_id
    path = re.sub(r'/DASH_[^/]+\.mp4$', '', p.path.rstrip('/'))
    return urlunparse((p.scheme.lower() or 'https', p.netloc.lower(), path, '', '', ''))


def provider_identity(provider, url, post=None):
    normalized = canonical_url(url)
    if provider == 'youtube':
        return parse_qs(urlparse(normalized).query).get('v', [normalized])[0], normalized
    if provider == 'reddit':
        post = post or {}
        crossposts = post.get('crosspost_parent_list') or []
        original = crossposts[0] if crossposts else post
        media = (original.get('secure_media') or original.get('media') or {}).get('reddit_video') or {}
        fallback = media.get('fallback_url') or normalized
        media_id = (original.get('id') or urlparse(fallback).path.strip('/').split('/')[0]
                    or hashlib.sha256(normalized.encode()).hexdigest()[:24])
        return media_id, canonical_url(fallback)
    return hashlib.sha256(normalized.encode()).hexdigest()[:24], normalized


def fingerprint(provider_id, normalized_url, details=None):
    details = details or {}
    supplied = details.get('media_fingerprint') or details.get('fingerprint') or details.get('sha256')
    if supplied:
        return str(supplied).casefold()
    # Size plus duration is sufficiently specific for discovery-time mirror
    # detection. A duration alone is not: many unrelated videos share it.
    if details.get('filesize') and details.get('duration') is not None:
        dimensions = f"{details.get('width') or ''}x{details.get('height') or ''}"
        stable = f"{details['filesize']}|{details['duration']}|{dimensions}"
        return hashlib.sha256(stable.encode()).hexdigest()
    return hashlib.sha256(f'{provider_id}|{normalized_url}'.encode()).hexdigest()


def profile_limit(profile):
    target = profile.get('resolution', 'Any') if isinstance(profile, dict) else str(profile)
    if target not in RESOLUTIONS:
        raise ValueError('unknown_video_resolution')
    return RESOLUTIONS[target]


def rank_candidate(candidate, profile):
    height = int(candidate.get('resolution') or candidate.get('height') or 0)
    limit = profile_limit(profile)
    # YouTube and Reddit manifests are adaptive: a 2160p upload can still
    # supply a 1080p stream without transcoding. Fixed releases (for example
    # an interactive indexer result) must be rejected when they exceed the cap.
    adaptive = candidate.get('provider') in {'youtube', 'reddit'}
    if limit is not None and height > limit and not adaptive:
        return None
    source = int(candidate.get('source_quality') or candidate.get('sourceQuality') or 0)
    bitrate = int(candidate.get('bitrate') or candidate.get('tbr') or 0)
    video_codec = (candidate.get('video_codec') or candidate.get('vcodec') or '').split('.')[0].lower()
    audio_codec = (candidate.get('audio_codec') or candidate.get('acodec') or '').split('.')[0].lower()
    compatibility = int(video_codec in COMPATIBLE_VIDEO) + int(not audio_codec or audio_codec in COMPATIBLE_AUDIO)
    no_reencode = int(not candidate.get('requires_transcode') and not candidate.get('requiresTranscode'))
    score = (min(height, limit) if limit is not None and height else height,
             source, bitrate, compatibility, no_reencode)
    return dict(candidate, rank=score)


def choose_candidate(candidates, profile):
    ranked = [rank_candidate(c, profile) for c in candidates]
    ranked = [c for c in ranked if c is not None]
    return max(ranked, key=lambda c: c['rank']) if ranked else None


def probe(path):
    path = Path(path)
    if not path.is_file() or path.stat().st_size <= 0:
        raise ValueError('empty_or_missing_video')
    p = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                        'format=duration,format_name:stream=codec_type,codec_name,width,height,bit_rate',
                        '-of', 'json', str(path)], capture_output=True, text=True, timeout=60)
    if p.returncode:
        raise ValueError('invalid_video')
    data = json.loads(p.stdout)
    if not any(s.get('codec_type') == 'video' for s in data.get('streams', [])):
        raise ValueError('no_video_stream')
    if float(data.get('format', {}).get('duration') or 0) <= 0:
        raise ValueError('invalid_duration')
    return data


def paths_overlap(first, second):
    a, b = Path(first).resolve(), Path(second).resolve()
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def validate_roots(audio_root, video_root):
    if not Path(audio_root).is_absolute() or not Path(video_root).is_absolute():
        raise ValueError('media_roots_must_be_absolute')
    if paths_overlap(audio_root, video_root):
        raise ValueError('audio_and_video_roots_overlap')
    return {'audioRoot': str(Path(audio_root)), 'videoRoot': str(Path(video_root))}


def _safe(value, limit=120):
    value = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', ' ', value)
    return re.sub(r'\s+', ' ', value).strip(' .')[:limit] or 'Untitled'


def video_name(asset, candidate, extension, root):
    published = int(asset['published'] or 0)
    date = dt.datetime.fromtimestamp(published, dt.timezone.utc) if published else dt.datetime.now(dt.timezone.utc)
    provider = _safe(candidate.get('provider') or 'source', 24)
    source_id = _safe(candidate.get('provider_id') or hashlib.sha256(asset['key'].encode()).hexdigest()[:16], 64)
    base = f'{date:%Y-%m-%d} - {_safe(asset["title"])} [{provider}-{source_id}]{extension.lower()}'
    destination = Path(root).resolve() / _safe(asset['creator'], 100) / f'{date:%Y}' / base
    if not destination.resolve().is_relative_to(Path(root).resolve()):
        raise ValueError('video_path_outside_library')
    return destination


def ensure_asset_rows(db, recording_key, *, video_wanted=False, source_url=None, provider_id=None):
    row = db.execute('SELECT state,saved_path,attempts,retry_after,error,acquired FROM assets WHERE key=?',
                     (recording_key,)).fetchone()
    if not row:
        raise ValueError('recording_not_found')
    audio_state = 'wanted' if row['state'] == 'pending' else row['state']
    db.execute('''INSERT OR IGNORE INTO media_assets
                  (recording_key,media_kind,wanted,state,saved_path,attempts,retry_after,error,acquired)
                  VALUES (?,'Audio',?,?,?,?,?,?,?)''',
               (recording_key, int(row['state'] != 'suppressed'), audio_state, row['saved_path'],
                row['attempts'], row['retry_after'], row['error'], row['acquired']))
    if video_wanted:
        db.execute('''INSERT INTO media_assets(recording_key,media_kind,wanted,state,source_url,provider_id)
                      VALUES (?,'Video',1,'wanted',?,?)
                      ON CONFLICT(recording_key,media_kind) DO UPDATE SET
                      wanted=CASE WHEN media_assets.state IN ('imported','suppressed','cancelled') THEN media_assets.wanted ELSE 1 END,
                      state=CASE WHEN media_assets.state IN ('imported','downloading','suppressed','cancelled') THEN media_assets.state ELSE 'wanted' END,
                      source_url=COALESCE(excluded.source_url,media_assets.source_url),
                      provider_id=COALESCE(excluded.provider_id,media_assets.provider_id),error=NULL''',
                   (recording_key, source_url, provider_id))


def add_candidate(db, recording_key, provider, url, post=None, details=None, interactive=False):
    provider_id, normalized = provider_identity(provider, url, post)
    details = details or {}
    fp = fingerprint(provider_id, normalized, details)
    duplicate = db.execute('''SELECT recording_key FROM video_candidates
                              WHERE (provider=? AND provider_id=?) OR normalized_url=? OR fingerprint=? LIMIT 1''',
                           (provider, provider_id, normalized, fp)).fetchone()
    if duplicate:
        # Cross-posts and alternate YouTube URLs point at the original recording.
        return duplicate['recording_key'], False
    db.execute('''INSERT INTO video_candidates(recording_key,provider,provider_id,url,normalized_url,fingerprint,
                  resolution,source_quality,bitrate,video_codec,audio_codec,container,requires_transcode,interactive_only,details)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(provider,provider_id) DO UPDATE SET details=excluded.details''',
               (recording_key, provider, provider_id, url, normalized, fp,
                details.get('height'), details.get('quality') or 0, details.get('tbr') or 0,
                details.get('vcodec'), details.get('acodec'), details.get('ext'),
                int(details.get('requires_transcode', False)), int(interactive), json.dumps(details)))
    ensure_asset_rows(db, recording_key, video_wanted=not interactive,
                      source_url=normalized, provider_id=provider_id)
    return recording_key, True


def _recording(db, core, sid, source, creator, title, url, published):
    existing = core.lookup(db, sid) or core.lookup(db, core.canonical(url))
    if existing:
        return existing['key']
    core.enqueue(db, sid, source, creator, title, [['youtube' if 'youtu' in url else 'reddit_media', url]], published)
    return core.lookup(db, sid)['key']


def _job_cursor(row):
    if not row or not row['cursor']:
        return {'phase': 'known', 'index': 0}
    try:
        value = json.loads(row['cursor'])
    except (TypeError, ValueError, json.JSONDecodeError):
        return {'phase': 'known', 'index': 0}
    return value if isinstance(value, dict) else {'phase': 'known', 'index': 0}


def _backfill_checkpoint(db, job_id, discovered, eligible, total, cursor):
    updated = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    db.execute('''UPDATE backfill_jobs SET discovered=?,eligible=?,total=?,cursor=?,updated=?
                  WHERE id=?''',
               (discovered, eligible, total, json.dumps(cursor), updated, job_id))
    db.commit()


def _video_monitoring_enabled(db, creator_id):
    row = db.execute('SELECT monitor_video FROM creators WHERE id=?', (creator_id,)).fetchone()
    return bool(row and row[0])


def _creator_config(db, cfg, creator_name):
    columns={column[1] for column in db.execute('PRAGMA table_info(creators)')}
    follow="CASE WHEN c.follow_mode='explicit' AND c.follow_mode_review=0 THEN 'explicit' ELSE 'discovered' END" if 'follow_mode_review' in columns else ('c.follow_mode' if 'follow_mode' in columns else "'discovered'")
    row = db.execute('SELECT p.settings,'+follow+''' AS follow_mode FROM profiles p JOIN creators c ON c.profile_id=p.id
                        WHERE c.name=?''', (creator_name,)).fetchone()
    result=acquisition_profiles.discovery_config(cfg, json.loads(row[0]) if row else {})
    if row and row['follow_mode']=='explicit':result['_explicit_follow']=True
    return result


def _reddit_video_duration(post):
    crossposts = post.get('crosspost_parent_list') or []
    original = crossposts[0] if crossposts else post
    media = (original.get('secure_media') or original.get('media') or {}).get('reddit_video') or {}
    value = media.get('duration')
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def reddit_video_targets(post, minimum_duration=180):
    """Return automatic video targets from an approved Reddit post."""
    if post.get('over_18'):
        return []
    urls = [post.get('url_overridden_by_dest') or post.get('url', '')]
    urls += re.findall(r'https?://[^\s<>()]+', post.get('selftext', '') or '')
    result = []
    for url in urls:
        host = (urlparse(url).hostname or '').lower()
        provider = ('youtube' if host in {'youtube.com', 'www.youtube.com', 'youtu.be',
                                          'm.youtube.com', 'music.youtube.com'} else
                    'reddit' if host == 'v.redd.it' else None)
        if not provider:
            continue
        duration = _reddit_video_duration(post) if provider == 'reddit' else None
        if duration is not None and duration < float(minimum_duration):
            continue
        normalized = canonical_url(url)
        item = (provider, normalized)
        if item not in result:
            result.append(item)
    return result


def backfill(db, cfg, secrets, args, core):
    creator_id = int(args['creatorId'])
    creator = db.execute('SELECT * FROM creators WHERE id=?', (creator_id,)).fetchone()
    if not creator:
        raise ValueError('creator_not_found')
    cfg = _creator_config(db, cfg, creator['name'])
    job = db.execute("SELECT * FROM backfill_jobs WHERE creator_id=? AND media_kind='Video' ORDER BY started DESC LIMIT 1",
                     (creator_id,)).fetchone()
    resumable = bool(job and job['state'] in {'queued', 'running', 'interrupted', 'failed', 'cancelled'}
                     and job['cursor'])
    job_id = job['id'] if resumable else hashlib.sha256(f'{creator_id}:Video'.encode()).hexdigest()[:24]
    now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    db.execute('''INSERT INTO backfill_jobs(id,creator_id,media_kind,state,started,updated)
                  VALUES (?,?,'Video','running',?,?) ON CONFLICT(id) DO UPDATE SET
                  state='running',updated=excluded.updated,finished=NULL,error=NULL,
                  discovered=CASE WHEN ? THEN backfill_jobs.discovered ELSE 0 END,
                  eligible=CASE WHEN ? THEN backfill_jobs.eligible ELSE 0 END,
                  total=CASE WHEN ? THEN backfill_jobs.total ELSE 0 END,
                  cursor=CASE WHEN ? THEN backfill_jobs.cursor ELSE NULL END''',
               (job_id, creator_id, now, now, int(resumable), int(resumable),
                int(resumable), int(resumable)))
    db.commit()
    job = db.execute('SELECT * FROM backfill_jobs WHERE id=?', (job_id,)).fetchone()
    discovered = int(job['discovered'] or 0)
    eligible = int(job['eligible'] or 0)
    total = int(job['total'] or 0)
    cursor = _job_cursor(job)
    if not resumable:
        cursor = {'phase': 'known', 'index': 0}
        _backfill_checkpoint(db, job_id, discovered, eligible, total, cursor)
    try:
        # First convert all already-known provider links without repeating discovery.
        assets = db.execute('SELECT * FROM assets WHERE creator=? ORDER BY published,key',
                            (creator['name'],)).fetchall()
        known_index = int(cursor.get('index', 0)) if cursor.get('phase') == 'known' else len(assets)
        for index, asset in enumerate(assets[known_index:], start=known_index):
            if not _video_monitoring_enabled(db, creator_id):
                raise InterruptedError('video_monitoring_disabled')
            for kind, url in json.loads(asset['targets'] or '[]'):
                provider = 'youtube' if kind == 'youtube' else 'reddit' if urlparse(url).hostname in {'v.redd.it'} else None
                if provider:
                    discovered += 1
                    _, added = add_candidate(db, asset['key'], provider, url)
                    eligible += int(added)
            total += 1
            _backfill_checkpoint(db, job_id, discovered, eligible, total,
                                 {'phase': 'known', 'index': index + 1})
        if cursor.get('phase') == 'known':
            cursor = {'phase': 'youtube', 'channel': 0, 'index': 0}
            _backfill_checkpoint(db, job_id, discovered, eligible, total, cursor)
        identities = db.execute('SELECT kind,handle FROM identities WHERE creator_id=? AND enabled=1', (creator_id,)).fetchall()
        channels = [r['handle'] for r in identities if r['kind'] == 'youtube']
        channel_start = int(cursor.get('channel', 0)) if cursor.get('phase') == 'youtube' else len(channels)
        for channel_index, channel_id in enumerate(channels[channel_start:], start=channel_start):
            channel = {'creator': creator['name'], 'channel_id': channel_id}
            entry_start = int(cursor.get('index', 0)) if (cursor.get('phase') == 'youtube'
                                                            and channel_index == channel_start) else 0
            page_size = max(1, min(500, int(cfg.get('video_history_page_size', 100))))
            page_budget = max(1, int(cfg.get('video_youtube_history_pages', 5)))
            exhausted = False
            for _ in range(page_budget):
                if not _video_monitoring_enabled(db, creator_id):
                    raise InterruptedError('video_monitoring_disabled')
                entries = core.youtube.listing(channel, cfg, entry_start + page_size,
                                               start=entry_start + 1, all_uploads=True)
                for entry in entries:
                    if not _video_monitoring_enabled(db, creator_id):
                        raise InterruptedError('video_monitoring_disabled')
                    discovered += 1
                    ok, _ = core.youtube.eligibility(entry, cfg)
                    if ok:
                        ok, _ = core.title_passes(entry['title'], cfg, trusted=True,
                                                  topic_pattern=core.youtube.TOPIC_PATTERN)
                    if ok:
                        url = 'https://www.youtube.com/watch?v=' + entry['id']
                        key = _recording(db, core, 'youtube:' + entry['id'], 'youtube:' + channel_id,
                                         creator['name'], entry['title'], url, core.youtube.published(entry))
                        _, added = add_candidate(db, key, 'youtube', url, details=entry)
                        eligible += int(added)
                    total += 1
                    entry_start += 1
                    _backfill_checkpoint(db, job_id, discovered, eligible, total,
                                         {'phase': 'youtube', 'channel': channel_index,
                                          'index': entry_start})
                if len(entries) < page_size:
                    exhausted = True
                    break
            if not exhausted:
                updated = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                db.execute("UPDATE backfill_jobs SET state='interrupted',updated=?,error='youtube_history_continuation' WHERE id=?",
                           (updated, job_id)); db.commit()
                return {'id': job_id, 'state': 'interrupted', 'discovered': discovered,
                        'eligible': eligible, 'total': total}
            cursor = {'phase': 'youtube', 'channel': channel_index + 1, 'index': 0}
            _backfill_checkpoint(db, job_id, discovered, eligible, total, cursor)
        if cursor.get('phase') == 'youtube':
            cursor = {'phase': 'reddit', 'subreddit': 0, 'page': 0, 'after': None}
            _backfill_checkpoint(db, job_id, discovered, eligible, total, cursor)
        # Cover both configured feeds and the linked accounts' submitted history.
        # Keep the existing feed cursor format so interrupted scans can resume.
        # Provider identity deduplication is shared across both inventories.
        reddit_handles = {r['handle'].casefold() for r in identities if r['kind'] == 'reddit'}
        continuation_pending = False
        if reddit_handles:
            reddit = core.Reddit(core.HTTP(), secrets.get('reddit', {}))
            inventories = [('reddit', 'subreddit', cfg.get('subreddits', []), reddit.page),
                           ('reddit_accounts', 'account', sorted(reddit_handles), reddit.submitted)]
            for phase, position_key, sources, fetch in inventories:
                if cursor.get('phase') != phase:
                    continue
                source_start = int(cursor.get(position_key, 0))
                for source_index, source in enumerate(sources[source_start:], start=source_start):
                    after = cursor.get('after') if source_index == source_start else None
                    for _ in range(max(1, int(cfg.get('video_reddit_history_pages', 100)))):
                        if not _video_monitoring_enabled(db, creator_id):
                            raise InterruptedError('video_monitoring_disabled')
                        posts, after = fetch(source, after)
                        for post in posts:
                            if not _video_monitoring_enabled(db, creator_id):
                                raise InterruptedError('video_monitoring_disabled')
                            if post.get('author', '').casefold() not in reddit_handles:
                                continue
                            discovered += 1
                            if post.get('over_18'):
                                continue
                            ok, _ = core.title_passes(post.get('title', ''), cfg)
                            if not ok:
                                continue
                            for provider, normalized in reddit_video_targets(
                                    post, cfg.get('youtube_min_duration_seconds', 180)):
                                key = _recording(db, core, 'reddit:' + post['id'], 'reddit:' + source,
                                                 creator['name'], post.get('title', ''), normalized,
                                                 int(post.get('created_utc', 0)))
                                _, added = add_candidate(
                                    db, key, provider, normalized, post=post,
                                    details={'description': post.get('selftext') or '',
                                             'source_page_url': 'https://www.reddit.com' + post['permalink']
                                             if str(post.get('permalink') or '').startswith('/') else ''})
                                eligible += int(added); total += 1
                        next_cursor = ({'phase': phase, position_key: source_index,
                                        'page': 0, 'after': after} if after else
                                       {'phase': phase, position_key: source_index + 1,
                                        'page': 0, 'after': None})
                        _backfill_checkpoint(db, job_id, discovered, eligible, total, next_cursor)
                        if not after:
                            break
                    if after:
                        continuation_pending = True
                        break
                if continuation_pending:
                    break
                if phase == 'reddit':
                    cursor = {'phase': 'reddit_accounts', 'account': 0, 'after': None}
                    _backfill_checkpoint(db, job_id, discovered, eligible, total, cursor)
        if continuation_pending:
            updated = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            db.execute("UPDATE backfill_jobs SET state='interrupted',updated=?,error='reddit_history_continuation' WHERE id=?",
                       (updated, job_id)); db.commit()
            return {'id': job_id, 'state': 'interrupted', 'discovered': discovered,
                    'eligible': eligible, 'total': total}
        finished = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        db.execute("UPDATE backfill_jobs SET state='completed',discovered=?,eligible=?,total=?,cursor=NULL,updated=?,finished=?,error=NULL WHERE id=?",
                   (discovered, eligible, total, finished, finished, job_id)); db.commit()
        return {'id': job_id, 'state': 'completed', 'discovered': discovered,
                'eligible': eligible, 'total': total}
    except InterruptedError as exc:
        finished = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        db.execute("UPDATE backfill_jobs SET state='cancelled',updated=?,finished=?,error=? WHERE id=?",
                   (finished, finished, str(exc), job_id)); db.commit()
        return {'id': job_id, 'state': 'cancelled', 'discovered': discovered,
                'eligible': eligible, 'total': total}
    except Exception as exc:
        failed = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        db.execute("UPDATE backfill_jobs SET state='failed',updated=?,error=? WHERE id=?",
                   (failed, type(exc).__name__, job_id)); db.commit()
        raise


def _nearest_existing(path):
    path = Path(path)
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def _copy_atomic(source, destination, validator, mismatch_error):
    source, destination = Path(source), Path(destination)
    partial = destination.with_name(destination.name + '.asmarr-part')
    expected = _digest(source)
    if destination.exists():
        if _digest(destination) != expected:
            raise ValueError(mismatch_error)
        return expected, False
    try:
        with source.open('rb') as src, partial.open('wb') as dst:
            shutil.copyfileobj(src, dst); dst.flush(); os.fsync(dst.fileno())
        if _digest(partial) != expected:
            raise ValueError(mismatch_error)
        validator(partial); partial.chmod(0o644); os.link(partial, destination); partial.unlink()
        return expected, True
    except Exception:
        partial.unlink(missing_ok=True)
        raise


def _validate_artwork(path):
    path = Path(path)
    if not path.is_file() or path.stat().st_size <= 0:
        raise ValueError('video_artwork_invalid')
    result = subprocess.run(['ffprobe', '-v', 'error', '-f', 'image2', '-select_streams', 'v:0',
                             '-show_entries', 'stream=codec_name', '-of', 'json', str(path)],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError('video_artwork_invalid')
    streams = json.loads(result.stdout).get('streams', [])
    if not streams or streams[0].get('codec_name') not in {'mjpeg', 'png', 'webp'}:
        raise ValueError('video_artwork_invalid')


def import_video(db, cfg, key, source, candidate, audio_importer=None, artwork=None):
    source = Path(source).resolve()
    download_root = Path(cfg.get('download_root', '/mnt/downloads/asmarr')).resolve()
    if not source.is_relative_to(download_root) or source.suffix.lower() not in VIDEO_EXTENSIONS:
        raise ValueError('video_import_path_invalid')
    info = probe(source)
    asset = db.execute('SELECT * FROM assets WHERE key=?', (key,)).fetchone()
    if not asset:
        raise ValueError('recording_not_found')
    cfg = _creator_config(db, cfg, asset['creator'])
    minimum_duration = float(cfg.get('youtube_min_duration_seconds', 0))
    if float(info.get('format', {}).get('duration') or 0) < minimum_duration:
        raise VideoUnavailable('video_below_minimum_duration')
    ensure_asset_rows(db, key, video_wanted=True,
                      source_url=candidate.get('normalized_url') or candidate.get('url'),
                      provider_id=candidate.get('provider_id'))
    root = Path(cfg['video_root']).resolve()
    naming_asset = dict(asset)
    naming_asset['published'] = candidate.get('published') or asset['published']
    destination = video_name(naming_asset, candidate, source.suffix, root)
    destination.parent.mkdir(parents=True, exist_ok=True)
    expected, video_created = _copy_atomic(source, destination, probe, 'video_import_destination_conflict')
    artwork_destination = None
    if artwork:
        artwork = Path(artwork).resolve()
        if (not artwork.is_relative_to(download_root)
                or artwork.suffix.lower() not in ARTWORK_EXTENSIONS):
            if video_created: destination.unlink(missing_ok=True)
            raise ValueError('video_artwork_path_invalid')
        artwork_destination = destination.with_suffix(artwork.suffix.lower().replace('.jpeg', '.jpg'))
        try:
            _copy_atomic(artwork, artwork_destination, _validate_artwork,
                         'video_artwork_destination_conflict')
        except Exception:
            if video_created: destination.unlink(missing_ok=True)
            raise
    now = int(time.time())
    info['asmarr_file'] = {'sha256': expected, 'size': destination.stat().st_size}
    source_info = candidate.get('source_metadata') or {}
    info['asmarr_source'] = {
        'description': str(source_info.get('description') or '')[:8000],
        'published': int(candidate.get('published') or asset['published'] or 0),
        'url': candidate.get('normalized_url') or candidate.get('url') or asset['url'],
    }
    with db:
        db.execute("""UPDATE media_assets SET state='imported',wanted=1,saved_path=?,acquired=?,error=NULL,retry_after=0,details=?
                    WHERE recording_key=? AND media_kind='Video'""",
                   (str(destination), now, json.dumps(info), key))
        _meta_set(db, 'plex_video_pending_paths', sorted(set(_meta_get(db, 'plex_video_pending_paths', [])) | {str(destination)}))
    derived = None
    has_audio = any(s.get('codec_type') == 'audio' for s in info.get('streams', []))
    audio = db.execute("SELECT * FROM media_assets WHERE recording_key=? AND media_kind='Audio'", (key,)).fetchone()
    if has_audio and audio_importer and (not audio or audio['state'] not in {'complete', 'imported'}):
        codec = next((s.get('codec_name') for s in info['streams'] if s.get('codec_type') == 'audio'), '')
        ext = {'aac': '.m4a', 'mp3': '.mp3', 'opus': '.opus', 'flac': '.flac'}.get(codec)
        if ext:
            fd, extracted_name = tempfile.mkstemp(prefix='asmarr-derived-', suffix=ext, dir=download_root)
            os.close(fd); extracted = Path(extracted_name)
            try:
                p = subprocess.run(['ffmpeg','-v','error','-i',str(source),'-vn','-c:a','copy','-y',str(extracted)], timeout=900)
                if p.returncode == 0:
                    try:
                        scraper.tag_audio(extracted, asset['creator'], asset['title'],
                                          naming_asset['published'])
                        derived = audio_importer(db, cfg, key, str(extracted))
                    except Exception as exc:
                        # The validated video has already been atomically imported.
                        # Keep that success independent and leave Audio retryable.
                        reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                        retry = int(time.time()) + 300
                        with db:
                            db.execute("""UPDATE media_assets SET state='failed',wanted=1,
                                          attempts=attempts+1,retry_after=?,error=?
                                          WHERE recording_key=? AND media_kind='Audio'""",
                                       (retry, reason, key))
                            db.execute("""UPDATE assets SET state='failed',attempts=attempts+1,
                                          retry_after=?,error=? WHERE key=? AND state<>'complete'""",
                                       (retry, reason, key))
                        derived = {'status': 'failed', 'error': reason}
            finally:
                extracted.unlink(missing_ok=True)
    return {'status': 'imported', 'path': str(destination), 'sha256': expected,
            'artworkPath': str(artwork_destination) if artwork_destination else None,
            'hasAudio': has_audio, 'derivedAudio': derived}


def _digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _meta_get(db, key, default=None):
    row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _meta_set(db, key, value):
    db.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)', (key, json.dumps(value)))


def _fair_creator_batch(db, rows, limit, cursor_key):
    """Round-robin eligible video rows across creators without reordering a creator's work."""
    if limit <= 0 or not rows:
        return []
    groups = {}
    for row in rows:
        groups.setdefault(row['creator'], []).append(row)
    creators = sorted(groups, key=str.casefold)
    last = _meta_get(db, cursor_key)
    if last:
        after = [name for name in creators if name.casefold() > str(last).casefold()]
        before = [name for name in creators if name.casefold() <= str(last).casefold()]
        creators = after + before
    positions = {name: 0 for name in creators}
    selected = []
    while len(selected) < limit:
        added = False
        for creator in creators:
            position = positions[creator]
            if position >= len(groups[creator]):
                continue
            selected.append(groups[creator][position])
            positions[creator] = position + 1
            added = True
            if len(selected) >= limit:
                break
        if not added:
            break
    if selected:
        _meta_set(db, cursor_key, selected[-1]['creator'])
    return selected


def scan_library(db, cfg):
    """Reconcile externally changed paths without moving or deleting any media."""
    rows = db.execute("""SELECT m.* FROM media_assets m WHERE m.media_kind='Video'
                         AND m.state IN ('imported','missing') AND m.saved_path IS NOT NULL
                         AND EXISTS(SELECT 1 FROM assets a JOIN creators c ON c.name=a.creator WHERE a.key=m.recording_key)""").fetchall()
    if not rows:
        return {'status': 'not_needed', 'changes': []}
    validate_roots(cfg['output_root'], cfg['video_root'])
    root = Path(cfg['video_root']).resolve()
    if not root.is_dir() or not os.access(root, os.R_OK | os.X_OK):
        raise ValueError('video_scan_root_not_accessible')
    # Finish the inventory before any state changes. An unreadable directory
    # must not be mistaken for a batch of deleted files.
    def fail(error):
        raise error
    inventory = {}
    for directory, _, names in os.walk(root, followlinks=False, onerror=fail):
        for name in names:
            path = Path(directory) / name
            if path.suffix.lower() not in VIDEO_EXTENSIONS or path.is_symlink():
                continue
            if path.is_file():
                inventory[str(path)] = path.stat().st_size
    claimed = {str(Path(row['saved_path']).resolve()) for row in rows}
    hashes, updates, changes, pending = {}, [], [], set()
    for row in rows:
        old = str(Path(row['saved_path']).resolve())
        if not Path(old).is_relative_to(root):
            raise ValueError('video_scan_path_outside_root')
        details = json.loads(row['details'] or '{}')
        identity = details.get('asmarr_file') or {}
        new = old if old in inventory else None
        if new and row['state'] == 'missing':
            if identity.get('sha256'):
                hashes[new] = _digest(new)
                if hashes[new] != identity['sha256']:
                    new = None
            else:
                probe(new)
        if new is None and identity.get('sha256'):
            matches = []
            for path, size in inventory.items():
                if path in claimed or size != identity.get('size'):
                    continue
                if path not in hashes:
                    hashes[path] = _digest(path)
                if hashes[path] == identity['sha256']:
                    matches.append(path)
            # Never guess when multiple byte-identical files could be the move.
            if len(matches) == 1:
                new = matches[0]
                claimed.add(new)
        state = 'imported' if new else 'missing'
        if new and not identity:
            details['asmarr_file'] = {'sha256': _digest(new), 'size': inventory[new]}
        if new != old or state != row['state']:
            # An already-missing file should not produce repeated refreshes.
            if new or row['state'] != 'missing':
                change = {'key': row['recording_key'], 'mediaKind': 'Video',
                          'status': state, 'oldPath': old, 'path': new,
                          'change': 'moved' if new and new != old else
                                    'restored' if new else 'missing'}
                changes.append(change)
                pending.add(old)
                if new:
                    pending.add(new)
        updates.append((state, new or old, None if new else 'video_file_missing',
                        json.dumps(details), row['recording_key']))
    with db:
        db.executemany("""UPDATE media_assets SET state=?,saved_path=?,error=?,details=?
                          WHERE recording_key=? AND media_kind='Video'""", updates)
        if pending:
            _meta_set(db, 'plex_video_pending_paths',
                      sorted(set(_meta_get(db, 'plex_video_pending_paths', [])) | pending))
        for change in changes:
            db.execute("INSERT INTO history(at,event,recording_key,details) VALUES(?,?,?,?)",
                       (dt.datetime.now(dt.timezone.utc).isoformat(), 'video-file-' + change['change'],
                        change['key'], json.dumps(change)))
    return {'status': 'ok', 'files': len(inventory), 'changes': changes}


def download_video(db, cfg, key, candidate, audio_importer=None):
    recording = db.execute('SELECT creator FROM assets WHERE key=?', (key,)).fetchone()
    if not recording:
        raise ValueError('recording_not_found')
    cfg = _creator_config(db, cfg, recording['creator'])
    work_root = Path(cfg.get('download_root', '/mnt/downloads/asmarr')).resolve()
    work_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='asmarr-video-', dir=work_root) as work:
        try:
            metadata = youtube_source.run(['--dump-single-json','--skip-download',candidate['url']], cfg, 120)
        except youtube_source.YouTubeError as error:
            reason = str(error)
            if reason == 'youtube_source_unavailable':
                raise VideoUnavailable(reason) from None
            raise ValueError(reason) from None
        try:
            info = json.loads(metadata.stdout)
        except (TypeError, ValueError):
            raise ValueError('video_metadata_invalid') from None
        if not isinstance(info, dict):
            raise ValueError('video_metadata_invalid')
        ok, reason = youtube_source.eligibility(info, cfg)
        if ok:
            ok, reason = scraper.title_passes(info.get('title', ''), cfg,
                                              trusted=True, topic_pattern=youtube_source.TOPIC_PATTERN)
        if not ok:
            raise VideoUnavailable(reason)
        # A degraded YouTube player response can expose only the progressive
        # 360p stream while the upload's HD adaptive streams disappear. Do not
        # turn that temporary source failure into a permanent library import.
        # Allow minor nonstandard display heights (the existing library has
        # 716-line HD recordings) while rejecting the 360p fallback.
        minimum_height = min(700, candidate.get('max_height') or 700)
        available_height = max((int(fmt.get('height') or 0) for fmt in (info.get('formats') or [])
                                if isinstance(fmt, dict) and fmt.get('vcodec') not in (None, 'none')), default=0)
        if available_height < minimum_height:
            youtube_source.pause_quality_failure(cfg)
            raise ValueError('youtube_hd_formats_unavailable')
        # Flat channel listings often omit publication dates. Use validated
        # metadata for video naming without rewriting any existing audio record.
        candidate = dict(candidate, published=youtube_source.published(info),
                         source_metadata={'description': info.get('description') or ''})
        metadata_path = Path(work) / 'source.json'
        metadata_path.write_text(json.dumps(info)); metadata_path.chmod(0o600)
        output = Path(work) / 'video.%(ext)s'
        command = [
                   '--no-progress', '--no-simulate', '--socket-timeout', '20', '--retries', '2',
                   '--write-thumbnail', '--convert-thumbnails', 'jpg',
                   '-f', _format_selector(candidate.get('max_height')), '--print', 'after_move:filepath',
                   '-o', str(output), '--load-info-json', str(metadata_path)]
        try:
            p = youtube_source.run(command, cfg, 7200)
        except youtube_source.YouTubeError as error:
            reason = str(error)
            if reason == 'youtube_source_unavailable':
                raise VideoUnavailable(reason) from None
            raise ValueError(reason) from None
        if not p.stdout.strip():
            raise ValueError('video_download_failed')
        downloaded = Path(p.stdout.strip().splitlines()[-1]).resolve()
        if not downloaded.is_relative_to(Path(work).resolve()) or downloaded.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ValueError('video_download_output_invalid')
        actual_height = max((int(stream.get('height') or 0) for stream in probe(downloaded)['streams']
                             if stream.get('codec_type') == 'video'), default=0)
        if actual_height < minimum_height:
            youtube_source.pause_quality_failure(cfg)
            raise ValueError('youtube_hd_download_unavailable')
        artwork = next((path for path in Path(work).glob('video.*')
                        if path.suffix.lower() in ARTWORK_EXTENSIONS), None)
        return import_video(db, cfg, key, downloaded, candidate, audio_importer, artwork)


def _format_selector(max_height=None):
    if max_height is None:
        return 'bestvideo*+bestaudio/best'
    height = int(max_height)
    if height not in set(RESOLUTIONS.values()):
        raise ValueError('unknown_video_resolution')
    return f'bestvideo*[height<={height}]+bestaudio/best[height<={height}]'


def _process_transfer(db, cfg, row, candidate, audio_importer):
    try:
        return dict(download_video(db, cfg, row['recording_key'], candidate,
                                   audio_importer), key=row['recording_key'])
    except VideoUnavailable as exc:
        reason = str(exc)
        with db:
            db.execute("""UPDATE media_assets SET state='unavailable',error=?,retry_after=0
                        WHERE recording_key=? AND media_kind='Video'""",
                       (reason, row['recording_key']))
        return {'key': row['recording_key'], 'status': 'unavailable',
                'error': reason}
    except ValueError as exc:
        if str(exc) == 'youtube_paused_source':
            # A source-wide block is not a failed attempt for every queued
            # video. Restore the exact queue fields overwritten by preparation,
            # leaving each item eligible for the recovery probe.
            with db:
                db.execute("""UPDATE media_assets SET state=?,error=?,retry_after=?
                              WHERE recording_key=? AND media_kind='Video'""",
                           (row['state'], row['error'], row['retry_after'],
                            row['recording_key']))
            return {'key': row['recording_key'], 'status': 'deferred',
                    'error': 'youtube_paused_source'}
        attempts = int(row['attempts']) + 1
        retry = int(time.time()) + min(86400, 300 * 2 ** min(attempts, 8))
        with db:
            db.execute("""UPDATE media_assets SET state='failed',attempts=?,retry_after=?,error=?
                        WHERE recording_key=? AND media_kind='Video'""",
                       (attempts, retry, str(exc), row['recording_key']))
        return {'key': row['recording_key'], 'status': 'failed', 'error': str(exc)}
    except Exception as exc:
        attempts = int(row['attempts']) + 1
        retry = int(time.time()) + min(86400, 300 * 2 ** min(attempts, 8))
        reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        with db:
            db.execute("""UPDATE media_assets SET state='failed',attempts=?,retry_after=?,error=?
                        WHERE recording_key=? AND media_kind='Video'""",
                       (attempts, retry, reason, row['recording_key']))
        return {'key': row['recording_key'], 'status': 'failed', 'error': reason}


def _process_transfer_connection(database_path, cfg, row, candidate, audio_importer):
    with contextlib.closing(sqlite3.connect(database_path, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=30000')
        db.execute('PRAGMA foreign_keys=ON')
        return _process_transfer(db, cfg, row, candidate, audio_importer)


def process_queue(db, cfg, audio_importer=None):
    root = Path(cfg['video_root'])
    minimum = int(float(cfg.get('video_free_space_gib', 20)) * 1024 ** 3)
    usage_path = _nearest_existing(root)
    free = shutil.disk_usage(usage_path).free
    if free < minimum:
        return {'status': 'paused_low_space', 'available': free, 'required': minimum, 'jobs': []}
    concurrency = max(1, min(4, int(cfg.get('video_concurrency', 1))))
    rows = db.execute("""SELECT m.*,a.creator,a.title,a.published,c.video_quality_profile_id
        FROM media_assets m JOIN assets a ON a.key=m.recording_key JOIN creators c ON c.name=a.creator
        WHERE m.media_kind='Video' AND m.wanted=1 AND c.monitor_video=1
          AND m.state IN ('wanted','failed') AND m.retry_after<=?
        ORDER BY COALESCE(a.published,0) DESC,c.id,a.key""", (int(time.time()),)).fetchall()
    rows = _fair_creator_batch(db, rows, concurrency, 'video_queue_last_creator')
    results = []
    prepared = []
    paused_free = None
    for row in rows:
        # A preceding transfer can cross the threshold during the same bounded
        # batch. Recheck immediately before each new transfer rather than
        # treating the initial value as a reservation for every selected job.
        free = shutil.disk_usage(usage_path).free
        if free < minimum:
            paused_free = free
            break
        candidates = [dict(c) for c in db.execute('SELECT * FROM video_candidates WHERE recording_key=? AND interactive_only=0', (row['recording_key'],))]
        profile = db.execute('SELECT resolution,settings FROM video_quality_profiles WHERE id=?', (row['video_quality_profile_id'],)).fetchone()
        options = {'resolution': profile['resolution'], **json.loads(profile['settings'])} if profile else {'resolution': 'Any'}
        candidate = choose_candidate(candidates, options)
        if not candidate:
            with db: db.execute("UPDATE media_assets SET state='unavailable',error='no_candidate_within_profile' WHERE recording_key=? AND media_kind='Video'", (row['recording_key'],))
            results.append({'key': row['recording_key'], 'status': 'unavailable'}); continue
        candidate['max_height'] = profile_limit(options)
        with db: db.execute("UPDATE media_assets SET state='downloading',error=NULL WHERE recording_key=? AND media_kind='Video'", (row['recording_key'],))
        prepared.append((dict(row), candidate))
    database_path = next((entry[2] for entry in db.execute('PRAGMA database_list')
                          if entry[1] == 'main'), '')
    if concurrency > 1 and len(prepared) > 1 and database_path:
        # Each transfer owns a SQLite connection. Sharing the provider connection
        # across worker threads would violate sqlite3's thread-affinity guarantee.
        with ThreadPoolExecutor(max_workers=concurrency,
                                thread_name_prefix='asmarr-video') as executor:
            futures = [executor.submit(_process_transfer_connection, database_path,
                                       cfg, row, candidate, audio_importer)
                       for row, candidate in prepared]
            results.extend(future.result() for future in futures)
    else:
        # In-memory databases are used by unit tests and cannot be reopened by a
        # worker. Production always has an on-disk database and uses the bounded
        # executor whenever concurrency is greater than one.
        results.extend(_process_transfer(db, cfg, row, candidate, audio_importer)
                       for row, candidate in prepared)
    counts = {'successful': 0, 'failed': 0, 'unavailable': 0, 'deferred': 0}
    for job in results:
        status = job.get('status')
        if status in {'imported', 'complete'}:
            counts['successful'] += 1
        elif status in counts:
            counts[status] += 1
    if paused_free is not None:
        status = 'paused_low_space'
    elif counts['deferred'] and not (counts['successful'] or counts['failed'] or counts['unavailable']):
        status = 'paused_source'
    elif counts['failed']:
        status = 'failed' if not (counts['successful'] or counts['unavailable']) else 'degraded'
    elif counts['unavailable']:
        status = 'degraded'
    else:
        status = 'ok'
    result = {'status': status, 'jobs': results, 'concurrency': concurrency, **counts}
    if paused_free is not None:
        result.update(available=paused_free, required=minimum)
    return result


def plex_library_validation(cfg, secrets):
    validate_roots(cfg['output_root'], cfg['video_root'])
    video_root = Path(cfg['video_root']).resolve()
    # This runs as the ASMarr service account, so the check proves that the
    # configured library root can actually be traversed by the application.
    # Shadow deployments deliberately keep media read-only; write access is
    # granted only by the audited production cutover.
    if not video_root.is_dir() or not os.access(video_root, os.R_OK | os.X_OK):
        raise ValueError('plex_video_root_not_accessible')
    plex = cfg.get('plex', {})
    video = plex.get('video') or {}
    token = secrets.get('plex_token') or plex.get('token')
    if not plex.get('url') or not token or video.get('section_id') is None:
        raise ValueError('plex_video_binding_missing')
    response = requests.get(plex['url'].rstrip('/') + '/library/sections', headers={'X-Plex-Token': token}, timeout=(10, 30))
    response.raise_for_status()
    import xml.etree.ElementTree as et
    section = next((d for d in et.fromstring(response.text).findall('Directory') if d.get('key') == str(video['section_id'])), None)
    if section is None:
        raise ValueError('plex_video_library_unreachable')
    agent = section.get('agent', '')
    scanner = section.get('scanner', '')
    if section.get('type') != 'movie' or (agent not in {'com.plexapp.agents.none', 'tv.plex.agents.none'}
                                         and 'video' not in scanner.casefold()):
        raise ValueError('plex_video_library_must_be_other_videos')
    # Plex includes library roots on each Directory returned by the section
    # inventory. Some versions omit them from /library/sections/{id}, whose
    # response is primarily a media listing, so prefer the authoritative
    # inventory element and retain the older endpoint as a compatibility fallback.
    location_paths = [x.get('path') for x in section.findall('.//Location') if x.get('path')]
    if not location_paths:
        locations = requests.get(plex['url'].rstrip('/') + f'/library/sections/{video["section_id"]}', headers={'X-Plex-Token': token}, timeout=(10,30))
        locations.raise_for_status()
        location_paths = [x.get('path') for x in et.fromstring(locations.text).findall('.//Location') if x.get('path')]
    resolved_locations = {Path(path).resolve() for path in location_paths}
    if any(paths_overlap(cfg['output_root'], path) for path in location_paths):
        raise ValueError('plex_audio_and_video_libraries_overlap')
    if video_root not in resolved_locations:
        raise ValueError('plex_video_root_not_in_library')
    if len(resolved_locations) != 1:
        raise ValueError('plex_video_library_must_be_dedicated')
    return {'status': 'healthy', 'sectionId': video['section_id'], 'title': section.get('title'),
            'type': 'Other Videos', 'rootAccessible': True}


def plex_refresh(db, cfg, secrets):
    pending = _meta_get(db, 'plex_video_pending_paths', [])
    if not pending:
        return {'status': 'not_needed'}
    validation = plex_library_validation(cfg, secrets)
    plex = cfg['plex']; section = str(plex['video']['section_id'])
    token = secrets.get('plex_token') or plex.get('token')
    response = requests.get(plex['url'].rstrip('/') + f'/library/sections/{section}/refresh', headers={'X-Plex-Token': token}, timeout=(10,30))
    response.raise_for_status()
    with db: _meta_set(db, 'plex_video_pending_paths', [])
    return dict(validation, status='refresh_requested', paths=len(pending))
