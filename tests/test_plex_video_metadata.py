import copy
import json
import sqlite3
import tempfile
import unittest
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, quote, unquote
from pathlib import Path
from unittest.mock import Mock, patch

import plex_video_metadata as syncer
import video_media


SCHEMA = '''
CREATE TABLE assets(key TEXT PRIMARY KEY,creator TEXT,title TEXT,published INTEGER,url TEXT,state TEXT);
CREATE TABLE media_assets(recording_key TEXT,media_kind TEXT,state TEXT,saved_path TEXT,source_url TEXT,details TEXT);
CREATE TABLE video_candidates(id INTEGER PRIMARY KEY,recording_key TEXT,details TEXT);
CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
'''


def container(items):
    root = ET.Element('MediaContainer', totalSize=str(len(items)))
    root.extend(copy.deepcopy(items))
    return root


class Plex:
    def __init__(self):
        self.video = ET.fromstring('''<Video ratingKey="80" librarySectionID="9" title="Bedtime whispering">
            <Media><Part file="/video/one.mp4"/></Media><Genre tag="Personal favorite"/>
            </Video>''')
        self.playlists = {'99': ET.Element('Playlist', ratingKey='99', guid='user',
                                           title='User playlist', smart='0')}
        self.writes = []

    def call(self, method, path, **params):
        if method != 'GET':
            self.writes.append((method, path, params))
        if path == '/identity':
            return ET.Element('MediaContainer', machineIdentifier='server')
        if path == '/library/sections/9/all':
            if method == 'GET':
                return container([self.video])
            for field in ('genre', 'collection'):
                old = {x.get('tag') for x in self.video.findall(field.title())}
                removed = {unquote(x) for x in params.get(field + '[].tag.tag-', '').split(',')}
                added = {value for name, value in params.items()
                         if name.startswith(field + '[') and name.endswith('].tag.tag')}
                if field + '.locked' in params:
                    for tag in self.video.findall(field.title()):
                        self.video.remove(tag)
                    for tag in sorted((old - removed) | added):
                        ET.SubElement(self.video, field.title(), tag=tag)
            for name in ('summary', 'originallyAvailableAt'):
                if name + '.value' in params:
                    self.video.set(name, params[name + '.value'])
            return container([])
        if path.startswith('/library/metadata/'):
            return container([self.video])
        if path == '/playlists':
            if method == 'GET':
                return container(list(self.playlists.values()))
            key = str(100 + len(self.playlists))
            playlist = ET.Element('Playlist', ratingKey=key, guid='asmarr-' + key,
                                  title=params['title'], smart='1',
                                  content='library://x/directory/' + quote(params['uri'].split('/com.plexapp.plugins.library')[1], safe=''))
            self.playlists[key] = playlist
            return container([playlist])
        key = path.split('/')[2]
        playlist = self.playlists[key]
        if path.endswith('/items'):
            if method == 'PUT':
                playlist.set('content', 'library://x/directory/' + quote(params['uri'].split('/com.plexapp.plugins.library')[1], safe=''))
                return container([])
            query = parse_qs(unquote(playlist.get('content')).split('?', 1)[1])
            field = 'collection' if 'collection' in query else 'genre'
            tags = {tag.get('tag') for tag in self.video.findall(field.title())}
            return container([self.video] if query[field][0] in tags else [])
        if method == 'PUT':
            playlist.attrib.update(params)
        return container([playlist])


class VideoMetadataTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.execute("INSERT INTO assets(key,creator,title,published,url,state) VALUES('one','Creator','Bedtime whispering',1704067200,'https://www.youtube.com/watch?v=abcdefghijk','pending')")
        self.db.execute("INSERT INTO media_assets(recording_key,media_kind,state,saved_path,details) VALUES('one','Video','imported','/video/one.mp4',?)",
                        (json.dumps({'asmarr_source': {'description': 'Quiet bedtime session',
                                                       'published': 1704067200,
                                                       'url': 'https://www.youtube.com/watch?v=abcdefghijk'}}),))
        self.cfg = {'plex': {'url': 'http://plex', 'video': {'section_id': 9}}}
        self.plex = Plex()

    def tearDown(self):
        self.db.close()

    def test_creates_creator_and_theme_playlists_and_is_idempotent(self):
        before = ET.tostring(self.plex.playlists['99'])
        result = syncer.sync(self.db, self.cfg, {}, client=self.plex)
        self.assertEqual(result['status'], 'healthy', result)
        self.assertEqual(result['created'], 3)
        self.assertEqual(result['metadataUpdated'], 1)
        self.assertEqual(self.plex.video.get('originallyAvailableAt'), '2024-01-01')
        self.assertIn('Quiet bedtime session', self.plex.video.get('summary'))
        self.assertIn('https://www.youtube.com/watch?v=abcdefghijk', self.plex.video.get('summary'))
        tags = {x.get('tag') for x in self.plex.video.findall('Genre')}
        self.assertEqual(tags, {'Personal favorite', 'ASMArr Theme: Sleep', 'ASMArr Theme: Whispering'})
        self.assertEqual({x.get('tag') for x in self.plex.video.findall('Collection')},
                         {'ASMArr Creator: Creator'})
        self.assertEqual(ET.tostring(self.plex.playlists['99']), before)
        self.assertEqual(syncer.verify(self.db, self.cfg, {}, client=self.plex),
                         {'status': 'healthy', 'videos': 1, 'playlists': 3, 'problems': []})
        self.plex.writes.clear()
        repeat = syncer.sync(self.db, self.cfg, {}, client=self.plex)
        self.assertEqual(repeat['status'], 'healthy', repeat)
        self.assertEqual((repeat['created'], repeat['updated'], repeat['metadataUpdated']), (0, 0, 0))
        self.assertEqual(self.plex.writes, [])

    def test_verifier_reports_missing_metadata_and_playlists_without_writes(self):
        before = self.db.total_changes
        report = syncer.verify(self.db, self.cfg, {}, client=self.plex)
        self.assertEqual(report['status'], 'degraded')
        self.assertIn('video_metadata_out_of_sync:1', report['problems'])
        self.assertIn('missing_playlist:creator:Creator', report['problems'])
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual(self.plex.writes, [])

    def test_preview_and_user_summary_are_preserved(self):
        self.plex.video.set('summary', 'My description')
        ET.SubElement(self.plex.video, 'Field', name='summary', locked='1')
        preview = syncer.sync(self.db, self.cfg, {}, client=self.plex, dry_run=True)
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(self.plex.writes, [])
        self.assertIsNone(self.db.execute("SELECT value FROM meta WHERE key='managed_video_playlists'").fetchone())
        result = syncer.sync(self.db, self.cfg, {}, client=self.plex)
        self.assertEqual(result['status'], 'healthy', result)
        self.assertEqual(self.plex.video.get('summary'), 'My description')

    def test_unlocked_plex_guess_is_replaced_with_source_metadata(self):
        self.plex.video.set('summary', 'Plex guessed description')
        self.plex.video.set('originallyAvailableAt', '2023-12-31')
        result = syncer.sync(self.db, self.cfg, {}, client=self.plex)
        self.assertEqual(result['status'], 'healthy', result)
        self.assertIn('Quiet bedtime session', self.plex.video.get('summary'))
        self.assertEqual(self.plex.video.get('originallyAvailableAt'), '2024-01-01')

    def test_unindexed_video_waits_for_next_run(self):
        self.plex.video.find('.//Part').set('file', '/video/not-yet.mp4')
        result = syncer.sync(self.db, self.cfg, {}, client=self.plex)
        self.assertEqual(result['status'], 'healthy', result)
        self.assertEqual((result['pending'], result['created']), (1, 0))
        self.assertEqual(self.plex.writes, [])

    def test_reddit_post_description_and_page_link_are_used(self):
        self.db.execute('UPDATE media_assets SET details=?,source_url=? WHERE recording_key=?',
                        ('{}', 'https://v.redd.it/media', 'one'))
        self.db.execute('INSERT INTO video_candidates(recording_key,details) VALUES(?,?)',
                        ('one', json.dumps({'description': 'Soft rain with no talking',
                                            'source_page_url': 'https://www.reddit.com/r/asmr/comments/example'})))
        result = syncer.sync(self.db, self.cfg, {}, client=self.plex)
        self.assertEqual(result['status'], 'healthy', result)
        self.assertIn('Soft rain with no talking', self.plex.video.get('summary'))
        self.assertIn('https://www.reddit.com/r/asmr/comments/example', self.plex.video.get('summary'))

    def test_current_plex_personal_media_agent_is_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'audio').mkdir()
            (root / 'video').mkdir()
            xml = (f'<MediaContainer><Directory key="9" type="movie" agent="tv.plex.agents.none" '
                   f'scanner="Plex Movie" title="ASMR Videos"><Location path="{root / "video"}"/>'
                   '</Directory></MediaContainer>')
            with patch.object(video_media.requests, 'get', return_value=Mock(text=xml, status_code=200)):
                result = video_media.plex_library_validation(
                    {'output_root': str(root / 'audio'), 'video_root': str(root / 'video'),
                     'plex': {'url': 'http://plex', 'video': {'section_id': 9}}},
                    {'plex_token': 'test'})
            self.assertEqual(result['status'], 'healthy')
