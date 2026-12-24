"""Backed-up production upgrade with explicit existing-video preservation.

This is not cutover approval or live video acceptance. It preserves the original
audio evidence, verifies the replacement in isolation, and restores scheduling.
No media, source settings, client configuration, or creator opt-ins are changed.
Default first-video upgrades still require no video state. Follow-up upgrades
require explicit opt-in, exact prior certification, and expanded preservation.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

import requests
import urllib3
from release_integrity import artifact_hash
from runtime_fixtures import TESTS, verify_fixture_files
from shadow_deploy import extract_payload, invariants as audio_invariants

DB = Path('/var/lib/asmarr/asmarr.db')
APPLICATION = Path('/opt/asmarr')
CONFIG = Path('/etc/asmarr')
ACCEPTANCE = Path('/var/lib/asmarr/acceptance')
BACKUPS = Path('/root/asmarr-rollout-backups')
RUNTIME = DB.parent / 'deployed-release-runtime.json'
OPS = Path(__file__).resolve().parent
MAINTENANCE_DROPIN = Path('/run/systemd/system/asmarr.service.d/90-asmarr-upgrade-maintenance.conf')
EMERGENCY_DROPINS = Path('/etc/systemd/system/asmarr.service.d')
MAINTENANCE_CONTENT = '[Service]\nEnvironment=ASMARR_MAINTENANCE_HOLD=1\n'
SYSTEMD_UNITS = Path('/etc/systemd/system')
YOUTUBE_RUNTIME_DROPIN = SYSTEMD_UNITS / 'asmarr.service.d/30-asmarr-youtube-runtime.conf'
YOUTUBE_PROVIDER_UNIT = SYSTEMD_UNITS / 'asmarr-bgutil-provider.service'
YOUTUBE_RUNTIME_DROPIN_CONTENT = ('[Unit]\n'
                                  'Requires=asmarr-bgutil-provider.service\n'
                                  'After=asmarr-bgutil-provider.service\n')
LEGACY_YOUTUBE_RUNTIME = {
    'youtube_binary': ('/usr/local/bin/yt-dlp', '/opt/asmarr/toolchain/yt-dlp'),
    'youtube_deno': ('/usr/local/bin/deno', '/opt/asmarr/toolchain/deno'),
}
YOUTUBE_RUNTIME_SETTINGS = {
    'youtube_player_client': 'null',
    'youtube_pot_provider_base_url': 'null',
}
_video_digest_cache = None


def clear_video_digest_cache():
    if _video_digest_cache is not None:
        _video_digest_cache.clear()


def existing_video_state():
    """Full preservation boundary for upgrades after video enrollment exists."""
    digest = lambda value: hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True) as db:
        tables = ('creators','identities','settings','video_candidates','backfill_jobs','queue','downloads','aliases','creator_exclusions')
        rows = {}
        for table in tables:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone()
            # The removal migration adds an empty exclusions table; absent and
            # empty are equivalent, but preexisting exclusions must be retained.
            rows[table] = sorted(db.execute('SELECT * FROM '+table).fetchall(),key=repr) if exists else []
        rows['video'] = db.execute("SELECT * FROM media_assets WHERE media_kind='Video' ORDER BY recording_key").fetchall()
        resumable = db.execute("SELECT count(*) FROM backfill_jobs b JOIN creators c ON c.id=b.creator_id WHERE c.monitor_video=1 AND b.state IN ('queued','running','failed','interrupted')").fetchone()[0]
        transfers = db.execute("SELECT count(*) FROM queue WHERE state IN ('submitting','downloading','importing')").fetchone()[0]
        root_row = db.execute("SELECT value FROM settings WHERE key='video.root'").fetchone()
        root = Path(root_row[0]) if root_row else None
        media = []
        for path, state, details in db.execute("SELECT saved_path,state,details FROM media_assets WHERE media_kind='Video' AND saved_path IS NOT NULL"):
            path = Path(path)
            if root is None or path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                raise ValueError('preserved_video_outside_library')
            if not path.is_file():
                if state == 'imported':raise ValueError('preserved_imported_video_missing')
                media.append((str(path),'missing'));continue
            before = path.stat()
            identity=(before.st_size,before.st_mtime_ns,before.st_ctime_ns,before.st_ino)
            cached=_video_digest_cache.get(str(path)) if _video_digest_cache is not None else None
            if cached is not None and cached[0]==identity:
                sha=cached[1]
            else:
                with path.open('rb') as stream:sha = hashlib.file_digest(stream,'sha256').hexdigest()
            after = path.stat()
            if identity!=(after.st_size,after.st_mtime_ns,after.st_ctime_ns,after.st_ino):
                raise ValueError('preserved_video_changed_during_audit')
            if _video_digest_cache is not None:
                _video_digest_cache[str(path)]=(identity,sha)
            expected = json.loads(details or '{}').get('asmarr_file',{}).get('sha256')
            if expected and expected != sha:raise ValueError('preserved_video_digest_mismatch')
            media.append((str(path),before.st_size,before.st_mtime_ns,before.st_ino,sha))
        # Retain artwork/untracked files as well, without following symlinks.
        inventory = []
        if root and root.exists():
            def fail(error):raise error
            for folder, directories, files in os.walk(root,followlinks=False,onerror=fail):
                for name in sorted(directories+files):
                    path=Path(folder)/name;info=path.lstat()
                    inventory.append((str(path),info.st_mode,info.st_size,info.st_mtime_ns,info.st_ino))
        configuration = []
        for path in sorted(CONFIG.rglob('*')):
            if path.is_symlink():raise ValueError('protected_config_symlink_requires_review')
            if path.is_file():
                info=path.stat();configuration.append((str(path.relative_to(CONFIG)),hashlib.sha256(path.read_bytes()).hexdigest(),info.st_mode,info.st_uid,info.st_gid))
        commands_exist = db.execute("SELECT 1 FROM sqlite_master WHERE name='commands'").fetchone()
        queued = sorted(db.execute("SELECT * FROM commands WHERE state='queued'").fetchall(), key=repr) if commands_exist else []
        running = db.execute("SELECT count(*) FROM commands WHERE state='running'").fetchone()[0] if commands_exist else 0
        tasks_exist = db.execute("SELECT 1 FROM sqlite_master WHERE name='tasks'").fetchone()
        schedule = db.execute('SELECT name,enabled,next_run FROM tasks ORDER BY name').fetchall() if tasks_exist else []
        running_backfills = db.execute("SELECT count(*) FROM backfill_jobs WHERE state='running'").fetchone()[0]
        media_transfers = db.execute("SELECT count(*) FROM media_assets WHERE state IN ('downloading','importing')").fetchone()[0]
        return {'videoPreservationHash':digest(rows),'videoFilesHash':digest(sorted(media,key=repr)),
                'videoInventoryHash':digest(sorted(inventory,key=repr)),'protectedConfigHash':digest(configuration),
                'resumableBackfills':resumable,'activeDownloadJobs':transfers,
                'queuedCommandsHash':digest(queued),'queuedCommandsCount':len(queued),
                'runningCommands':running,'runningBackfills':running_backfills,
                'activeMediaTransfers':media_transfers,'taskScheduleHash':digest(schedule)}


def invariants():
    return dict(audio_invariants(), **existing_video_state())


def protected_json(path, value, mode=0o600):
    temporary = path.with_name(path.name + '.upgrade-tmp')
    with temporary.open('x') as output:
        temporary.chmod(mode)
        json.dump(value, output, indent=2)
        output.flush(); os.fsync(output.fileno())
    if mode == 0o640:
        owner = DB.stat(); os.chown(temporary, owner.st_uid, owner.st_gid)
    temporary.replace(path)


def _regular_file_state(path, allow_missing=False):
    """Return the exact state needed to restore one reviewed managed file."""
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        if allow_missing:
            return {'path': str(path), 'exists': False}
        raise ValueError('required_runtime_file_missing')
    if path.is_symlink() or not path.is_file():
        raise ValueError('runtime_file_requires_operator_review')
    info = path.stat()
    return {'path': str(path), 'exists': True, 'content': path.read_bytes(),
            'mode': info.st_mode & 0o7777, 'uid': info.st_uid, 'gid': info.st_gid}


def _atomic_owned_write(path, content, mode=0o644, uid=0, gid=0, expected_parent=None):
    """Atomically write a reviewed regular file without following links."""
    path = Path(path)
    parent = path.parent
    parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    parent_state = parent.stat()
    if parent.is_symlink():
        raise ValueError('runtime_file_parent_requires_operator_review')
    if expected_parent is None:
        valid_parent = parent_state.st_uid == 0 and not parent_state.st_mode & 0o022
    else:
        owner_uid, owner_gid, parent_mode = expected_parent
        valid_parent = (parent_state.st_uid == owner_uid and parent_state.st_gid == owner_gid
                        and (parent_state.st_mode & 0o7777) == parent_mode)
    if not valid_parent:
        raise ValueError('runtime_file_parent_requires_operator_review')
    if path.exists() or path.is_symlink():
        _regular_file_state(path)
    descriptor, temporary_name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, 'wb') as output:
            output.write(content)
            output.flush(); os.fsync(output.fileno())
        os.chmod(temporary, mode)
        os.chown(temporary, uid, gid)
        temporary.replace(path)
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(directory)
        finally: os.close(directory)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _yaml_scalar_line(text, key):
    matches = list(re.finditer(r'(?m)^(?P<prefix>[ \t]*' + re.escape(key) +
                              r':[ \t]*)(?P<value>[^#\r\n]*?)(?P<suffix>[ \t]*(?:#.*)?)$', text))
    if len(matches) != 1:
        raise ValueError('youtube_runtime_setting_requires_operator_review')
    return matches[0]


def migrate_youtube_runtime_config(path=CONFIG / 'sources.yaml'):
    """Apply only the reviewed anonymous yt-dlp runtime configuration delta."""
    state = _regular_file_state(path)
    text = state['content'].decode('utf-8')
    revised = text
    for key, (old, new) in LEGACY_YOUTUBE_RUNTIME.items():
        match = _yaml_scalar_line(revised, key)
        if match.group('value').strip() != old:
            raise ValueError('youtube_runtime_setting_requires_operator_review')
        revised = revised[:match.start()] + match.group('prefix') + new + match.group('suffix') + revised[match.end():]
    for key, expected in YOUTUBE_RUNTIME_SETTINGS.items():
        matches = list(re.finditer(r'(?m)^[ \t]*' + re.escape(key) + r':[ \t]*(?P<value>[^#\r\n]*?)[ \t]*(?:#.*)?$', revised))
        if len(matches) > 1:
            raise ValueError('youtube_runtime_setting_requires_operator_review')
        if matches:
            if matches[0].group('value').strip() != expected:
                raise ValueError('youtube_runtime_setting_requires_operator_review')
        else:
            revised += ('' if revised.endswith('\n') else '\n') + key + ': ' + expected + '\n'
    updated = revised.encode('utf-8')
    # /etc/asmarr is intentionally private to the service account.  It is
    # permitted only when it exactly matches the protected source file's owner
    # and restrictive directory mode; all other managed files retain the
    # root-owned-parent requirement in _atomic_owned_write.
    _atomic_owned_write(path, updated, state['mode'], state['uid'], state['gid'],
                        expected_parent=(state['uid'], state['gid'], 0o700))
    return {'state': state, 'updated': updated,
            'beforeSha256': hashlib.sha256(state['content']).hexdigest(),
            'afterSha256': hashlib.sha256(updated).hexdigest(),
            'changedKeys': sorted((*LEGACY_YOUTUBE_RUNTIME, *YOUTUBE_RUNTIME_SETTINGS))}


def rollback_youtube_runtime_config(migration):
    state = migration['state']
    current = _regular_file_state(state['path'])
    if current['content'] != migration['updated']:
        raise ValueError('youtube_runtime_config_changed_during_rollback')
    _atomic_owned_write(state['path'], state['content'], state['mode'], state['uid'], state['gid'],
                        expected_parent=(state['uid'], state['gid'], 0o700))


def installed_youtube_runtime_matches(stage):
    """Recognize an already migrated runtime without rewriting its source config."""
    config = (CONFIG / 'sources.yaml').read_text()
    for key, expected in {**{k: v[1] for k, v in LEGACY_YOUTUBE_RUNTIME.items()},
                          **YOUTUBE_RUNTIME_SETTINGS}.items():
        if _yaml_scalar_line(config, key).group('value').strip() != expected:
            return False
    for installed, packaged in ((YOUTUBE_PROVIDER_UNIT, stage / 'packaging/asmarr-bgutil-provider.service'),
                                (YOUTUBE_RUNTIME_DROPIN, stage / 'packaging/asmarr-youtube-runtime.conf')):
        if _regular_file_state(installed)['content'] != _regular_file_state(packaged)['content']:
            return False
    return True


def install_youtube_runtime_units(stage):
    """Install only ASMarr's new provider unit and dependency drop-in."""
    provider_source = Path(stage) / 'packaging/asmarr-bgutil-provider.service'
    dropin_source = Path(stage) / 'packaging/asmarr-youtube-runtime.conf'
    provider = _regular_file_state(provider_source)
    dropin = _regular_file_state(dropin_source)
    if dropin['content'] != YOUTUBE_RUNTIME_DROPIN_CONTENT.encode():
        raise ValueError('youtube_runtime_dropin_release_mismatch')
    previous = {'provider': _regular_file_state(YOUTUBE_PROVIDER_UNIT, allow_missing=True),
                'dropin': _regular_file_state(YOUTUBE_RUNTIME_DROPIN, allow_missing=True)}
    if any(prior['exists'] for prior in previous.values()):
        raise ValueError('youtube_runtime_unit_requires_operator_review')
    _atomic_owned_write(YOUTUBE_PROVIDER_UNIT, provider['content'], 0o644, 0, 0)
    _atomic_owned_write(YOUTUBE_RUNTIME_DROPIN, dropin['content'], 0o644, 0, 0)
    previous['provider']['expected'] = provider['content']
    previous['dropin']['expected'] = dropin['content']
    subprocess.run(['systemctl', 'daemon-reload'], check=True, timeout=30)
    return previous


