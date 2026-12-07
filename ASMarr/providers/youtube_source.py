"""Bounded polling and audio extraction for explicitly approved YouTube channels."""
import datetime as dt
import fcntl
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from categories import CATEGORIES

TOPIC_PATTERN = (r'\b(?:asmr|hypno(?:sis|tic|tized|tised)?|trance|relax(?:ation|ing)?|'
                 r'sleep(?:y|ing)?|bedtime|personal\s+attention|soft[ -]spoken|whisper(?:s|ing)?)\b')
TOPIC_PATTERN = '(?:' + TOPIC_PATTERN + '|' + '|'.join(p for _, p in CATEGORIES.values()) + ')'


class YouTubeError(ValueError):
    pass


COOLDOWN_KEY = 'youtube_request_state'
DIAGNOSTIC_KEY = 'youtube_last_diagnostic'
DEFAULT_MINIMUM_INTERVAL = 10


def metadata_failure(stderr):
    """Map yt-dlp diagnostics to safe, stable error codes; never retain stderr."""
    # Warnings often describe fallback attempts even when the terminal error
    # has a different cause. Never promote them into the failure reason.
    message = '\n'.join(line for line in (stderr or '').splitlines()
                        if not line.lstrip().casefold().startswith(('warning:', '[debug]', 'debug:'))).casefold()
    if 'confirm you’re not a bot' in message or "confirm you're not a bot" in message:
        return 'youtube_bot_check'
    # This exact YouTube response is a request-rate limit, not an unavailable
    # upload. Check it before the more general unavailable wording below.
    if 'this content isn’t available, try again later' in message or \
            "this content isn't available, try again later" in message:
        return 'youtube_rate_limited'
    if '429' in message or 'too many requests' in message or 'rate limit' in message:
        return 'youtube_rate_limited'
    if ('po token' in message or 'potoken' in message or 'proof of origin' in message) and \
            any(marker in message for marker in ('required', 'missing', 'not provided', 'invalid')):
        return 'youtube_po_token_required'
    if 'http error 403' in message or 'http error 403: forbidden' in message:
        return 'youtube_http_403'
    if 'http error 404' in message:
        return 'youtube_http_404'
    if 'http error 5' in message:
        return 'youtube_upstream_server_error'
    if any(s in message for s in ('timed out', 'timeout', 'connection refused', 'network is unreachable', 'name or service not known', 'temporary failure in name resolution')):
        return 'youtube_network_error'
    if any(s in message for s in ('javascript runtime', 'js runtime', 'deno not found', 'unable to solve', 'challenge solving failed')):
        return 'youtube_challenge_runtime_failed'
    if (any(s in message for s in ('no video formats found', 'requested format is not available'))
            and any(s in (stderr or '').casefold() for s in
                    ('n challenge solving failed', 'signature solving failed'))):
        return 'youtube_challenge_runtime_failed'
    if any(s in message for s in ('no video formats found', 'requested format is not available', 'no supported javascript runtime')):
        return 'youtube_formats_unavailable'
    if 'sign in' in message or 'login required' in message:
        return 'youtube_authentication_required'
    if any(marker in message for marker in ('video unavailable', 'private video',
            'has been removed', 'this video is not available', 'this video is unavailable',
            'members-only', 'members only', 'age-restricted', 'age restricted')):
        return 'youtube_source_unavailable'
    return 'youtube_metadata_failed'


def _state_connection(cfg):
    path = cfg.get('state_db')
    if not path:
        return None
    try:
        db = sqlite3.connect('file:' + str(path) + '?mode=rw', uri=True, timeout=30)
        db.execute('PRAGMA busy_timeout=30000')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone() is None:
            db.close()
            return None
        return db
    except sqlite3.Error:
        return None


def _request_state(cfg):
    db = _state_connection(cfg)
    if db is None:
        raise YouTubeError('youtube_request_state_unavailable')
    try:
        row = db.execute('SELECT value FROM meta WHERE key=?', (COOLDOWN_KEY,)).fetchone()
        value = json.loads(row[0]) if row else {}
        if not isinstance(value, dict):
            value = {}
        return db, {'blockedUntil': int(value.get('blockedUntil') or 0),
                    'failures': int(value.get('failures') or 0),
                    'lastAttempt': int(value.get('lastAttempt') or 0),
                    'reason': value.get('reason') if isinstance(value.get('reason'), str) else None}
    except (sqlite3.Error, ValueError, TypeError):
        db.close()
        raise YouTubeError('youtube_request_state_unavailable') from None


def _save_request_state(db, state):
    if db is None:
        return
    try:
        db.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)',
                   (COOLDOWN_KEY, json.dumps(state, sort_keys=True)))
        db.commit()
    finally:
        db.close()


