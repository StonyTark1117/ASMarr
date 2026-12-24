"""Offline coverage for the independent Visual ASMR asset lifecycle."""
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import bridge as b
import video_media as v


SCHEMA = '''
CREATE TABLE assets(key TEXT PRIMARY KEY,url TEXT,targets TEXT,source TEXT,creator TEXT,title TEXT,
 published INTEGER,saved_path TEXT,state TEXT,attempts INTEGER DEFAULT 0,retry_after INTEGER DEFAULT 0,error TEXT,acquired INTEGER);
CREATE TABLE aliases(id TEXT PRIMARY KEY,asset_key TEXT);
CREATE TABLE creators(id INTEGER PRIMARY KEY,name TEXT UNIQUE,monitored INTEGER,profile_id INTEGER,
 monitor_video INTEGER DEFAULT 0,video_quality_profile_id INTEGER DEFAULT 1);
CREATE TABLE identities(id INTEGER PRIMARY KEY,creator_id INTEGER,kind TEXT,handle TEXT,enabled INTEGER DEFAULT 1);
CREATE TABLE profiles(id INTEGER PRIMARY KEY,settings TEXT);
CREATE TABLE media_assets(recording_key TEXT,media_kind TEXT,wanted INTEGER,state TEXT,saved_path TEXT,
 source_url TEXT,provider_id TEXT,attempts INTEGER DEFAULT 0,retry_after INTEGER DEFAULT 0,error TEXT,acquired INTEGER,details TEXT DEFAULT '{}',PRIMARY KEY(recording_key,media_kind));
CREATE TABLE video_candidates(id INTEGER PRIMARY KEY,recording_key TEXT,provider TEXT,provider_id TEXT,url TEXT,
 normalized_url TEXT,fingerprint TEXT,resolution INTEGER,source_quality INTEGER DEFAULT 0,bitrate INTEGER DEFAULT 0,
 video_codec TEXT,audio_codec TEXT,container TEXT,requires_transcode INTEGER DEFAULT 0,interactive_only INTEGER DEFAULT 0,
 details TEXT DEFAULT '{}',UNIQUE(provider,provider_id),UNIQUE(normalized_url));
CREATE TABLE video_quality_profiles(id INTEGER PRIMARY KEY,name TEXT,resolution TEXT,settings TEXT,is_builtin INTEGER);
CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
CREATE TABLE history(id INTEGER PRIMARY KEY,at TEXT,event TEXT,recording_key TEXT,details TEXT);
CREATE TABLE backfill_jobs(id TEXT PRIMARY KEY,creator_id INTEGER,media_kind TEXT,state TEXT,
 discovered INTEGER DEFAULT 0,eligible INTEGER DEFAULT 0,total INTEGER DEFAULT 0,cursor TEXT,
 started TEXT,updated TEXT,finished TEXT,error TEXT);
'''