def rollback_youtube_runtime_units(previous):
    for prior in previous.values():
        path = Path(prior['path'])
        if prior['exists']:
            _atomic_owned_write(path, prior['content'], prior['mode'], prior['uid'], prior['gid'])
        elif path.exists() or path.is_symlink():
            current = _regular_file_state(path)
            if current['content'] != prior.get('expected'):
                raise ValueError('youtube_runtime_unit_changed_during_rollback')
            path.unlink()
    subprocess.run(['systemctl', 'daemon-reload'], check=True, timeout=30)


def reviewed_runtime_invariants(before):
    """Permit precisely the source configuration hashes changed by this repair."""
    after = invariants()
    changed = {key for key in set(before) | set(after) if before.get(key) != after.get(key)}
    allowed = {'sourceSettingsHash', 'protectedConfigHash'}
    if not changed or not changed.issubset(allowed):
        raise ValueError('unexpected_state_changed_during_youtube_runtime_migration')
    return after


def validate_baseline(snapshot, release, accepted, installed_hash, preserve_existing_video=False, preserve_queued_work=False):
    if preserve_queued_work and not preserve_existing_video:
        raise ValueError('queued_work_requires_existing_video_preservation')
    busy = snapshot['activeCommands']
    if preserve_queued_work:
        required=('queuedCommandsHash','taskScheduleHash')
        if any(not re.fullmatch('[a-f0-9]{64}',snapshot.get(key,'')) for key in required):
            raise ValueError('queued_work_requires_complete_fingerprints')
        if (type(snapshot.get('queuedCommandsCount')) is not int or snapshot['queuedCommandsCount'] < 0
                or snapshot.get('runningCommands') != 0 or snapshot.get('runningBackfills') != 0
                or snapshot.get('activeMediaTransfers') != 0):
            raise ValueError('queued_upgrade_requires_no_running_work')
        busy = snapshot['activeCommands'] != snapshot['queuedCommandsCount']
    if snapshot['mode'] != 'production' or snapshot['integrity'] != 'ok' or busy:
        raise ValueError('upgrade_requires_healthy_idle_production')
    if preserve_existing_video:
        required=('videoPreservationHash','videoFilesHash','videoInventoryHash','protectedConfigHash')
        if any(not re.fullmatch('[a-f0-9]{64}',snapshot.get(key,'')) for key in required):
            raise ValueError('full_video_preservation_boundary_required')
        if (not preserve_queued_work and snapshot.get('resumableBackfills') != 0) or snapshot.get('activeDownloadJobs') != 0:
            raise ValueError('existing_video_must_be_idle_and_not_resumable')
    elif any(snapshot[key] for key in ('videoOptIns','videoAssets','videoCandidates','videoBackfills')):
        raise ValueError('first_video_upgrade_requires_untouched_video_baseline')
    if (accepted.get('ready') is not True or accepted.get('testedCommit') != release.get('sourceCommit')
            or accepted.get('artifactSha256') != installed_hash
            or release.get('artifactSha256') != installed_hash):
        raise ValueError('existing_audio_acceptance_does_not_match_installed_release')