def _record_diagnostic(cfg, args, reason, exit_code):
    """Store fixed fields only; never persist arbitrary subprocess output."""
    db = _state_connection(cfg)
    if db is None:
        return
    stage = 'transfer' if '--load-info-json' in args else ('listing' if '--flat-playlist' in args else 'metadata')
    client = cfg.get('youtube_player_client')
    if client not in {'mweb', 'web', 'android', 'ios', 'tv'}:
        client = None
    record = {'stage': stage, 'reason': reason, 'exitCode': exit_code,
              'client': client, 'timestamp': int(time.time())}
    try:
        db.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)',
                   (DIAGNOSTIC_KEY, json.dumps(record, sort_keys=True)))
        db.commit()
    finally:
        db.close()


def _pause_source(cfg, reason):
    db, state = _request_state(cfg)
    state['failures'] = min(5, state['failures'] + 1)
    state['reason'] = reason
    state['blockedUntil'] = int(time.time()) + min(86400, 3600 * 2 ** (state['failures'] - 1))
    _save_request_state(db, state)


def pause_quality_failure(cfg, reason='youtube_hd_formats_unavailable'):
    """Pause a source whose usable media formats have lost expected quality."""
    _record_diagnostic(cfg, [], reason, None)
    _pause_source(cfg, reason)


def _lock_path(cfg):
    configured = cfg.get('youtube_lock_file')
    if configured:
        return Path(configured)
    state = cfg.get('state_db')
    return Path(state).with_name('youtube.lock') if state else Path('/tmp/asmarr-youtube.lock')


