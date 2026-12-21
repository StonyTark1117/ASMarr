"""ASMArr-owned metadata and smart playlists for a dedicated Plex video library."""
from __future__ import annotations

import datetime as dt
import json
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from categories import CATEGORIES, classify
from plex_playlists import Client, PlaylistError, all_items


CREATOR_TAG = 'ASMArr Creator: '
THEME_TAG = 'ASMArr Theme: '
SUMMARY_MARKER = 'Managed by ASMArr\n'


def _field_locked(video, name):
    return next((field.get('locked') == '1' for field in video.findall('Field')
                 if field.get('name') == name), False)


def _source(row):
    try:
        details = json.loads(row['details'] or '{}')
    except (ValueError, TypeError):
        details = {}
    source = details.get('asmarr_source') or {}
    try:
        candidate = json.loads(row['candidate_details'] or '{}')
    except (ValueError, TypeError):
        candidate = {}
    description = source.get('description') or candidate.get('description') or row['title'] or ''
    published = int(source.get('published') or row['published'] or 0)
    url = candidate.get('source_page_url') or source.get('url') or row['source_url'] or row['url'] or ''
    parsed = urlsplit(url)
    # Do not publish private indexer, signed CDN, or local links into Plex.
    if parsed.scheme != 'https' or parsed.hostname not in {
            'www.youtube.com', 'youtube.com', 'youtu.be', 'www.reddit.com',
            'reddit.com', 'v.redd.it'}:
        url = ''
    return str(description).strip()[:4000], published, url


def _summary(row, description, url):
    parts = [SUMMARY_MARKER.rstrip(), 'Creator: ' + row['creator']]
    if url:
        parts.append('Source: ' + url)
    if description:
        parts.extend(('', description))
    return '\n'.join(parts)


def _managed_tags(video, row):
    genres = {x.get('tag') for x in video.findall('Genre') if x.get('tag')}
    collections = {x.get('tag') for x in video.findall('Collection') if x.get('tag')}
    themes = set(classify(' '.join((row['title'] or '',))))
    wanted_genres = (genres - {tag for tag in genres if tag.startswith(THEME_TAG)}) | {
        THEME_TAG + CATEGORIES[key][0] for key in themes}
    wanted_collections = (collections - {tag for tag in collections if tag.startswith(CREATOR_TAG)}) | {
        CREATOR_TAG + row['creator']}
    return genres, wanted_genres, collections, wanted_collections, themes


def _details(client, keys, section):
    videos = []
    for index in range(0, len(keys), 100):
        batch = keys[index:index + 100]
        rows = client.call('GET', '/library/metadata/' + ','.join(batch), includeFields=1).findall('Video')
        if {v.get('ratingKey') for v in rows} != set(batch):
            raise PlaylistError('plex_incomplete_video_metadata')
        if any(v.get('librarySectionID') != section for v in rows):
            raise PlaylistError('plex_wrong_video_library')
        videos.extend(rows)
    return videos


def _playlist_filter(content, section, tag):
    if (content or '').startswith('library://'):
        content = unquote(content)
    path = '/library/sections/' + section + '/all?'
    if path not in (content or ''):
        return False
    field = 'collection' if tag.startswith(CREATOR_TAG) else 'genre'
    return parse_qs(content.split(path, 1)[1]) == {
        'type': ['1'], field: [tag], 'sort': ['addedAt:desc']}


def _meta_get(db, key, default):
    row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _meta_set(db, key, value):
    db.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)', (key, json.dumps(value)))