def hold_tasks():
    with sqlite3.connect(DB, timeout=30) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT count(*) FROM commands WHERE state IN ('queued','running')").fetchone()[0]:
            raise ValueError('active_commands_appeared_before_scheduler_hold')
        tasks = db.execute('SELECT name,enabled,next_run FROM tasks ORDER BY name').fetchall()
        db.execute('UPDATE tasks SET enabled=0')
    return tasks


def restore_tasks(tasks):
    with sqlite3.connect(DB, timeout=30) as db:
        db.execute('BEGIN IMMEDIATE')
        if {r[0] for r in db.execute('SELECT name FROM tasks')} != {r[0] for r in tasks}:
            raise ValueError('task_inventory_changed_during_upgrade')
        db.executemany('UPDATE tasks SET enabled=?,next_run=? WHERE name=?',
                       [(enabled, next_run, name) for name, enabled, next_run in tasks])


def healthy():
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    for _ in range(30):
        try:
            result = requests.get('https://127.0.0.1:8787/healthz', verify=False, timeout=2)
            if result.status_code == 200 and result.json().get('application') == 'ASMarr':
                return
        except (requests.RequestException, ValueError):
            pass
        time.sleep(1)
    raise RuntimeError('replacement_application_unhealthy')


def system(action):
    subprocess.run(['systemctl', action, 'asmarr'], check=True)


def require_service_state(expected):
    result = subprocess.run(['systemctl','show','asmarr.service','--property=LoadState,ActiveState'],
                            capture_output=True,text=True,timeout=30)
    fields = dict(line.split('=',1) for line in result.stdout.splitlines() if '=' in line)
    if result.returncode != 0 or fields.get('LoadState') != 'loaded' or fields.get('ActiveState') != expected:
        raise ValueError('service_state_unknown_or_not_' + expected)


def acquire_provider_hold():
    """The worker uses this same transactional lease before starting a command."""
    owner = 'production-upgrade-' + uuid.uuid4().hex
    now = dt.datetime.now(dt.timezone.utc)
    with sqlite3.connect(DB,timeout=30) as db:
        db.execute('BEGIN IMMEDIATE')
        checks = (("commands", "state='running'"), ("backfill_jobs", "state='running'"),
                  ("queue", "state IN ('submitting','downloading','importing')"),
                  ("media_assets", "state IN ('downloading','importing')"))
        for table, predicate in checks:
            if db.execute('SELECT count(*) FROM '+table+' WHERE '+predicate).fetchone()[0]:
                raise ValueError('running_work_must_drain_before_upgrade')
        previous = db.execute("SELECT expires FROM task_locks WHERE name='providers'").fetchone()
        if previous:
            try: expired = dt.datetime.fromisoformat(previous[0]) < now
            except (ValueError,TypeError): expired = False
            if not expired: raise ValueError('provider_lease_is_busy_or_unknown')
        db.execute("INSERT INTO task_locks(name,owner,expires) VALUES('providers',?,?) "
                   "ON CONFLICT(name) DO UPDATE SET owner=excluded.owner,expires=excluded.expires",
                   (owner,(now+dt.timedelta(minutes=10)).isoformat()))
    return owner