class VideoTests(unittest.TestCase):
    def test_background_backfill_cannot_undo_suppression_or_cancellation(self):
        v.ensure_asset_rows(self.db,'recording',video_wanted=True)
        for state in ('suppressed','cancelled'):
            self.db.execute("UPDATE media_assets SET state=?,wanted=0 WHERE media_kind='Video'",(state,))
            v.ensure_asset_rows(self.db,'recording',video_wanted=True)
            row=self.db.execute("SELECT state,wanted FROM media_assets WHERE media_kind='Video'").fetchone()
            self.assertEqual((state,0),tuple(row))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
        self.audio = self.root / 'audio'; self.video = self.root / 'video'; self.downloads = self.root / 'downloads'
        for path in (self.audio, self.video, self.downloads): path.mkdir()
        self.db = sqlite3.connect(':memory:'); self.db.row_factory = sqlite3.Row; self.db.executescript(SCHEMA)
        self.db.execute("INSERT INTO creators VALUES(1,'Creator',1,1,1,1)")
        self.db.execute("INSERT INTO video_quality_profiles VALUES(1,'Any','Any','{}',1)")
        self.db.execute("INSERT INTO assets(key,url,targets,source,creator,title,published,state) VALUES('recording','https://youtu.be/abcdefghijk','[]','youtube','Creator','A visual recording',1704067200,'pending')")
        self.db.execute("INSERT INTO aliases VALUES('recording','recording')")
        self.db.execute("INSERT INTO media_assets(recording_key,media_kind,wanted,state) VALUES('recording','Audio',1,'wanted')")
        self.cfg = {'output_root': str(self.audio), 'video_root': str(self.video),
                    'download_root': str(self.downloads), 'video_free_space_gib': 0,
                    'video_concurrency': 1, 'youtube_binary': '/usr/bin/false',
                    'state_db': str(self.root / 'youtube-state.db')}
        with sqlite3.connect(self.cfg['state_db']) as state:
            state.execute('CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT)')
        pacing = patch.object(v.youtube_source.time, 'sleep')
        pacing.start(); self.addCleanup(pacing.stop)
        self.db.commit()
        submitted = patch.object(b.core.Reddit, 'submitted', return_value=([], None))
        self.submitted = submitted.start()
        self.addCleanup(submitted.stop)
    def tearDown(self): self.db.close(); self.temp.cleanup()

    def video_file(self, name='source.mp4', audio=False):
        path = self.downloads / name
        command = ['ffmpeg','-v','error','-f','lavfi','-i','color=c=black:s=320x240:d=1']
        if audio: command += ['-f','lavfi','-i','sine=frequency=220:duration=1','-shortest','-c:a','aac']
        command += ['-c:v','libx264','-pix_fmt','yuv420p','-y',str(path)]
        subprocess.run(command, check=True)
        return path

    def artwork_file(self, name='source.jpg'):
        path = self.downloads / name
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=c=black:s=320x180',
                        '-frames:v','1','-y',str(path)], check=True)
        return path

    def test_provider_ids_deduplicate_youtube_urls_and_reddit_crossposts(self):
        v.add_candidate(self.db, 'recording', 'youtube', 'https://youtu.be/abcdefghijk?t=2')
        _, added = v.add_candidate(self.db, 'recording', 'youtube', 'https://www.youtube.com/watch?v=abcdefghijk&list=x')
        self.assertFalse(added)
        self.assertEqual(self.db.execute("SELECT count(*) FROM video_candidates").fetchone()[0], 1)
        post = {'id':'crosspost','crosspost_parent_list':[{'id':'original'}]}
        v.add_candidate(self.db, 'recording', 'reddit', 'https://v.redd.it/media/DASH_720.mp4', post)
        provider = self.db.execute("SELECT provider_id FROM video_candidates WHERE provider='reddit'").fetchone()[0]
        self.assertEqual(provider, 'original')

    def test_media_fingerprint_deduplicates_mirrored_provider_ids(self):
        details = {'duration': 301.5, 'filesize': 987654321, 'width': 1920, 'height': 1080}
        v.add_candidate(self.db, 'recording', 'youtube', 'https://youtu.be/abcdefghijk',
                        details=details)
        self.db.execute("""INSERT INTO assets(key,url,targets,source,creator,title,published,state)
                         VALUES('mirror','https://v.redd.it/different','[]','reddit','Creator','Mirror',1704067201,'pending')""")
        self.db.execute("INSERT INTO aliases VALUES('mirror','mirror')")
        key, added = v.add_candidate(self.db, 'mirror', 'reddit',
                                     'https://v.redd.it/different/DASH_1080.mp4',
                                     {'id':'different'}, details)
        self.assertFalse(added)
        self.assertEqual(key, 'recording')
        self.assertEqual(self.db.execute('SELECT count(*) FROM video_candidates').fetchone()[0], 1)

    def test_any_prefers_highest_and_caps_reject_above_target(self):
        candidates = [
            {'resolution':1080,'source_quality':8,'bitrate':5000,'video_codec':'h264','audio_codec':'aac'},
            {'resolution':2160,'source_quality':7,'bitrate':12000,'video_codec':'av1','audio_codec':'opus'},
        ]
        self.assertEqual(v.choose_candidate(candidates, {'resolution':'Any'})['resolution'], 2160)
        self.assertEqual(v.choose_candidate(candidates, {'resolution':'1080p'})['resolution'], 1080)
        self.assertIsNone(v.choose_candidate([dict(candidates[1], provider='prowlarr')],
                                             {'resolution':'1080p'}))
        adaptive = v.choose_candidate([dict(candidates[1], provider='youtube')],
                                      {'resolution':'1080p'})
        self.assertEqual(adaptive['rank'][0], 1080)
        self.assertEqual(v._format_selector(1080),
                         'bestvideo*[height<=1080]+bestaudio/best[height<=1080]')
        self.assertEqual(v._format_selector(), 'bestvideo*+bestaudio/best')

    def test_video_only_import_preserves_audio_wanted_and_names_by_date(self):
        source = self.video_file()
        candidate = {'provider':'youtube','provider_id':'abcdefghijk'}
        result = v.import_video(self.db, self.cfg, 'recording', source, candidate)
        self.assertEqual(result['status'], 'imported'); self.assertFalse(result['hasAudio'])
        saved = Path(result['path']); self.assertTrue(saved.is_file())
        self.assertEqual(saved.relative_to(self.video).parts[:2], ('Creator','2024'))
        self.assertIn('2024-01-01 - A visual recording [youtube-abcdefghijk]', saved.name)
        self.assertEqual(self.db.execute("SELECT state FROM media_assets WHERE media_kind='Audio'").fetchone()[0], 'wanted')

    def test_single_video_master_can_derive_missing_audio(self):
        source = self.video_file(audio=True); calls = []
        def importer(db, cfg, key, path):
            import mutagen
            tags = mutagen.File(path, easy=True)
            self.assertEqual(tags['artist'], ['Creator'])
            self.assertEqual(tags['albumartist'], ['Creator'])
            self.assertEqual(tags['title'], ['A visual recording'])
            self.assertEqual(tags['album'], ['Singles'])
            self.assertEqual(tags['date'], ['2024-01-01'])
            calls.append((key, Path(path).suffix))
            return {'status':'imported'}
        result = v.import_video(self.db, self.cfg, 'recording', source,
                                {'provider':'youtube','provider_id':'abcdefghijk'}, importer)
        self.assertTrue(result['hasAudio']); self.assertEqual(calls, [('recording','.m4a')])

    def test_existing_audio_is_never_overwritten_or_reimported(self):
        existing = self.audio / 'existing.m4a'; existing.write_bytes(b'preserved-audio')
        self.db.execute("UPDATE media_assets SET state='imported',saved_path=? WHERE media_kind='Audio'",
                        (str(existing),))
        source = self.video_file(audio=True)
        importer = Mock()
        v.import_video(self.db, self.cfg, 'recording', source,
                       {'provider':'youtube','provider_id':'abcdefghijk'}, importer)
        importer.assert_not_called()
        row = self.db.execute("SELECT state,saved_path FROM media_assets WHERE media_kind='Audio'").fetchone()
        self.assertEqual((row['state'],row['saved_path']), ('imported',str(existing)))
        self.assertEqual(existing.read_bytes(), b'preserved-audio')

    def test_audio_derivation_failure_does_not_fail_imported_video(self):
        source = self.video_file(audio=True)
        def importer(*_): raise ValueError('audio_import_failed')
        result = v.import_video(self.db, self.cfg, 'recording', source,
                                {'provider':'youtube','provider_id':'abcdefghijk'}, importer)
        states = dict(self.db.execute(
            "SELECT media_kind,state FROM media_assets WHERE recording_key='recording'"))
        self.assertEqual(result['status'], 'imported')
        self.assertEqual(result['derivedAudio']['status'], 'failed')
        self.assertEqual(states, {'Audio':'failed', 'Video':'imported'})
        self.assertTrue(Path(result['path']).is_file())

    def test_audio_tagging_failure_leaves_video_imported_and_audio_retryable(self):
        source = self.video_file(audio=True); importer = Mock()
        with patch.object(v.scraper, 'tag_audio', side_effect=ValueError('audio_tag_failed')):
            result = v.import_video(self.db, self.cfg, 'recording', source,
                                    {'provider':'youtube','provider_id':'abcdefghijk'}, importer)
        importer.assert_not_called()
        self.assertEqual(result['status'], 'imported')
        self.assertEqual(result['derivedAudio'], {'status':'failed','error':'audio_tag_failed'})
        self.assertEqual(self.db.execute("SELECT state FROM media_assets WHERE media_kind='Audio'").fetchone()[0], 'failed')

    def test_compatible_artwork_is_stored_with_matching_basename(self):
        source, artwork = self.video_file(), self.artwork_file()
        result = v.import_video(self.db, self.cfg, 'recording', source,
                                {'provider':'youtube','provider_id':'abcdefghijk'}, artwork=artwork)
        saved, saved_artwork = Path(result['path']), Path(result['artworkPath'])
        self.assertTrue(saved_artwork.is_file())
        self.assertEqual(saved.with_suffix(''), saved_artwork.with_suffix(''))

    def test_invalid_artwork_rolls_back_new_video(self):
        source, artwork = self.video_file(), self.downloads / 'invalid.jpg'
        artwork.write_bytes(b'not an image')
        with self.assertRaisesRegex(ValueError, 'artwork_invalid'):
            v.import_video(self.db, self.cfg, 'recording', source,
                           {'provider':'youtube','provider_id':'abcdefghijk'}, artwork=artwork)
        self.assertFalse(list(self.video.rglob('*.mp4')))
        self.assertFalse(list(self.video.rglob('*.asmarr-part')))

    def test_atomic_import_cleans_partial_on_interruption(self):
        source = self.video_file()
        with patch.object(v.shutil, 'copyfileobj', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                v.import_video(self.db, self.cfg, 'recording', source, {'provider':'youtube','provider_id':'id'})
        self.assertFalse(list(self.video.rglob('*.asmarr-part'))); self.assertTrue(source.exists())

    def test_collision_never_replaces_an_existing_video(self):
        first = self.video_file('first.mp4')
        candidate = {'provider':'youtube','provider_id':'abcdefghijk'}
        imported = Path(v.import_video(self.db, self.cfg, 'recording', first, candidate)['path'])
        original = imported.read_bytes()
        second = self.video_file('second.mp4', audio=True)
        with self.assertRaisesRegex(ValueError, 'destination_conflict'):
            v.import_video(self.db, self.cfg, 'recording', second, candidate)
        self.assertEqual(imported.read_bytes(), original)
        self.assertFalse(list(self.video.rglob('*.asmarr-part')))

    def test_low_space_pauses_without_starting_transfer(self):
        self.cfg['video_free_space_gib'] = 10**12
        v.add_candidate(self.db, 'recording', 'youtube', 'https://youtu.be/abcdefghijk')
        with patch.object(v, 'download_video') as download:
            result = v.process_queue(self.db, self.cfg)
        self.assertEqual(result['status'], 'paused_low_space'); download.assert_not_called()

    def test_default_concurrency_runs_one_transfer(self):
        v.add_candidate(self.db, 'recording', 'youtube', 'https://youtu.be/abcdefghijk', details={'height':1080})
        with patch.object(v, 'download_video', return_value={'status':'imported'}) as download:
            result = v.process_queue(self.db, self.cfg)
        self.assertEqual(result['concurrency'], 1); self.assertEqual(download.call_count, 1)

    def test_video_queue_round_robins_creators_before_repeating_a_prolific_creator(self):
        self.db.execute("INSERT INTO creators VALUES(2,'Other Creator',1,1,1,1)")
        self.db.execute("""INSERT INTO assets(key,url,targets,source,creator,title,published,state)
                         VALUES('creator-second','https://youtu.be/secondvideo1','[]','youtube','Creator','Newer video',1704067300,'pending'),
                               ('other-first','https://youtu.be/othervideo01','[]','youtube','Other Creator','Older video',1704067100,'pending')""")
        urls = {'recording': 'https://youtu.be/abcdefghijk',
                'creator-second': 'https://youtu.be/secondvideo1',
                'other-first': 'https://youtu.be/othervideo01'}
        for key, url in urls.items():
            self.db.execute("INSERT INTO media_assets(recording_key,media_kind,wanted,state) VALUES(?,'Video',1,'wanted')", (key,))
            v.add_candidate(self.db, key, 'youtube', url)
        self.cfg['video_concurrency'] = 2
        selected = []

        def transfer(_db, _cfg, row, _candidate, _audio_importer):
            selected.append(row['creator'])
            return {'key': row['recording_key'], 'status': 'complete'}

        with patch.object(v, '_process_transfer', side_effect=transfer):
            result = v.process_queue(self.db, self.cfg)

        self.assertEqual(result['concurrency'], 2)
        self.assertEqual(selected, ['Creator', 'Other Creator'])
        self.assertEqual(self.db.execute("SELECT value FROM meta WHERE key='video_queue_last_creator'").fetchone()[0], '"Other Creator"')

    def test_video_queue_rotates_creators_instead_of_retrying_one_catalog(self):
        v.add_candidate(self.db, 'recording', 'youtube', 'https://youtu.be/abcdefghijk')
        self.db.execute("""INSERT INTO assets(key,url,targets,source,creator,title,published,state)
                         VALUES('same-creator','https://youtu.be/samecreator1','[]','youtube','Creator','Another',0,'pending')""")
        self.db.execute("INSERT INTO aliases VALUES('same-creator','same-creator')")
        self.db.execute("INSERT INTO media_assets(recording_key,media_kind,wanted,state) VALUES('same-creator','Audio',1,'wanted')")
        self.db.execute("INSERT INTO creators VALUES(2,'Other creator',1,1,1,1)")
        self.db.execute("""INSERT INTO assets(key,url,targets,source,creator,title,published,state)
                         VALUES('other-creator','https://youtu.be/othercreator1','[]','youtube','Other creator','Other',0,'pending')""")
        self.db.execute("INSERT INTO aliases VALUES('other-creator','other-creator')")
        self.db.execute("INSERT INTO media_assets(recording_key,media_kind,wanted,state) VALUES('other-creator','Audio',1,'wanted')")
        v.add_candidate(self.db, 'same-creator', 'youtube', 'https://youtu.be/samecreator1')
        v.add_candidate(self.db, 'other-creator', 'youtube', 'https://youtu.be/othercreator1')
        self.db.commit()
        with patch.object(v, 'download_video', side_effect=ValueError('video_metadata_failed')):
            first = v.process_queue(self.db, self.cfg)
            self.db.execute("UPDATE media_assets SET retry_after=0 WHERE media_kind='Video'")
            self.db.commit()
            second = v.process_queue(self.db, self.cfg)
        self.assertEqual(first['jobs'][0]['key'], 'recording')
        self.assertEqual(second['jobs'][0]['key'], 'other-creator')

    def test_free_space_is_rechecked_before_each_transfer(self):
        self.cfg.update(video_concurrency=2, video_free_space_gib=20)
        self.db.execute("""INSERT INTO assets(key,url,targets,source,creator,title,published,state)
                         VALUES('second','https://youtu.be/secondvideo1','[]','youtube','Creator','Second',1704067201,'pending')""")
        self.db.execute("INSERT INTO aliases VALUES('second','second')")
        self.db.execute("INSERT INTO media_assets(recording_key,media_kind,wanted,state) VALUES('second','Audio',1,'wanted')")
        v.add_candidate(self.db, 'recording', 'youtube', 'https://youtu.be/abcdefghijk', details={'height':1080})
        v.add_candidate(self.db, 'second', 'youtube', 'https://youtu.be/secondvideo1', details={'height':720})
        enough, low = 30 * 1024 ** 3, 10 * 1024 ** 3
        usage = lambda free: type('Usage', (), {'free': free})()
        with patch.object(v.shutil, 'disk_usage', side_effect=[usage(enough), usage(enough), usage(low)]), \
             patch.object(v, 'download_video', return_value={'status':'imported'}) as download:
            result = v.process_queue(self.db, self.cfg)
        self.assertEqual(result['status'], 'paused_low_space')
        self.assertEqual(result['available'], low)
        self.assertEqual(download.call_count, 1)

    def test_configured_concurrency_runs_multiple_file_database_transfers(self):
        database_path = self.root / 'video-queue.db'
        file_db = sqlite3.connect(database_path)
        file_db.row_factory = sqlite3.Row
        self.db.backup(file_db)
        file_db.execute("""INSERT INTO assets(key,url,targets,source,creator,title,published,state)
                         VALUES('second','https://youtu.be/secondvideo1','[]','youtube','Creator','Second',1704067201,'pending')""")
        file_db.execute("INSERT INTO aliases VALUES('second','second')")
        file_db.execute("INSERT INTO media_assets(recording_key,media_kind,wanted,state) VALUES('second','Audio',1,'wanted')")
        v.add_candidate(file_db, 'recording', 'youtube', 'https://youtu.be/abcdefghijk', details={'height':1080})
        v.add_candidate(file_db, 'second', 'youtube', 'https://youtu.be/secondvideo1', details={'height':720})
        file_db.commit()
        cfg = dict(self.cfg, video_concurrency=2)
        barrier = threading.Barrier(2)
        active = maximum = 0
        guard = threading.Lock()

        def transfer(*_):
            nonlocal active, maximum
            with guard:
                active += 1
                maximum = max(maximum, active)
            barrier.wait(timeout=2)
            time.sleep(.05)
            with guard:
                active -= 1
            return {'status':'imported'}

        try:
            with patch.object(v, 'download_video', side_effect=transfer) as download:
                result = v.process_queue(file_db, cfg)
            self.assertEqual(result['concurrency'], 2)
            self.assertEqual(download.call_count, 2)
            self.assertEqual(maximum, 2)
        finally:
            file_db.close()

    def test_terminal_source_is_unavailable_while_transient_failure_retries(self):
        v.add_candidate(self.db, 'recording', 'youtube', 'https://youtu.be/abcdefghijk')
        with patch.object(v, 'download_video', side_effect=v.VideoUnavailable('video_source_unavailable')):
            result = v.process_queue(self.db, self.cfg)
        row = self.db.execute("SELECT state,attempts FROM media_assets WHERE media_kind='Video'").fetchone()
        self.assertEqual((row['state'], row['attempts']), ('unavailable', 0))
        self.assertEqual(result['jobs'][0]['status'], 'unavailable')
        self.db.execute("UPDATE media_assets SET state='wanted',error=NULL")
        with patch.object(v, 'download_video', side_effect=ValueError('video_download_failed')):
            result = v.process_queue(self.db, self.cfg)
        row = self.db.execute("SELECT state,attempts,retry_after FROM media_assets WHERE media_kind='Video'").fetchone()
        self.assertEqual((row['state'], row['attempts']), ('failed', 1))
        self.assertGreater(row['retry_after'], 0)
        self.assertEqual(result['jobs'][0]['status'], 'failed')

    def test_source_cooldown_defers_video_without_consuming_an_attempt(self):
        v.add_candidate(self.db, 'recording', 'youtube', 'https://youtu.be/abcdefghijk')
        with patch.object(v, 'download_video', side_effect=ValueError('youtube_paused_source')):
            result = v.process_queue(self.db, self.cfg)
        row = self.db.execute("SELECT state,attempts,retry_after,error FROM media_assets WHERE media_kind='Video'").fetchone()
        self.assertEqual((row['state'], row['attempts'], row['retry_after'], row['error']),
                         ('wanted', 0, 0, None))
        self.assertEqual(result['status'], 'paused_source')
        self.assertEqual(result['deferred'], 1)
        self.assertEqual(result['jobs'][0]['status'], 'deferred')

    def test_private_download_and_below_minimum_duration_are_terminal(self):
        candidate = {'url':'https://youtu.be/abcdefghijk', 'provider':'youtube',
                     'provider_id':'abcdefghijk'}
        failed = Mock(returncode=1, stdout='', stderr='ERROR: Private video')
        with patch.object(v.subprocess, 'run', return_value=failed):
            with self.assertRaisesRegex(v.VideoUnavailable, 'source_unavailable'):
                v.download_video(self.db, self.cfg, 'recording', candidate)
        unavailable = Mock(returncode=1, stdout='', stderr='ERROR: [youtube] id: This video is unavailable')
        with patch.object(v.subprocess, 'run', return_value=unavailable):
            with self.assertRaisesRegex(v.VideoUnavailable, 'source_unavailable'):
                v.download_video(self.db, self.cfg, 'recording', candidate)
        source = self.video_file()
        self.cfg['youtube_min_duration_seconds'] = 2
        with self.assertRaisesRegex(v.VideoUnavailable, 'below_minimum_duration'):
            v.import_video(self.db, self.cfg, 'recording', source, candidate)
        self.assertFalse(list(self.video.rglob('*.mp4')))

    def test_interrupted_backfill_resumes_from_durable_cursor(self):
        self.db.execute("""INSERT INTO assets(key,url,targets,source,creator,title,published,state)
                         VALUES('second','https://example.invalid/second',?,'reddit','Creator','[F4A] ASMR second',1704067201,'pending')""",
                        (json.dumps([['youtube','https://youtu.be/secondvideo1']]),))
        self.db.execute("INSERT INTO aliases VALUES('second','second')")
        self.db.execute("""INSERT INTO backfill_jobs(id,creator_id,media_kind,state,discovered,eligible,total,cursor,started,updated)
                         VALUES('resume',1,'Video','interrupted',0,0,1,?,'then','then')""",
                        (json.dumps({'phase':'known','index':1}),))
        result = v.backfill(self.db, self.cfg, {}, {'creatorId':1}, b.core)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(self.db.execute("SELECT count(*) FROM video_candidates").fetchone()[0], 1)
        row = self.db.execute("SELECT state,total,cursor FROM backfill_jobs").fetchone()
        self.assertEqual((row['state'], row['total'], row['cursor']), ('completed', 2, None))

    def test_full_history_uses_approved_youtube_and_reddit_with_eligibility(self):
        self.db.execute("INSERT INTO identities(creator_id,kind,handle) VALUES(1,'youtube','channel-1'),(1,'reddit','creator_user')")
        eligible = {'id':'youtube001a','title':'ASMR sleep','duration':300,
                    'availability':'public','live_status':'not_live','timestamp':1704067202,
                    'height':1080}
        private = {'id':'youtube002b','title':'ASMR private','duration':300,
                   'availability':'private','live_status':'not_live','timestamp':1704067203}
        reddit_video = {'id':'reddit1','author':'Creator_User','title':'[F4A] ASMR visual',
                        'over_18':False,'created_utc':1704067204,
                        'url_overridden_by_dest':'https://v.redd.it/redditmedia1',
                        'secure_media':{'reddit_video':{'duration':300,'fallback_url':'https://v.redd.it/redditmedia1/DASH_720.mp4'}}}
        reddit_short = {'id':'reddit2','author':'creator_user','title':'[F4A] ASMR short',
                        'over_18':False,'created_utc':1704067205,
                        'url_overridden_by_dest':'https://v.redd.it/shortmedia1',
                        'secure_media':{'reddit_video':{'duration':30,'fallback_url':'https://v.redd.it/shortmedia1/DASH_720.mp4'}}}
        reddit_youtube = {'id':'reddit3','author':'creator_user','title':'[F4A] ASMR linked',
                          'over_18':False,'created_utc':1704067206,
                          'url_overridden_by_dest':'https://youtu.be/youtube001a'}
        cfg = dict(self.cfg, subreddits=['asmr'], youtube_min_duration_seconds=180,
                   video_reddit_history_pages=5)
        with patch.object(b.core.youtube, 'listing', return_value=[eligible, private]), \
             patch.object(b.core.Reddit, 'page', return_value=([reddit_video, reddit_short, reddit_youtube], None)):
            result = v.backfill(self.db, cfg, {'reddit':{}}, {'creatorId':1}, b.core)
        self.assertEqual(result['state'], 'completed')
        candidates = self.db.execute("SELECT provider,provider_id FROM video_candidates ORDER BY provider").fetchall()
        self.assertEqual([(r['provider'],r['provider_id']) for r in candidates],
                         [('reddit','reddit1'),('youtube','youtube001a')])
        self.assertEqual(result['discovered'], 5)
        self.assertEqual(result['eligible'], 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM media_assets WHERE media_kind='Video' AND wanted=1").fetchone()[0], 2)

    def test_scheduled_reddit_target_extraction_filters_age_and_duration(self):
        base = {'id':'reddit1','author':'creator','title':'[F4A] ASMR visual',
                'over_18':False,'url_overridden_by_dest':'https://v.redd.it/media1',
                'selftext':'mirror https://youtu.be/abcdefghijk',
                'secure_media':{'reddit_video':{'duration':300}}}
        self.assertEqual(v.reddit_video_targets(base, 180), [
            ('reddit','https://v.redd.it/media1'),
            ('youtube','https://www.youtube.com/watch?v=abcdefghijk')])
        self.assertEqual(v.reddit_video_targets(dict(base, over_18=True), 180), [])
        short = dict(base, secure_media={'reddit_video':{'duration':30}}, selftext='')
        self.assertEqual(v.reddit_video_targets(short, 180), [])

    def test_linked_reddit_history_includes_uploads_outside_configured_feeds(self):
        self.db.execute("INSERT INTO identities(creator_id,kind,handle) VALUES(1,'reddit','Creator_User')")
        def post(identifier):
            return {'id':identifier,'author':'creator_user','title':'[F4A] ASMR visual',
                    'over_18':False,'created_utc':1704067204,
                    'url_overridden_by_dest':f'https://v.redd.it/{identifier}',
                    'secure_media':{'reddit_video':{'duration':300}}}
        self.submitted.side_effect = [([post('shared'), post('outside')], 'next'),
                                      ([post('oldest')], None)]
        cfg = dict(self.cfg, subreddits=['asmr'], video_reddit_history_pages=1)
        with patch.object(b.core.Reddit, 'page', return_value=([post('shared')], None)) as feed:
            first = v.backfill(self.db, cfg, {'reddit':{}}, {'creatorId':1}, b.core)
            self.assertEqual(first['state'], 'interrupted')
            cursor = json.loads(self.db.execute('SELECT cursor FROM backfill_jobs').fetchone()[0])
            self.assertEqual((cursor['phase'], cursor['after']), ('reddit_accounts', 'next'))
            second = v.backfill(self.db, cfg, {'reddit':{}}, {'creatorId':1}, b.core)
        self.assertEqual(second['state'], 'completed')
        self.assertEqual(feed.call_count, 1)
        self.assertEqual([call.args for call in self.submitted.call_args_list],
                         [('creator_user', None), ('creator_user', 'next')])
        self.assertEqual(self.db.execute('SELECT count(*) FROM video_candidates').fetchone()[0], 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM media_assets WHERE media_kind='Video' AND wanted=1").fetchone()[0], 3)

    def test_youtube_history_continues_beyond_old_limit_and_recovers_failed_page(self):
        self.db.execute("INSERT INTO identities(creator_id,kind,handle) VALUES(1,'youtube','channel-1')")
        self.db.execute("""INSERT INTO backfill_jobs(id,creator_id,media_kind,state,cursor,started,updated)
                         VALUES('resume',1,'Video','interrupted',?,'then','then')""",
                        (json.dumps({'phase':'youtube','channel':0,'index':10000}),))
        entries = [{'id':f'video{i:06d}','title':'ASMR sleep','duration':300,
                    'availability':'public','height':1080} for i in (10001,10002,10003)]
        cfg = dict(self.cfg, video_history_page_size=2, video_youtube_history_pages=1)
        with patch.object(b.core.youtube, 'listing', side_effect=[entries[:2],
                         b.core.youtube.YouTubeError('youtube_rate_limited'), entries[2:]]) as listing:
            first = v.backfill(self.db, cfg, {}, {'creatorId':1}, b.core)
            self.assertEqual(first['state'], 'interrupted')
            with self.assertRaises(b.core.youtube.YouTubeError):
                v.backfill(self.db, cfg, {}, {'creatorId':1}, b.core)
            final = v.backfill(self.db, cfg, {}, {'creatorId':1}, b.core)
        self.assertEqual(final['state'], 'completed')
        self.assertEqual([(c.args[2],c.kwargs['start']) for c in listing.call_args_list],
                         [(10002,10001),(10004,10003),(10004,10003)])
        self.assertTrue(all(c.kwargs['all_uploads'] for c in listing.call_args_list))
        self.assertEqual(self.db.execute('SELECT count(*) FROM video_candidates').fetchone()[0], 3)

    def test_video_backfill_applies_creator_duration_topics_and_exclusions(self):
        rules = {'minimumDuration':600,'requiredTopics':['rain'],'excludedTerms':['preview']}
        self.db.execute('INSERT INTO profiles VALUES(1,?)', (json.dumps(rules),))
        self.db.execute("INSERT INTO identities(creator_id,kind,handle) VALUES(1,'youtube','channel-1')")
        entries = [{'id':f'video{i:06d}','title':title,'duration':duration,'availability':'public'}
                   for i,title,duration in [(1,'ASMR rain',700),(2,'ASMR rain',300),
                                             (3,'ASMR sleep',700),(4,'ASMR rain preview',700)]]
        with patch.object(b.core.youtube, 'listing', return_value=entries):
            result = v.backfill(self.db, self.cfg, {}, {'creatorId':1}, b.core)
        self.assertEqual(result['eligible'], 1)
        self.assertEqual(self.db.execute('SELECT provider_id FROM video_candidates').fetchone()[0], 'video000001')

    def test_video_import_enforces_creator_minimum_duration(self):
        self.db.execute('INSERT INTO profiles VALUES(1,?)', (json.dumps({'minimumDuration':600}),))
        with self.assertRaisesRegex(v.VideoUnavailable, 'minimum_duration'):
            v.import_video(self.db, self.cfg, 'recording', self.video_file(),
                           {'provider':'youtube','provider_id':'abcdefghijk'})
        self.assertEqual(list(self.video.rglob('*.mp4')), [])

    def test_video_revalidates_source_metadata_before_transferring_media(self):
        candidate = {'provider':'youtube','provider_id':'abcdefghijk','url':'https://youtu.be/abcdefghijk'}
        base = {'title':'ASMR rain','duration':700,'availability':'public','age_limit':0}
        self.db.execute('INSERT INTO profiles VALUES(1,?)', (json.dumps({'excludedTerms':['preview']}),))
        for override in ({'availability':'private'}, {'age_limit':18}, {'live_status':'is_live'},
                         {'duration':30}, {'title':'ASMR rain preview'}):
            with self.subTest(override=override):
                metadata = Mock(returncode=0, stdout=json.dumps(dict(base, **override)), stderr='')
                with patch.object(v.subprocess, 'run', return_value=metadata) as run:
                    with self.assertRaises(v.VideoUnavailable):
                        v.download_video(self.db, self.cfg, 'recording', candidate)
                self.assertEqual(run.call_count, 1)
                self.assertIn('--skip-download', run.call_args.args[0])
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_video_transfer_uses_validated_metadata_and_actual_publication_date(self):
        candidate = {'provider':'youtube','provider_id':'abcdefghijk','url':'https://youtu.be/abcdefghijk'}
        info = {'id':'abcdefghijk','title':'ASMR sleep','duration':700,'availability':'public','upload_date':'20230304',
                'formats':[{'height':1080,'vcodec':'av01.0.08M.08','acodec':'none'}]}
        def execute(command, **_):
            if '--dump-single-json' in command:
                return Mock(returncode=0, stdout=json.dumps(info), stderr='')
            source_json = Path(command[command.index('--load-info-json') + 1])
            self.assertEqual(json.loads(source_json.read_text()), info)
            self.assertEqual(source_json.stat().st_mode & 0o777, 0o600)
            output = Path(command[command.index('-o') + 1].replace('%(ext)s','mp4'))
            output.write_bytes(b'fixture media')
            return Mock(returncode=0, stdout=str(output), stderr='')
        with patch.object(v.subprocess, 'run', side_effect=execute) as run, \
             patch.object(v, 'probe', return_value={'streams':[{'codec_type':'video','height':1080}]}) as probe, \
             patch.object(v, 'import_video', return_value={'status':'imported'}) as imported:
            v.download_video(self.db, self.cfg, 'recording', candidate)
        self.assertEqual(run.call_count, 2)  # One metadata request, one media transfer.
        self.assertEqual(imported.call_args.args[4]['published'], 1677888000)
        self.assertEqual(self.db.execute("SELECT published FROM assets WHERE key='recording'").fetchone()[0], 1704067200)
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_video_refuses_degraded_sd_formats_before_transfer(self):
        candidate = {'provider':'youtube','provider_id':'abcdefghijk','url':'https://youtu.be/abcdefghijk'}
        info = {'id':'abcdefghijk','title':'ASMR sleep','duration':700,'availability':'public',
                'formats':[{'height':360,'vcodec':'avc1.42001e','acodec':'mp4a.40.2'}]}
        with patch.object(v.youtube_source, 'run', return_value=Mock(stdout=json.dumps(info))) as run, \
             patch.object(v.youtube_source, 'pause_quality_failure') as pause:
            with self.assertRaisesRegex(ValueError, 'youtube_hd_formats_unavailable'):
                v.download_video(self.db, self.cfg, 'recording', candidate)
        self.assertEqual(run.call_count, 1)
        pause.assert_called_once()

    def test_video_refuses_sd_output_even_when_hd_was_listed(self):
        candidate = {'provider':'youtube','provider_id':'abcdefghijk','url':'https://youtu.be/abcdefghijk'}
        info = {'id':'abcdefghijk','title':'ASMR sleep','duration':700,'availability':'public',
                'formats':[{'height':1080,'vcodec':'av01.0.08M.08','acodec':'none'}]}
        def execute(args, *_):
            if '--dump-single-json' in args:return Mock(stdout=json.dumps(info))
            output=Path(args[args.index('-o')+1].replace('%(ext)s','mp4'))
            output.write_bytes(b'fixture media')
            return Mock(stdout=str(output))
        with patch.object(v.youtube_source, 'run', side_effect=execute), \
             patch.object(v, 'probe', return_value={'streams':[{'codec_type':'video','height':360}]}), \
             patch.object(v.youtube_source, 'pause_quality_failure') as pause, \
             patch.object(v, 'import_video') as imported:
            with self.assertRaisesRegex(ValueError, 'youtube_hd_download_unavailable'):
                v.download_video(self.db, self.cfg, 'recording', candidate)
        pause.assert_called_once()
        imported.assert_not_called()

    def test_reddit_account_failure_preserves_page_and_opt_out_prevents_resume(self):
        self.db.execute("INSERT INTO identities(creator_id,kind,handle) VALUES(1,'reddit','creator_user')")
        self.submitted.side_effect = b.core.SourceError('http_429')
        with self.assertRaises(b.core.SourceError):
            v.backfill(self.db, self.cfg, {}, {'creatorId':1}, b.core)
        cursor = json.loads(self.db.execute('SELECT cursor FROM backfill_jobs').fetchone()[0])
        self.assertEqual(cursor['phase'], 'reddit_accounts')
        self.db.execute('UPDATE creators SET monitor_video=0')
        self.submitted.reset_mock()
        result = v.backfill(self.db, self.cfg, {}, {'creatorId':1}, b.core)
        self.assertEqual(result['state'], 'cancelled')
        self.submitted.assert_not_called()

    def test_reddit_history_continuation_resumes_until_exhausted(self):
        self.db.execute("INSERT INTO identities(creator_id,kind,handle) VALUES(1,'reddit','creator')")
        def post(identifier):
            return {'id':identifier,'author':'creator','title':'[F4A] ASMR visual',
                    'over_18':False,'created_utc':1704067204,
                    'url_overridden_by_dest':f'https://v.redd.it/{identifier}',
                    'secure_media':{'reddit_video':{'duration':300}}}
        cfg = dict(self.cfg, subreddits=['asmr'], youtube_min_duration_seconds=180,
                   video_reddit_history_pages=1)
        with patch.object(b.core.Reddit, 'page', side_effect=[([post('first')],'next-page'),
                                                               ([post('second')],None)]) as page:
            first = v.backfill(self.db, cfg, {'reddit':{}}, {'creatorId':1}, b.core)
            second = v.backfill(self.db, cfg, {'reddit':{}}, {'creatorId':1}, b.core)
        self.assertEqual((first['state'],second['state']), ('interrupted','completed'))
        self.assertEqual(page.call_args_list[0].args, ('asmr',None))
        self.assertEqual(page.call_args_list[1].args, ('asmr','next-page'))
        self.assertEqual(self.db.execute('SELECT count(*) FROM video_candidates').fetchone()[0], 2)

    def test_roots_and_interactive_prowlarr_safety(self):
        with self.assertRaisesRegex(ValueError, 'overlap'): v.validate_roots('/media/asmr', '/media/asmr/video')
        candidate = v.rank_candidate({'resolution':1080,'requires_transcode':False}, {'resolution':'Any'})
        self.assertIsNotNone(candidate)
        # Video Prowlarr results are tagged interactive-only by the bridge and
        # video queue processing only reads candidates with interactive_only=0.
        self.db.execute("INSERT INTO video_candidates(recording_key,provider,provider_id,url,normalized_url,interactive_only) VALUES('recording','prowlarr','p','magnet:x','magnet:x',1)")
        self.db.execute("INSERT OR REPLACE INTO media_assets(recording_key,media_kind,wanted,state) VALUES('recording','Video',1,'wanted')")
        with patch.object(v, 'download_video') as download:
            result = v.process_queue(self.db, self.cfg)
        download.assert_not_called(); self.assertEqual(result['jobs'][0]['status'], 'unavailable')

    def plex_response(self, body):
        response = Mock()
        response.text = body
        response.raise_for_status.return_value = None
        return response

    def test_plex_accepts_only_dedicated_other_videos_library(self):
        self.cfg['plex'] = {'url':'http://plex:32400','video':{'section_id':9}}
        sections = ('<MediaContainer><Directory key="9" type="movie" '
                    'agent="com.plexapp.agents.none" scanner="Plex Video Files Scanner" '
                    f'title="ASMarr Videos"><Location path="{self.video}"/>'
                    '</Directory></MediaContainer>')
        with patch.object(v.requests, 'get', return_value=self.plex_response(sections)) as get:
            result = v.plex_library_validation(self.cfg, {'plex_token':'secret'})
        self.assertEqual(result['type'], 'Other Videos')
        self.assertEqual(result['sectionId'], 9)
        self.assertTrue(result['rootAccessible'])
        get.assert_called_once()

    def test_plex_rejects_an_inaccessible_video_root(self):
        self.cfg['video_root'] = str(self.root / 'missing-video-root')
        self.cfg['plex'] = {'url':'http://plex:32400','video':{'section_id':9}}
        with self.assertRaisesRegex(ValueError, 'root_not_accessible'):
            v.plex_library_validation(self.cfg, {'plex_token':'secret'})

    def test_plex_rejects_movie_tv_audio_and_overlapping_bindings(self):
        self.cfg['plex'] = {'url':'http://plex:32400','video':{'section_id':9}}
        invalid = [
            '<Directory key="9" type="movie" agent="tv.plex.agents.movie" scanner="Plex Movie"/>',
            '<Directory key="9" type="show" agent="tv.plex.agents.series" scanner="Plex TV Series"/>',
            '<Directory key="9" type="artist" agent="tv.plex.agents.music" scanner="Plex Music"/>',
        ]
        for section in invalid:
            with self.subTest(section=section), patch.object(
                    v.requests, 'get', return_value=self.plex_response(
                        '<MediaContainer>' + section + '</MediaContainer>')):
                with self.assertRaisesRegex(ValueError, 'must_be_other_videos'):
                    v.plex_library_validation(self.cfg, {'plex_token':'secret'})
        common_parent = self.root
        valid_section = ('<MediaContainer><Directory key="9" type="movie" '
                         'agent="com.plexapp.agents.none" scanner="Plex Video Files Scanner">'
                         f'<Location path="{common_parent}"/></Directory></MediaContainer>')
        with patch.object(v.requests, 'get', return_value=self.plex_response(valid_section)):
            with self.assertRaisesRegex(ValueError, 'libraries_overlap'):
                v.plex_library_validation(self.cfg, {'plex_token':'secret'})
        extra_root = self.root / 'other-videos'; extra_root.mkdir()
        mixed_section = ('<MediaContainer><Directory key="9" type="movie" '
                         'agent="com.plexapp.agents.none" scanner="Plex Video Files Scanner">'
                         f'<Location path="{self.video}"/><Location path="{extra_root}"/>'
                         '</Directory></MediaContainer>')
        with patch.object(v.requests, 'get', return_value=self.plex_response(mixed_section)):
            with self.assertRaisesRegex(ValueError, 'must_be_dedicated'):
                v.plex_library_validation(self.cfg, {'plex_token':'secret'})

    def test_plex_refresh_targets_only_the_configured_video_section(self):
        self.cfg['plex'] = {'url':'http://plex:32400','video':{'section_id':9}}
        with self.db:
            v._meta_set(self.db, 'plex_video_pending_paths', ['/video/one.mp4'])
        response = self.plex_response('<MediaContainer/>')
        with patch.object(v, 'plex_library_validation', return_value={'status':'healthy'}), \
             patch.object(v.requests, 'get', return_value=response) as get:
            result = v.plex_refresh(self.db, self.cfg, {'plex_token':'secret'})
        self.assertEqual(result['status'], 'refresh_requested')
        self.assertEqual(result['paths'], 1)
        self.assertEqual(get.call_args.args[0], 'http://plex:32400/library/sections/9/refresh')
        self.assertEqual(v._meta_get(self.db, 'plex_video_pending_paths'), [])

    def test_scan_tracks_move_rename_delete_restore_and_refreshes_only_video(self):
        result = v.import_video(self.db, self.cfg, 'recording', self.video_file(),
                                {'provider':'youtube','provider_id':'abcdefghijk'})
        saved = Path(result['path'])
        audio_before = tuple(self.db.execute("SELECT * FROM media_assets WHERE media_kind='Audio'").fetchone())
        self.cfg['plex'] = {'url':'http://plex:32400','section_id':3,'video':{'section_id':9}}
        # Imported files remain reconciled even after monitoring is disabled.
        self.db.execute('UPDATE creators SET monitor_video=0')
        moved = self.video / 'Organized' / 'renamed.mp4'; moved.parent.mkdir()
        with patch.object(v, 'plex_library_validation', return_value={'status':'healthy'}), \
             patch.object(v.requests, 'get', return_value=self.plex_response('<MediaContainer/>')) as get:
            v.plex_refresh(self.db, self.cfg, {'plex_token':'secret'})
            saved.rename(moved)
            scan = v.scan_library(self.db, self.cfg)
            self.assertEqual(scan['changes'][0]['change'], 'moved')
            self.assertEqual(scan['changes'][0]['path'], str(moved))
            self.assertEqual(set(v._meta_get(self.db, 'plex_video_pending_paths')), {str(saved),str(moved)})
            v.plex_refresh(self.db, self.cfg, {'plex_token':'secret'})
            retained = moved.read_bytes(); moved.unlink()
            self.assertEqual(v.scan_library(self.db, self.cfg)['changes'][0]['status'], 'missing')
            v.plex_refresh(self.db, self.cfg, {'plex_token':'secret'})
            self.assertEqual(v.scan_library(self.db, self.cfg)['changes'], [])
            self.assertEqual(v.plex_refresh(self.db, self.cfg, {'plex_token':'secret'})['status'], 'not_needed')
            moved.write_bytes(retained)
            self.assertEqual(v.scan_library(self.db, self.cfg)['changes'][0]['change'], 'restored')
            v.plex_refresh(self.db, self.cfg, {'plex_token':'secret'})
        self.assertEqual([call.args[0] for call in get.call_args_list],
                         ['http://plex:32400/library/sections/9/refresh'] * 4)
        self.assertEqual(tuple(self.db.execute("SELECT * FROM media_assets WHERE media_kind='Audio'").fetchone()), audio_before)
        self.assertEqual(self.db.execute('SELECT count(*) FROM history').fetchone()[0], 3)
        self.assertTrue(moved.is_file())

    def test_scan_refuses_ambiguous_moves_and_outside_symlinks(self):
        result = v.import_video(self.db, self.cfg, 'recording', self.video_file(),
                                {'provider':'youtube','provider_id':'abcdefghijk'})
        saved = Path(result['path']); data = saved.read_bytes(); saved.unlink()
        first, second = self.video / 'first.mp4', self.video / 'second.mp4'
        first.write_bytes(data); second.write_bytes(data)
        self.assertEqual(v.scan_library(self.db, self.cfg)['changes'][0]['status'], 'missing')
        self.assertEqual(self.db.execute("SELECT saved_path FROM media_assets WHERE media_kind='Video'").fetchone()[0], str(saved))
        first.unlink(); second.unlink()
        outside = self.root / 'outside.mp4'; outside.write_bytes(data)
        first.symlink_to(outside)
        self.assertEqual(v.scan_library(self.db, self.cfg)['changes'], [])
        self.assertEqual(self.db.execute("SELECT state FROM media_assets WHERE media_kind='Video'").fetchone()[0], 'missing')
        self.assertEqual(outside.read_bytes(), data)

    def test_scan_failure_never_marks_files_missing_or_queues_refresh(self):
        result = v.import_video(self.db, self.cfg, 'recording', self.video_file(),
                                {'provider':'youtube','provider_id':'abcdefghijk'})
        with self.db: v._meta_set(self.db, 'plex_video_pending_paths', [])
        def denied(root, *, followlinks, onerror):
            onerror(PermissionError('unreadable directory'))
        with patch.object(v.os, 'walk', side_effect=denied):
            with self.assertRaises(PermissionError): v.scan_library(self.db, self.cfg)
        self.assertEqual(self.db.execute("SELECT state FROM media_assets WHERE media_kind='Video'").fetchone()[0], 'imported')
        self.assertEqual(v._meta_get(self.db, 'plex_video_pending_paths'), [])
        self.assertTrue(Path(result['path']).is_file())
        with patch.object(v.os, 'access', return_value=False):
            with self.assertRaisesRegex(ValueError, 'root_not_accessible'):
                v.scan_library(self.db, self.cfg)

    def test_scan_bootstraps_older_import_identity_without_notifying_plex(self):
        result = v.import_video(self.db, self.cfg, 'recording', self.video_file(),
                                {'provider':'youtube','provider_id':'abcdefghijk'})
        self.db.execute("UPDATE media_assets SET details='{}' WHERE media_kind='Video'")
        with self.db: v._meta_set(self.db, 'plex_video_pending_paths', [])
        self.assertEqual(v.scan_library(self.db, self.cfg)['changes'], [])
        details = json.loads(self.db.execute("SELECT details FROM media_assets WHERE media_kind='Video'").fetchone()[0])
        self.assertEqual(details['asmarr_file']['sha256'], result['sha256'])
        self.assertEqual(v._meta_get(self.db, 'plex_video_pending_paths'), [])

    def test_scan_does_not_accept_different_bytes_as_a_restored_import(self):
        result = v.import_video(self.db, self.cfg, 'recording', self.video_file(),
                                {'provider':'youtube','provider_id':'abcdefghijk'})
        saved = Path(result['path']); saved.unlink()
        v.scan_library(self.db, self.cfg)
        saved.write_bytes(b'not the original media')
        self.assertEqual(v.scan_library(self.db, self.cfg)['changes'], [])
        self.assertEqual(self.db.execute("SELECT state FROM media_assets WHERE media_kind='Video'").fetchone()[0], 'missing')
        self.assertEqual(saved.read_bytes(), b'not the original media')

    def test_scan_without_imported_video_does_no_filesystem_work(self):
        with patch.object(v.os, 'walk') as walk:
            self.assertEqual(v.scan_library(self.db, self.cfg)['status'], 'not_needed')
        walk.assert_not_called()

    def test_failed_plex_refresh_preserves_pending_file_changes(self):
        with self.db: v._meta_set(self.db, 'plex_video_pending_paths', ['/video/deleted.mp4'])
        self.cfg['plex'] = {'url':'http://plex:32400','video':{'section_id':9}}
        response = self.plex_response('<MediaContainer/>')
        response.raise_for_status.side_effect = v.requests.HTTPError('temporary failure')
        with patch.object(v, 'plex_library_validation', return_value={'status':'healthy'}), \
             patch.object(v.requests, 'get', return_value=response):
            with self.assertRaises(v.requests.HTTPError):
                v.plex_refresh(self.db, self.cfg, {'plex_token':'secret'})
        self.assertEqual(v._meta_get(self.db, 'plex_video_pending_paths'), ['/video/deleted.mp4'])


if __name__ == '__main__': unittest.main()