def sync(db, cfg, secrets, *, dry_run=False, client=None):
    """Reconcile only imported videos and ASMArr-owned tags/playlists.

    A Plex scan may still be running. Unindexed paths remain pending and are
    picked up by the next scheduled run.
    """
    plex = cfg.get('plex') or {}
    section_id = (plex.get('video') or {}).get('section_id')
    if section_id is None:
        return {'status': 'disabled'}
    section = str(section_id)
    report = {'status': 'preview' if dry_run else 'healthy', 'videos': 0,
              'pending': 0, 'metadataUpdated': 0, 'created': 0, 'updated': 0,
              'creators': {}, 'themes': {}}
    try:
        client = client or Client(cfg, secrets)
        catalog = all_items(client, '/library/sections/' + section + '/all', 'Video', type=1)
        videos = _details(client, [video.get('ratingKey') for video in catalog], section)
        paths = {}
        for video in videos:
            for part in video.findall('.//Part'):
                if part.get('file'):
                    if part.get('file') in paths:
                        raise PlaylistError('plex_duplicate_video_path')
                    paths[part.get('file')] = video
        rows = db.execute('''SELECT m.recording_key,m.saved_path,m.source_url,m.details,
                                   a.creator,a.title,a.published,a.url,
                                   (SELECT v.details FROM video_candidates v
                                    WHERE v.recording_key=m.recording_key
                                    ORDER BY v.id LIMIT 1) AS candidate_details
                            FROM media_assets m JOIN assets a ON a.key=m.recording_key
                            WHERE m.media_kind='Video' AND m.state='imported'
                                  AND m.saved_path IS NOT NULL''').fetchall()
        members = {}
        expected = {}
        for row in rows:
            video = paths.get(row['saved_path'])
            if video is None:
                report['pending'] += 1
                continue
            report['videos'] += 1
            key = video.get('ratingKey')
            genres, wanted_genres, collections, wanted_collections, themes = _managed_tags(video, row)
            description, published, url = _source(row)
            summary = _summary(row, description, url)
            date = dt.datetime.fromtimestamp(published, dt.timezone.utc).date().isoformat() if published else ''
            params = {'type': 1, 'id': key}
            if genres != wanted_genres:
                removed = genres - wanted_genres
                if removed:
                    params['genre[].tag.tag-'] = ','.join(quote(tag, safe='') for tag in sorted(removed))
                for index, tag in enumerate(sorted(wanted_genres - (genres - removed))):
                    params[f'genre[{index}].tag.tag'] = tag
                params['genre.locked'] = int(_field_locked(video, 'genre'))
            if collections != wanted_collections:
                removed = collections - wanted_collections
                if removed:
                    params['collection[].tag.tag-'] = ','.join(quote(tag, safe='') for tag in sorted(removed))
                for index, tag in enumerate(sorted(wanted_collections - (collections - removed))):
                    params[f'collection[{index}].tag.tag'] = tag
                params['collection.locked'] = int(_field_locked(video, 'collection'))
            old_summary = video.get('summary') or ''
            if old_summary != summary and (old_summary.startswith(SUMMARY_MARKER)
                                           or not _field_locked(video, 'summary')):
                params['summary.value'] = summary
                params['summary.locked'] = 1
            old_date = video.get('originallyAvailableAt') or ''
            if date and old_date != date and not _field_locked(video, 'originallyAvailableAt'):
                params['originallyAvailableAt.value'] = date
                params['originallyAvailableAt.locked'] = 1
            if len(params) > 2:
                report['metadataUpdated'] += 1
                if not dry_run:
                    client.call('PUT', '/library/sections/' + section + '/all', **params)
                expected[key] = {
                    'genres': {tag for tag in wanted_genres if tag.startswith(THEME_TAG)},
                    'collections': {tag for tag in wanted_collections if tag.startswith(CREATOR_TAG)},
                    'summary': params.get('summary.value'),
                    'date': params.get('originallyAvailableAt.value'),
                }
            for playlist_key, tag in [('creator:' + row['creator'], CREATOR_TAG + row['creator'])] + [
                    ('theme:' + theme, THEME_TAG + CATEGORIES[theme][0]) for theme in themes]:
                members.setdefault(playlist_key, {'tag': tag, 'ids': set()})['ids'].add(key)
        report['creators'] = {key[8:]: len(item['ids']) for key, item in members.items()
                              if key.startswith('creator:')}
        report['themes'] = {key[6:]: len(item['ids']) for key, item in members.items()
                            if key.startswith('theme:')}
        if dry_run:
            return report
        for video in _details(client, list(expected), section):
            actual_genres = {x.get('tag') for x in video.findall('Genre') if x.get('tag')}
            actual_collections = {x.get('tag') for x in video.findall('Collection') if x.get('tag')}
            wanted = expected[video.get('ratingKey')]
            if not wanted['genres'] <= actual_genres or not wanted['collections'] <= actual_collections:
                raise PlaylistError('plex_video_tag_verification_failed')
            if wanted['summary'] is not None and video.get('summary') != wanted['summary']:
                raise PlaylistError('plex_video_summary_verification_failed')
            if wanted['date'] is not None and video.get('originallyAvailableAt') != wanted['date']:
                raise PlaylistError('plex_video_date_verification_failed')
        playlists = all_items(client, '/playlists', 'Playlist')
        machine = client.call('GET', '/identity').get('machineIdentifier')
        if not machine:
            raise PlaylistError('plex_identity_missing')
        registry = _meta_get(db, 'managed_video_playlists', {})
        for name, item in sorted(members.items()):
            title = ('ASMR Creator — ' + name[8:] if name.startswith('creator:')
                     else 'ASMR — ' + CATEGORIES[name[6:]][0] + ' (Video)')
            marker = 'Managed by ASMArr; video section=' + section + '; group=' + name + '.'
            field = 'collection' if name.startswith('creator:') else 'genre'
            uri = 'server://' + machine + '/com.plexapp.plugins.library/library/sections/' + section + '/all?' + urlencode(
                {'type': 1, field: item['tag'], 'sort': 'addedAt:desc'})
            record = registry.get(name, {})
            matches = [p for p in playlists if p.get('summary') == marker or
                       (p.get('ratingKey') == record.get('id') and p.get('guid') == record.get('guid'))]
            if not matches and 'before_ids' in record:
                for playlist in playlists:
                    if playlist.get('ratingKey') not in record['before_ids'] and playlist.get('title') == title:
                        detail = client.call('GET', '/playlists/' + playlist.get('ratingKey')).find('Playlist')
                        if detail is not None and _playlist_filter(detail.get('content'), section, item['tag']):
                            matches.append(detail)
            if len(matches) != 1:
                if matches:
                    raise PlaylistError('duplicate_managed_video_playlist:' + name)
                if any(p.get('title') == title for p in playlists):
                    raise PlaylistError('video_playlist_title_conflict:' + name)
                registry[name] = {'before_ids': [p.get('ratingKey') for p in playlists]}
                with db:
                    _meta_set(db, 'managed_video_playlists', registry)
                playlist = client.call('POST', '/playlists', type='video', title=title, smart=1, uri=uri).find('Playlist')
                if playlist is None:
                    raise PlaylistError('video_playlist_creation_unconfirmed')
                playlists.append(playlist)
                report['created'] += 1
            else:
                playlist = matches[0]
            key = playlist.get('ratingKey')
            registry[name] = {'id': key, 'guid': playlist.get('guid')}
            with db:
                _meta_set(db, 'managed_video_playlists', registry)
            detail = client.call('GET', '/playlists/' + key).find('Playlist')
            if detail is None or detail.get('smart') != '1':
                raise PlaylistError('managed_video_playlist_not_smart')
            if not _playlist_filter(detail.get('content'), section, item['tag']):
                client.call('PUT', '/playlists/' + key + '/items', uri=uri)
                report['updated'] += 1
            if detail.get('summary') != marker:
                client.call('PUT', '/playlists/' + key, summary=marker)
            actual = all_items(client, '/playlists/' + key + '/items', 'Video')
            if {x.get('ratingKey') for x in actual} != item['ids']:
                raise PlaylistError('video_playlist_membership_mismatch:' + name)
        report['playlists'] = {key: value['id'] for key, value in registry.items() if 'id' in value}
    except (PlaylistError, KeyError, ValueError, TypeError) as error:
        report.update(status='failed', error=str(error) if isinstance(error, PlaylistError) else type(error).__name__)
    if not dry_run:
        with db:
            _meta_set(db, 'video_playlist_status', report)
    return report