def release_provider_hold(owner):
    with sqlite3.connect(DB,timeout=30) as db:
        if db.execute("DELETE FROM task_locks WHERE name='providers' AND owner=?",(owner,)).rowcount != 1:
            raise ValueError('upgrade_provider_lease_was_lost')


def download_client_idle():
    """Read-only scope: ASMarr torrents only. Seeding completed files is allowed."""
    options = json.loads((CONFIG/'integrations.json').read_text()).get('qbittorrent',{})
    if not options.get('url'):
        raise ValueError('cannot_verify_download_client_without_configuration')
    base = options['url'].rstrip('/')
    with requests.Session() as session:
        login = session.post(base+'/api/v2/auth/login',data={
            'username':options.get('username',''),'password':options.get('password','')},timeout=(10,30))
        if login.status_code != 200 or login.text.strip() != 'Ok.':
            raise ValueError('cannot_verify_download_client_authentication')
        response = session.get(base+'/api/v2/torrents/info',params={'category':'asmarr'},timeout=(10,30))
        response.raise_for_status(); torrents=response.json()
    if not isinstance(torrents,list):raise ValueError('download_client_inventory_invalid')
    stable = {'uploading','stalledUP','queuedUP','pausedUP','stoppedUP','forcedUP'}
    for item in torrents:
        if (item.get('category') != 'asmarr' or item.get('state') not in stable
                or not isinstance(item.get('progress'),(int,float)) or item['progress'] != 1):
            raise ValueError('asmarr_download_client_work_must_drain')


def write_owned_dropin(path, content):
    if os.geteuid() != 0:raise ValueError('maintenance_upgrade_requires_root')
    path = Path(path)
    for parent in path.parents:
        if parent.exists() and (parent.is_symlink() or parent.stat().st_uid != 0 or parent.stat().st_mode & 0o022):
            raise ValueError('maintenance_dropin_parent_not_root_protected')
    path.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
    with path.open('x') as output:
        path.chmod(0o644); output.write(content); output.flush();os.fsync(output.fileno())
    directory=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
    try: os.fsync(directory)
    finally: os.close(directory)
    subprocess.run(['systemctl','daemon-reload'],check=True,timeout=30)


def remove_owned_dropin(path, content):
    path=Path(path)
    if (path.is_symlink() or path.stat().st_uid != 0 or path.stat().st_mode & 0o022
            or path.read_text()!=content):
        raise ValueError('maintenance_dropin_changed_requires_operator_review')
    path.unlink()
    subprocess.run(['systemctl','daemon-reload'],check=True,timeout=30)


def require_maintenance_status():
    auth=json.loads((CONFIG/'auth.json').read_text())
    response=requests.get('https://127.0.0.1:8787/api/v1/system/status',
                          headers={'X-Api-Key':auth['apiKey']},verify=False,timeout=10)
    response.raise_for_status()
    if response.json().get('maintenanceHeld') is not True:
        raise ValueError('replacement_is_not_maintenance_held')


def require_youtube_runtime(stage):
    """Prove the held service can see the pinned anonymous runtime locally."""
    pins = json.loads((Path(stage) / 'packaging/toolchain.json').read_text())
    checks = ((APPLICATION / 'toolchain/yt-dlp', pins['yt-dlp']['version'], False),
              (APPLICATION / 'toolchain/deno', pins['deno']['version'], True))
    for executable, expected, deno in checks:
        result = subprocess.run(['runuser', '-u', 'asmarr', '--', str(executable), '--version'],
                                capture_output=True, text=True, timeout=30)
        actual = result.stdout.strip()
        valid = actual.startswith('deno ' + expected) if deno else actual == expected
        if result.returncode or not valid:
            raise ValueError('youtube_runtime_version_unavailable')
    plugins = subprocess.run(['runuser', '-u', 'asmarr', '--',
                              str(APPLICATION / 'toolchain/yt-dlp'), '--ignore-config',
                              '--no-plugin-dirs', '--plugin-dirs',
                              str(APPLICATION / 'toolchain/yt-dlp-plugins'),
                              '--verbose', '--simulate', '--skip-download',
                              'https://127.0.0.1:9/'], capture_output=True, text=True, timeout=30)
    expected_plugin = str(APPLICATION / 'toolchain/yt-dlp-plugins/bgutil/yt_dlp_plugins')
    # The probe intentionally targets an unavailable loopback endpoint. Its
    # connection failure is expected after yt-dlp has loaded plugins; the
    # discovery line is the proof this gate needs.
    if expected_plugin not in plugins.stderr:
        raise ValueError('youtube_runtime_plugin_unavailable')
    provider = requests.get('http://127.0.0.1:4417/ping', timeout=5)
    if provider.status_code != 200:
        raise ValueError('youtube_runtime_provider_unhealthy')


def require_hold_configuration():
    result=subprocess.run(['systemctl','show','asmarr.service',
                           '--property=Environment,EnvironmentFiles,UnsetEnvironment'],
                          check=True,capture_output=True,text=True,timeout=30)
    fields=dict(line.split('=',1) for line in result.stdout.splitlines() if '=' in line)
    settings=[item for item in shlex.split(fields.get('Environment',''))
              if item.startswith('ASMARR_MAINTENANCE_HOLD=')]
    unset=shlex.split(fields.get('UnsetEnvironment',''))
    # EnvironmentFile and UnsetEnvironment can override an Environment assignment.
    # Refuse these uncertain configurations instead of starting a live worker.
    if (settings!=['ASMARR_MAINTENANCE_HOLD=1'] or fields.get('EnvironmentFiles')
            or any(item.split('=',1)[0]=='ASMARR_MAINTENANCE_HOLD' for item in unset)):
        raise ValueError('effective_maintenance_environment_not_guaranteed')


def retain_emergency_lease(owner):
    # A failure to prove the service stopped must not let our lease time out
    # and silently resume an old, maintenance-unaware worker.
    if owner is None: owner=acquire_provider_hold()
    with sqlite3.connect(DB,timeout=30) as db:
        if db.execute("UPDATE task_locks SET expires='9999-12-31T23:59:59+00:00' "
                      "WHERE name='providers' AND owner=?",(owner,)).rowcount!=1:
            raise ValueError('emergency_provider_lease_not_owned')
    return owner