def run(args, cfg, timeout=120):
    """Run one anonymous YouTube extraction with global pacing and cooldown.

    The lock is intentionally held for the subprocess lifetime. yt-dlp makes
    several player requests per operation; releasing it earlier would let the
    video worker and audio worker defeat the shared request budget.
    """
    lock_path = _lock_path(cfg)
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        db, state = _request_state(cfg)
        now = int(time.time())
        if state['blockedUntil'] > now:
            if db is not None:
                db.close()
            raise YouTubeError('youtube_paused_source')
        interval = max(DEFAULT_MINIMUM_INTERVAL, int(cfg.get('youtube_minimum_interval_seconds', DEFAULT_MINIMUM_INTERVAL)))
        wait = state['lastAttempt'] + interval - now
        if wait > 0:
            time.sleep(wait)
        state['lastAttempt'] = int(time.time())
        _save_request_state(db, state)
        try:
            result = subprocess.run(command(cfg) + args, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as error:
            reason = 'youtube_' + type(error).__name__
            _record_diagnostic(cfg, args, reason, None)
            _pause_source(cfg, reason)
            raise YouTubeError(reason) from None
        if result.returncode:
            reason = metadata_failure(result.stderr)
            if reason == 'youtube_metadata_failed' and '--load-info-json' in args:
                reason = 'youtube_transfer_failed'
            _record_diagnostic(cfg, args, reason, result.returncode)
            # Unknown metadata failures may also be an upstream block. Pause
            # rather than trying the entire backlog while the cause is unclear.
            if reason in {'youtube_bot_check', 'youtube_rate_limited', 'youtube_metadata_failed',
                          'youtube_http_403', 'youtube_upstream_server_error', 'youtube_network_error',
                          'youtube_challenge_runtime_failed', 'youtube_po_token_required',
                          'youtube_authentication_required', 'youtube_transfer_failed'}:
                _pause_source(cfg, reason)
            raise YouTubeError(reason)
        # A successful recovery probe is the only event that clears a cooldown
        # streak. Informational PO-token warnings on success are ignored.
        db, state = _request_state(cfg)
        if state['failures']:
            state.update(blockedUntil=0, failures=0, reason=None)
            _save_request_state(db, state)
        elif db is not None:
            db.close()
        return result


def command(cfg):
    binary = cfg.get('youtube_binary', '/usr/local/bin/yt-dlp')
    plugin_directory = str(Path(binary).parent / 'yt-dlp-plugins')
    args = [binary,
            '--ignore-config', '--no-plugin-dirs', '--plugin-dirs', plugin_directory,
            '--no-cache-dir', '--no-playlist',
            '--js-runtimes', 'deno:' + cfg.get('youtube_deno', '/usr/local/bin/deno'),
            '--socket-timeout', '20', '--retries', '2', '--extractor-retries', '2',
            '--sleep-requests', '1']
    cookies_file = cfg.get('youtube_cookies_file')
    if cookies_file:
        args.extend(['--cookies', str(cookies_file)])
    player_client = cfg.get('youtube_player_client')
    if player_client:
        args.extend(['--extractor-args', 'youtube:player_client=' + player_client])
    provider_url = cfg.get('youtube_pot_provider_base_url')
    if provider_url:
        args.extend(['--extractor-args',
                     'youtubepot-bgutilhttp:base_url=' + str(provider_url)])
    return args


def run_json(args, cfg, timeout=120):
    try:
        r = run(args, cfg, timeout)
    except YouTubeError:
        raise
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise YouTubeError('youtube_invalid_json') from None


def listing(channel, cfg, limit=None, *, start=1, all_uploads=False):
    cid = channel['channel_id']
    if not re.fullmatch(r'UC[\w-]{22}', cid):
        raise YouTubeError('youtube_invalid_channel_id')
    if type(start) is not int or start < 1:
        raise YouTubeError('youtube_invalid_listing_start')
    url = ('https://www.youtube.com/playlist?list=UU' + cid[2:] if all_uploads else
           'https://www.youtube.com/channel/' + cid + '/videos')
    data = run_json(['--flat-playlist', '--dump-single-json', '--skip-download',
                     '--playlist-start', str(start),
                     '--playlist-end', str(limit or cfg.get('youtube_poll_limit', 50)),
                     url], cfg)
    if data.get('channel_id') != cid or not isinstance(data.get('entries'), list):
        raise YouTubeError('youtube_channel_identity_mismatch')
    entries = data['entries']
    if any(not isinstance(e, dict) or not re.fullmatch(r'[\w-]{11}', e.get('id', ''))
           or not e.get('title') for e in entries):
        raise YouTubeError('youtube_malformed_listing')
    return entries


def eligibility(info, cfg):
    if info.get('live_status') in {'is_live', 'is_upcoming', 'post_live'} or info.get('is_live'):
        return False, 'youtube_live_or_upcoming'
    if info.get('availability') not in {None, 'public', 'unlisted'}:
        return False, 'youtube_not_public'
    if (info.get('age_limit') or 0) >= 18:
        return False, 'youtube_age_restricted'
    duration = info.get('duration')
    if duration is None or duration < cfg.get('youtube_min_duration_seconds', 180):
        return False, 'youtube_short_or_unknown_duration'
    if re.search(r'(?i)\b(?:trailer|teaser|announcement|channel update|q\s*&\s*a)\b', info.get('title', '')):
        return False, 'youtube_promotional_or_discussion'
    return True, 'accepted'


def metadata(url, cfg):
    info = run_json(['--dump-single-json', '--skip-download', url], cfg)
    channels = {c['channel_id']: c for c in cfg.get('youtube_channels', [])}
    channel = channels.get(info.get('channel_id'))
    if channel is None:
        raise YouTubeError('youtube_channel_not_approved')
    ok, reason = eligibility(info, cfg)
    if not ok:
        raise YouTubeError(reason)
    return info, channel


def published(info):
    stamp = info.get('release_timestamp') or info.get('timestamp')
    if stamp:
        return int(stamp)
    date = info.get('upload_date')
    if date:
        try:
            return int(dt.datetime.strptime(date, '%Y%m%d').replace(tzinfo=dt.timezone.utc).timestamp())
        except ValueError:
            pass
    return 0


def download(info, workdir, cfg):
    workdir = Path(workdir)
    metadata_path = workdir / 'source.json'
    metadata_path.write_text(json.dumps(info))
    metadata_path.chmod(0o600)
    args = ['--quiet', '--no-progress', '--no-simulate',
            '--load-info-json', str(metadata_path),
            '-f', 'bestaudio[ext=m4a]/bestaudio/best[acodec!=none]', '-x', '--audio-format', 'm4a',
            '--max-filesize', str(cfg.get('max_file_bytes', 2147483648)),
            '--fragment-retries', '2', '--abort-on-unavailable-fragments',
            '--print', 'after_move:filepath', '-o', str(workdir / 'audio.%(ext)s')]
    try:
        r = run(args, cfg, 900)
    except YouTubeError:
        raise
    if not r.stdout.strip():
        raise YouTubeError('youtube_download_failed')
    output = Path(r.stdout.strip().splitlines()[-1])
    if output.resolve() != (workdir / 'audio.m4a').resolve() or not output.is_file():
        raise YouTubeError('youtube_unexpected_output')
    if output.stat().st_size > cfg.get('max_file_bytes', 2147483648):
        raise YouTubeError('youtube_file_too_large')
    try:
        probe = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a:0',
                                '-show_entries', 'stream=bit_rate', '-of', 'json', str(output)],
                               capture_output=True, text=True, timeout=30, check=True)
        streams = json.loads(probe.stdout)['streams']
        bitrate = int(streams[0]['bit_rate'])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
        raise YouTubeError('youtube_audio_probe_failed') from None
    if bitrate < 120000:
        pause_quality_failure(cfg, 'youtube_audio_bitrate_unavailable')
        raise YouTubeError('youtube_audio_bitrate_unavailable')
    return output