def verify(db, cfg, secrets, *, client=None):
    """Read-only evidence for imported video metadata and playlist membership."""
    section_id = ((cfg.get('plex') or {}).get('video') or {}).get('section_id')
    if section_id is None:
        return {'status': 'disabled'}
    section = str(section_id)
    report = {'status': 'healthy', 'videos': 0, 'playlists': 0, 'problems': []}
    try:
        client = client or Client(cfg, secrets)
        preview = sync(db, cfg, secrets, dry_run=True, client=client)
        if preview['status'] == 'failed':
            raise PlaylistError(preview['error'])
        report['videos'] = preview['videos']
        if preview['pending']:
            report['problems'].append('unindexed_videos:' + str(preview['pending']))
        if preview['metadataUpdated']:
            report['problems'].append('video_metadata_out_of_sync:' + str(preview['metadataUpdated']))
        catalog = all_items(client, '/library/sections/' + section + '/all', 'Video', type=1)
        videos = _details(client, [item.get('ratingKey') for item in catalog], section)
        by_path = {part.get('file'): video for video in videos for part in video.findall('.//Part')
                   if part.get('file')}
        members = {}
        rows = db.execute('''SELECT m.saved_path,a.creator,a.title FROM media_assets m
                            JOIN assets a ON a.key=m.recording_key
                            WHERE m.media_kind='Video' AND m.state='imported'
                                  AND m.saved_path IS NOT NULL''').fetchall()
        for row in rows:
            video = by_path.get(row['saved_path'])
            if video is None:
                continue
            key = video.get('ratingKey')
            members.setdefault('creator:' + row['creator'], set()).add(key)
            for theme in classify(row['title'] or ''):
                members.setdefault('theme:' + theme, set()).add(key)
        registry = _meta_get(db, 'managed_video_playlists', {})
        for name, wanted in sorted(members.items()):
            record = registry.get(name, {})
            key = record.get('id')
            if not key:
                report['problems'].append('missing_playlist:' + name)
                continue
            detail = client.call('GET', '/playlists/' + key).find('Playlist')
            tag = (CREATOR_TAG + name[8:] if name.startswith('creator:')
                   else THEME_TAG + CATEGORIES[name[6:]][0])
            if (detail is None or detail.get('guid') != record.get('guid')
                    or detail.get('smart') != '1'
                    or not _playlist_filter(detail.get('content'), section, tag)):
                report['problems'].append('invalid_playlist:' + name)
                continue
            actual = all_items(client, '/playlists/' + key + '/items', 'Video')
            if {item.get('ratingKey') for item in actual} != wanted:
                report['problems'].append('playlist_membership_mismatch:' + name)
            report['playlists'] += 1
    except (PlaylistError, KeyError, ValueError, TypeError) as error:
        report['problems'].append(str(error) if isinstance(error, PlaylistError) else type(error).__name__)
    if report['problems']:
        report['status'] = 'degraded'
    return report