def emergency_guard(guard, marker, problems):
    try:
        if marker.exists() or marker.is_symlink():raise ValueError('review_marker_already_exists')
        write_owned_dropin(guard,'[Unit]\nConditionPathExists='+str(marker)+'\n')
    except Exception as error:
        problems.append('startup-guard:'+type(error).__name__)


def record_upgrade_failure(backup, report):
    try:
        backup.mkdir(mode=0o700,parents=True,exist_ok=True)
        protected_json(backup/'upgrade-failed.json',report)
    except Exception as error:
        report['failureEvidenceError']=type(error).__name__
    # Always make recovery targets visible, even on a full or read-only disk.
    print(json.dumps(report),file=sys.stderr)


def diagnostic_failure_reason(error):
    """Keep upgrade evidence useful without persisting command or network text."""
    message = str(error)
    if isinstance(error, ValueError) and re.fullmatch(r'[a-z0-9_]{1,160}', message):
        return message
    return 'unclassified_' + type(error).__name__.lower()


def evidence(command, *arguments):
    subprocess.run([sys.executable, str(OPS / command), *map(str, arguments)], check=True)


def require_creator_audio_evidence(application, proof):
    if not (Path(application)/'providers/creator_audio_sources.py').is_file():
        return
    tests=proof.get('tests', [])
    if (proof.get('creatorAudioFixtures') is not True
            or not any(name.startswith('test_creator_audio_sources.CreatorAudioSourceTests.') for name in tests)
            or not any(name.startswith('test_providers.ProviderTests.') for name in tests)):
        raise ValueError('installed_creator_audio_fixtures_not_certified')


def read_protected(path):
    path = Path(path)
    if not path.is_absolute():
        path = ACCEPTANCE / path
    if path.is_symlink() or not path.resolve().is_relative_to(ACCEPTANCE.resolve()):
        raise ValueError('upgrade_evidence_outside_protected_directory')
    return json.loads(path.read_text())


def prior_certification(path, release, allow_held=False):
    prior = read_protected(path)
    runtime = read_protected(prior['runtimeEvidence'])
    plex = read_protected(prior['plexPreservation'])
    resumed = prior.get('ready') is True and prior.get('schedulerRestored') is True
    activated = []
    prior_path = Path(path)
    if not prior_path.is_absolute():
        prior_path = ACCEPTANCE / prior_path
    for candidate in ACCEPTANCE.glob('hd-source-activation-*.json'):
        proof = read_protected(candidate)
        if proof.get('heldProof') == str(prior_path.resolve()) and \
                proof.get('sourceCommit') == release.get('sourceCommit'):
            activated.append(proof)
    activation_proven = (len(activated) == 1 and activated[0].get('maintenanceHeld') is False
                         and activated[0].get('audioQueueEnabled') is True)
    held = ((allow_held or activation_proven) and prior.get('heldValidationPassed') is True
            and prior.get('activationStatus') == 'maintenance-held'
            and prior.get('schedulerRestored') is False and prior.get('queuedWorkPreserved') is True
            and prior.get('existingVideoPreserved') is True)
    if (not (resumed or held)
            or prior.get('sourceCommit') != release.get('sourceCommit')
            or prior.get('artifactSha256') != release.get('artifactSha256')
            or runtime.get('testedCommit') != release.get('sourceCommit')
            or runtime.get('artifactSha256') != release.get('artifactSha256')
            or runtime.get('passed') is not True or runtime.get('artifactUnchanged') is not True
            or runtime.get('networkPolicy') != 'connections blocked'
            or any(runtime.get(key) for key in ('errors','failures','skipped'))
            or not set(TESTS).issubset(runtime.get('tests', []))
            or runtime.get('testsRun') != len(runtime.get('tests', []))
            or runtime.get('fixtureManifest', {}).get('sourceCommit') != release.get('sourceCommit')
            or not any(name.startswith('test_video.VideoTests.') for name in runtime.get('tests', []))
            or plex.get('passed') is not True or plex.get('changes') != []):
        raise ValueError('prior_upgrade_does_not_certify_current_release')
    return {'ready':True,'testedCommit':prior['sourceCommit'],'artifactSha256':prior['artifactSha256']}


def deploy_preserving_queued(stage, fixtures, proposed, ci, release, accepted, prior_upgrade,
                             stamp, include_removal_tests, leave_maintenance_held=False, from_held=False):
    """Explicit maintenance path; every failed attempt remains stopped for review.

    The candidate must pass the synthetic boot probe BEFORE acquiring the live
    lease. Queued commands and task rows are never rewritten or discarded.
    """
    if os.geteuid()!=0:raise ValueError('maintenance_upgrade_requires_root')
    if not from_held and (MAINTENANCE_DROPIN.exists() or MAINTENANCE_DROPIN.is_symlink()):
        raise ValueError('maintenance_dropin_already_exists')
    if from_held:
        require_hold_configuration()
        require_maintenance_status()
    probe = ACCEPTANCE / ('maintenance-probe-' + stamp + '.json')
    evidence('maintenance_probe.py','--application',stage,'--expected-hash',proposed['artifactSha256'],
             '--commit',proposed['sourceCommit'],'--output',probe)
    proof=json.loads(probe.read_text())
    if (any(proof.get(k) is not True for k in ('passed','providerExecutionDisabled','queuedWorkUnchanged','syntheticConfigurationOnly'))
            or proof.get('productionDatabaseOpened') is not False
            or proof.get('sourceCommit')!=proposed['sourceCommit']
            or proof.get('artifactSha256')!=proposed['artifactSha256']
            or artifact_hash(stage)!=proposed['artifactSha256']):
        raise ValueError('candidate_maintenance_probe_not_certified')
    require_service_state('active')
    download_client_idle()
    owner=acquire_provider_hold()
    backup=BACKUPS/('production-queued-'+stamp)
    guard=EMERGENCY_DROPINS/('99-asmarr-upgrade-review-'+stamp+'.conf')
    marker=backup/'operator-reviewed'
    moved=False; stopped=False;resume_attempted=False
    phase='acquire-provider-hold'
    runtime_config=None; runtime_units=None; expected=None
    try:
        # Once the lease is held no provider command can start during stop.
        phase='stop-service';system('stop');require_service_state('inactive');stopped=True
        phase='release-provider-hold';release_provider_hold(owner);owner=None
        phase='validate-stopped-baseline'
        download_client_idle()
        before=invariants()
        validate_baseline(before,release,accepted,artifact_hash(APPLICATION),True,True)
        phase='capture-backup';backup.mkdir(mode=0o700,parents=True)
        shutil.copytree(CONFIG,backup/'config')
        shutil.copytree(ACCEPTANCE,backup/'acceptance')
        shutil.copy2(RUNTIME,backup/RUNTIME.name)
        with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True) as source, sqlite3.connect(backup/'state.db') as target:
            source.backup(target)
        (backup/'state.db').chmod(0o600)
        units={}
        for unit in ('asmarr.service','asmr-scraper.service','asmr-scraper.timer'):
            units[unit]=subprocess.run(['systemctl','cat',unit],check=True,capture_output=True).stdout
            path=backup/unit;path.write_bytes(units[unit]);path.chmod(0o600)
        with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True) as db:
            tasks=db.execute('SELECT name,enabled,next_run FROM tasks ORDER BY name').fetchall()
        protected_json(backup/'task-schedule.json',tasks)
        protected_json(backup/'preserved-before.json',before)
        phase='validate-backup-baseline'
        if invariants()!=before:raise ValueError('stopped_baseline_changed_during_backup')
        phase='capture-plex-baseline'
        baseline=ACCEPTANCE/('plex-before-queued-upgrade-'+stamp+'.json')
        evidence('plex_invariants.py','capture','--baseline',baseline,'--include-video')
        phase='install-maintenance-hold'
        if not from_held:write_owned_dropin(MAINTENANCE_DROPIN,MAINTENANCE_CONTENT)
        phase='validate-maintenance-hold';require_hold_configuration()
        # The only protected configuration delta in this repair is the
        # reviewed anonymous runtime transition. Do it while the worker is
        # stopped, retain exact preimages in the backup, and reject any host
        # which already has a competing dedicated provider/drop-in.
        if from_held or installed_youtube_runtime_matches(stage):
            # A follow-up release changes no provider configuration or units.
            if not installed_youtube_runtime_matches(stage):
                raise ValueError('youtube_runtime_setting_requires_operator_review')
            runtime_config={'beforeSha256':None,'afterSha256':None,'changedKeys':[]}
            expected=before
        else:
            phase='migrate-youtube-runtime-config';runtime_config=migrate_youtube_runtime_config()
            phase='install-youtube-runtime-units';runtime_units=install_youtube_runtime_units(stage)
            phase='validate-youtube-runtime-migration';expected=reviewed_runtime_invariants(before)
        phase='record-youtube-runtime-migration'
        protected_json(backup/'youtube-runtime-migration.json',{
            key:value for key,value in runtime_config.items() if key not in {'state','updated'}})
        phase='replace-application';APPLICATION.rename(backup/'application');moved=True
        stage.rename(APPLICATION)
        proposed.update(deployedAt=dt.datetime.now(dt.timezone.utc).isoformat(),mode='production',
                        ciRun=ci['html_url'],backup=str(backup),priorRelease=release['sourceCommit'],
                        priorUpgradeEvidence=str(prior_upgrade),maintenanceProbe=str(probe),
                        acceptanceScope='upgrade pending; original audio acceptance is historical')
        protected_json(ACCEPTANCE/'deployed-release.json',proposed)
        protected_json(RUNTIME,{k:proposed[k] for k in ('sourceCommit','artifactSha256','deployedAt')},0o640)
        phase='start-held-replacement';system('start');healthy();require_service_state('active');require_maintenance_status()
        phase='validate-youtube-runtime';require_youtube_runtime(APPLICATION)
        if invariants()!=expected or artifact_hash(APPLICATION)!=proposed['artifactSha256']:
            raise ValueError('held_replacement_changed_preserved_state')
        runtime=ACCEPTANCE/('runtime-queued-upgrade-'+stamp+'.json')
        extra=('--include-removal',) if include_removal_tests else ()
        phase='run-runtime-fixtures';evidence('runtime_fixtures.py','verify','--fixtures',fixtures,'--include-video',*extra,'--output',runtime)
        runtime_proof=json.loads(runtime.read_text())
        require_creator_audio_evidence(APPLICATION,runtime_proof)
        if runtime_proof.get('passed') is not True:
            raise ValueError('installed_runtime_fixtures_failed')
        preservation=ACCEPTANCE/('plex-queued-upgrade-'+stamp+'.json')
        phase='validate-plex-preservation';evidence('plex_invariants.py','compare','--baseline',baseline,'--output',preservation,'--include-video')
        if json.loads(preservation.read_text()).get('passed') is not True:
            raise ValueError('plex_preservation_failed')
        require_maintenance_status();download_client_idle()
        if leave_maintenance_held:
            report=dict(proposed,ready=False,heldValidationPassed=True,resumeVerified=False,
                        activationStatus='maintenance-held',schedulerRestored=False,
                        existingVideoPreserved=True,queuedWorkPreserved=True,
                        runtimeEvidence=str(runtime),plexPreservation=str(preservation),
                        youtubeRuntimeMigration={key:value for key,value in runtime_config.items()
                                                 if key not in {'state','updated'}},
                        preservedBefore=before,preservedAfter=invariants())
            report_path=ACCEPTANCE/('production-video-upgrade-'+stamp+'.json')
            protected_json(report_path,report)
            return report
        system('stop');require_service_state('inactive')
        if invariants()!=expected:raise ValueError('queued_work_or_checkpoint_changed_during_upgrade')
        # Idempotent and guarded: no changed task schedule is silently overwritten.
        restore_tasks(tasks)
        if invariants()!=expected:raise ValueError('exact_schedule_not_preserved')
        remove_owned_dropin(MAINTENANCE_DROPIN,MAINTENANCE_CONTENT)
        for unit,original in units.items():
            current=subprocess.run(['systemctl','cat',unit],check=True,capture_output=True).stdout
            if current!=original:raise ValueError('service_configuration_changed')
        # Re-read every byte at the final commit point. Earlier intermediate
        # checks reuse digests only while size, mtime, ctime and inode match.
        clear_video_digest_cache()
        if invariants()!=expected or artifact_hash(APPLICATION)!=proposed['artifactSha256']:
            raise ValueError('final_preservation_failed')
        report=dict(proposed,ready=False,heldValidationPassed=True,resumeVerified=False,
                    activationStatus='held-verified-ready-to-resume',
                    scope='production upgrade preserving queued work; live video acceptance still required',
                    schedulerRestored=True,existingVideoPreserved=True,queuedWorkPreserved=True,
                    removalRuntimeTests=include_removal_tests,originalAudioAcceptancePreserved=True,
                    runtimeEvidence=str(runtime),plexPreservation=str(preservation),
                    youtubeRuntimeMigration={key:value for key,value in runtime_config.items()
                                             if key not in {'state','updated'}},
                    preservedBefore=before,preservedAfter=invariants())
        report_path=ACCEPTANCE/('production-video-upgrade-'+stamp+'.json')
        protected_json(report_path,report)
        # Commit point: after this attempt legitimate queued work may execute.
        # A failed health request must not interrupt it or roll back its binary.
        resume_attempted=True
        system('start');healthy()
        report.update(ready=True,resumeVerified=True,activationStatus='resumed',
                      resumedAt=dt.datetime.now(dt.timezone.utc).isoformat())
        protected_json(report_path,report)
        return report
    except Exception as failure:
        # A persistent systemd condition also protects old hold-unaware binaries
        # after reboot. Never create this review marker or remove unrelated units.
        problems=[]
        emergency_guard(guard,marker,problems)
        if resume_attempted:
            # The persistent guard prevents a later restart, not current work.
            record_upgrade_failure(backup,dict(errorClass=type(failure).__name__,failurePhase=phase,
                failureReason=diagnostic_failure_reason(failure),ready=False,
                heldValidationPassed=True,resumeVerified=False,resumeUnverified=True,
                activationStatus='resume-unverified',requiresOperatorReview=True,
                runningWorkNotInterrupted=True,installedNewApplicationRetained=True,
                startupGuard=str(guard),absentReviewMarker=str(marker),recoveryErrors=problems))
            raise
        try:system('stop')
        except Exception as error:problems.append('service-stop:'+type(error).__name__)
        try:require_service_state('inactive');stopped=True
        except Exception as error:stopped=False;problems.append('service-state:'+type(error).__name__)
        # Independent attempts: a failed daemon-reload cannot skip stopping,
        # lease retention, old-application restoration or recovery evidence.
        lease_retained=False
        try:owner=retain_emergency_lease(owner);lease_retained=True
        except Exception as error:problems.append('provider-lease:'+type(error).__name__)
        if stopped and runtime_units is not None:
            try:
                subprocess.run(['systemctl','stop','asmarr-bgutil-provider.service'],check=False,timeout=30)
                rollback_youtube_runtime_units(runtime_units)
            except Exception as error:problems.append('youtube-runtime-units-rollback:'+type(error).__name__)
        if stopped and runtime_config is not None:
            try:rollback_youtube_runtime_config(runtime_config)
            except Exception as error:problems.append('youtube-runtime-config-rollback:'+type(error).__name__)
        if moved and stopped:
            try:
                if APPLICATION.exists():APPLICATION.rename(backup/'failed-application')
                (backup/'application').rename(APPLICATION)
                shutil.copy2(backup/'acceptance/deployed-release.json',ACCEPTANCE/'deployed-release.json')
                shutil.copy2(backup/RUNTIME.name,RUNTIME)
            except Exception as error:problems.append('application-rollback:'+type(error).__name__)
        # No DB restore, schedule rewrite, media operation, or automatic restart.
        record_upgrade_failure(backup,dict(errorClass=type(failure).__name__,failurePhase=phase,
                       failureReason=diagnostic_failure_reason(failure),
                       serviceStopped=stopped,requiresOperatorReview=True,providerLeaseOwner=owner,
                       providerLeaseRetained=lease_retained,
                       startupGuard=str(guard),absentReviewMarker=str(marker),recoveryErrors=problems,
                       temporaryMaintenanceDropin=str(MAINTENANCE_DROPIN)))
        raise


def _deploy(payload, fixtures, commit, ci_run, expected_hash, prior_upgrade=None, preserve_existing_video=False, include_removal_tests=False, preserve_queued_work=False, leave_maintenance_held=False, from_held=False):
    if not re.fullmatch('[a-f0-9]{40}', commit) or not re.fullmatch('[a-f0-9]{64}', expected_hash):
        raise ValueError('full_release_identity_required')
    if leave_maintenance_held and not preserve_queued_work:
        raise ValueError('maintenance_hold_requires_queued_work_preservation')
    if from_held and not (leave_maintenance_held and preserve_queued_work and prior_upgrade):
        raise ValueError('held_followup_requires_held_queued_upgrade_and_prior_proof')
    ci = requests.get(f'https://api.github.com/repos/StonyTark1117/ASMarr/actions/runs/{ci_run}', timeout=30)
    ci.raise_for_status(); ci = ci.json()
    if ci.get('head_sha') != commit or ci.get('status') != 'completed' or ci.get('conclusion') != 'success':
        raise ValueError('exact_release_ci_not_successful')
    release = json.loads((ACCEPTANCE / 'deployed-release.json').read_text())
    accepted = json.loads((ACCEPTANCE / 'production-accepted.json').read_text())
    if prior_upgrade:
        accepted = prior_certification(prior_upgrade, release, allow_held=from_held)
    if preserve_existing_video and not prior_upgrade:
        raise ValueError('existing_video_requires_exact_prior_upgrade_certification')
    if preserve_queued_work and (not preserve_existing_video or not prior_upgrade):
        raise ValueError('queued_work_requires_existing_video_and_prior_proof')
    # The queued-work path captures and validates its authoritative baseline
    # after acquiring the provider lease and stopping the service.  Do not do
    # a full video-content scan here while scheduling is still live: on large
    # libraries that scan can take tens of minutes, allowing scheduled work to
    # start and making the later safe-boundary gate fail after an avoidable scan.
    if not preserve_queued_work:
        before = invariants()
        validate_baseline(before, release, accepted, artifact_hash(APPLICATION), preserve_existing_video, preserve_queued_work)
    for action, unit, expected in (('is-enabled','asmr-scraper.timer','disabled'),
                                   ('is-active','asmr-scraper.timer','inactive'),
                                   ('is-active','asmr-scraper.service','inactive')):
        if subprocess.run(['systemctl',action,unit], capture_output=True, text=True).stdout.strip() != expected:
            raise ValueError('legacy_scraper_is_not_disabled_and_idle')
    proposed = {'sourceCommit': commit, 'artifactSha256': expected_hash}
    verify_fixture_files(fixtures, proposed)
    stage = Path(tempfile.mkdtemp(prefix='asmarr-production-release-', dir=APPLICATION.parent))
    extract_payload(payload, stage)
    for path in [stage, *stage.rglob('*')]:
        os.chown(path, 0, 0)
        path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)
    if artifact_hash(stage) != expected_hash:
        raise ValueError('staged_release_hash_mismatch')
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    if preserve_queued_work:
        return deploy_preserving_queued(stage,fixtures,proposed,ci,release,accepted,prior_upgrade,stamp,include_removal_tests,leave_maintenance_held,from_held)
    backup = BACKUPS / ('production-video-' + stamp)
    backup.mkdir(mode=0o700, parents=True)
    shutil.copytree(CONFIG, backup / 'config')
    shutil.copytree(ACCEPTANCE, backup / 'acceptance')
    shutil.copy2(RUNTIME, backup / RUNTIME.name)
    with sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True) as source, sqlite3.connect(backup / 'state.db') as target:
        source.backup(target)
    (backup / 'state.db').chmod(0o600)
    for unit in ('asmarr.service','asmr-scraper.service','asmr-scraper.timer'):
        result = subprocess.run(['systemctl','cat',unit], check=True, capture_output=True)
        path = backup / unit; path.write_bytes(result.stdout); path.chmod(0o600)
    tasks = hold_tasks()
    stopped = moved = False
    held = None
    try:
        protected_json(backup / 'task-schedule.json', tasks)
        held = invariants()
        if held['activeCommands']:
            raise ValueError('active_command_appeared_after_scheduler_hold')
        system('stop'); stopped = True
        if invariants() != held:
            raise ValueError('instance_changed_while_stopping')
        baseline = ACCEPTANCE / ('plex-before-video-upgrade-' + stamp + '.json')
        plex_extra=('--include-video',) if preserve_existing_video else ()
        evidence('plex_invariants.py', 'capture', '--baseline', baseline, *plex_extra)
        APPLICATION.rename(backup / 'application'); moved = True
        stage.rename(APPLICATION)
        proposed.update(deployedAt=dt.datetime.now(dt.timezone.utc).isoformat(), mode='production',
                        ciRun=ci['html_url'], backup=str(backup), priorRelease=release['sourceCommit'],
                        acceptanceScope='upgrade pending; original audio acceptance is historical')
        if prior_upgrade:
            proposed['priorUpgradeEvidence'] = str(prior_upgrade)
        protected_json(ACCEPTANCE / 'deployed-release.json', proposed)
        protected_json(RUNTIME, {k: proposed[k] for k in ('sourceCommit','artifactSha256','deployedAt')}, 0o640)
        system('start'); healthy()
        if invariants() != held or artifact_hash(APPLICATION) != expected_hash:
            raise ValueError('replacement_changed_preserved_state')
        runtime = ACCEPTANCE / ('runtime-video-upgrade-' + stamp + '.json')
        extra=('--include-removal',) if include_removal_tests else ()
        evidence('runtime_fixtures.py', 'verify', '--fixtures', fixtures, '--include-video', *extra, '--output', runtime)
        runtime_proof=json.loads(runtime.read_text())
        require_creator_audio_evidence(APPLICATION,runtime_proof)
        if runtime_proof.get('passed') is not True:
            raise ValueError('installed_runtime_fixtures_failed')
        preservation = ACCEPTANCE / ('plex-video-upgrade-' + stamp + '.json')
        evidence('plex_invariants.py', 'compare', '--baseline', baseline, '--output', preservation, *plex_extra)
        if json.loads(preservation.read_text()).get('passed') is not True or invariants() != held:
            raise ValueError('upgrade_preservation_failed')
        # Stop before restoring the saved schedule so overdue tasks cannot race
        # the final preservation check. Existing next-run times are preserved.
        system('stop')
        if invariants() != held:
            raise ValueError('instance_changed_before_scheduler_restore')
        restore_tasks(tasks)
        clear_video_digest_cache()
        if invariants() != before:
            raise ValueError('saved_scheduler_or_state_not_restored')
        report = dict(proposed, ready=True, scope='production upgrade; live video acceptance still required',
                      runtimeEvidence=str(runtime), plexPreservation=str(preservation),
                      originalAudioAcceptancePreserved=True, schedulerRestored=True)
        report.update(existingVideoPreserved=preserve_existing_video,removalRuntimeTests=include_removal_tests,
                      preservedBefore=before,preservedAfter=invariants())
        system('start'); healthy()
        protected_json(ACCEPTANCE / ('production-video-upgrade-' + stamp + '.json'), report)
        return report
    except Exception:
        if stopped:
            system('stop')
        if moved:
            if APPLICATION.exists():
                APPLICATION.rename(backup / 'failed-application')
            (backup / 'application').rename(APPLICATION)
            shutil.copy2(backup / 'acceptance/deployed-release.json', ACCEPTANCE / 'deployed-release.json')
            shutil.copy2(backup / RUNTIME.name, RUNTIME)
        # Never roll back the DB or media over a possible concurrent user edit.
        # Restore scheduling only when all other preserved state is unchanged.
        current = invariants()
        comparable = lambda value: {k:v for k,v in value.items() if k not in ('taskSettingsHash','taskScheduleHash')}
        if comparable(current) == comparable(before):
            restore_tasks(tasks)
        else:
            with sqlite3.connect(DB) as db: db.execute('UPDATE tasks SET enabled=0')
        if stopped:
            system('start')
        raise


def deploy(payload, fixtures, commit, ci_run, expected_hash, prior_upgrade=None, preserve_existing_video=False, include_removal_tests=False, preserve_queued_work=False, leave_maintenance_held=False, from_held=False):
    global _video_digest_cache
    if _video_digest_cache is not None:
        raise RuntimeError('production_upgrade_already_running')
    _video_digest_cache={}
    try:
        return _deploy(payload, fixtures, commit, ci_run, expected_hash,
                       prior_upgrade, preserve_existing_video,
                       include_removal_tests, preserve_queued_work, leave_maintenance_held, from_held)
    finally:
        _video_digest_cache=None


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--payload', type=Path, required=True)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--ci-run', type=int, required=True)
    parser.add_argument('--artifact-sha256', required=True)
    parser.add_argument('--prior-upgrade-proof', type=Path)
    parser.add_argument('--preserve-existing-video', action='store_true')
    parser.add_argument('--include-removal-tests', action='store_true')
    parser.add_argument('--preserve-queued-work', action='store_true',
                        help='Require prior video proof; probe and hold replacement while preserving queued commands/checkpoints. Failures remain stopped for operator review.')
    parser.add_argument('--leave-maintenance-held', action='store_true',
                        help='Keep the verified replacement in maintenance mode for controlled source canaries.')
    parser.add_argument('--from-maintenance-held', action='store_true', help='Upgrade an exactly certified held release while retaining its hold.')
    args = parser.parse_args()
    result = deploy(args.payload, args.fixtures, args.commit, args.ci_run, args.artifact_sha256, args.prior_upgrade_proof, args.preserve_existing_video, args.include_removal_tests, args.preserve_queued_work, args.leave_maintenance_held, args.from_maintenance_held)
    # The maintenance-held result intentionally has no generic ``scope`` field:
    # its activation status is the authoritative description of the next step.
    # Keep the command's final reporting path non-mutating so a successful held
    # deployment is never reported as a failed upgrade after its evidence has
    # already been committed.
    print(json.dumps({k:result.get(k) for k in ('sourceCommit','artifactSha256','backup','scope','schedulerRestored')}))
