"""Focused tests for yt-dlp diagnostics, pacing and source-wide cooldowns."""
import contextlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import youtube_source as y
import bridge


class YouTubeRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / 'state.db'
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            db.execute('CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
        self.cfg = {'state_db': str(self.db_path),
                    'youtube_lock_file': str(Path(self.temp.name) / 'youtube.lock'),
                    'youtube_binary': '/usr/bin/false',
                    'youtube_minimum_interval_seconds': 10}

    def tearDown(self):
        self.temp.cleanup()

    def test_error_precedence_matches_upstream_meaning(self):
        self.assertEqual(y.metadata_failure("This content isn't available, try again later"),
                         'youtube_rate_limited')
        self.assertEqual(y.metadata_failure("Sign in to confirm you're not a bot"),
                         'youtube_bot_check')
        self.assertEqual(y.metadata_failure('ERROR: HTTP Error 403: Forbidden'),
                         'youtube_http_403')
        self.assertEqual(y.metadata_failure('ERROR: PO Token is required'),
                         'youtube_po_token_required')
        self.assertEqual(y.metadata_failure('WARNING: PO Token provider loaded'),
                         'youtube_metadata_failed')
        self.assertEqual(y.metadata_failure('WARNING: JavaScript runtime is available\nERROR: unexpected failure'),
                         'youtube_metadata_failed')
        self.assertEqual(y.metadata_failure('WARNING: JavaScript runtime missing\nERROR: HTTP Error 403: Forbidden'),
                         'youtube_http_403')
        self.assertEqual(y.metadata_failure('ERROR: JavaScript runtime not found'),
                         'youtube_challenge_runtime_failed')
        self.assertEqual(y.metadata_failure('WARNING: n challenge solving failed: Some formats may be missing\nERROR: Requested format is not available'),
                         'youtube_challenge_runtime_failed')
        self.assertEqual(y.metadata_failure('WARNING: n challenge solving failed\nERROR: HTTP Error 403: Forbidden'),
                         'youtube_http_403')

    def test_command_uses_only_asmarr_packaged_plugin_directory(self):
        command = y.command({'youtube_binary': '/opt/asmarr/toolchain/yt-dlp',
                             'youtube_deno': '/opt/asmarr/toolchain/deno',
                             'youtube_player_client': 'mweb',
                             'youtube_pot_provider_base_url': 'http://127.0.0.1:4417'})
        self.assertEqual(command[:5], ['/opt/asmarr/toolchain/yt-dlp', '--ignore-config',
                                       '--no-plugin-dirs', '--plugin-dirs',
                                       '/opt/asmarr/toolchain/yt-dlp-plugins'])
        self.assertIn('youtube:player_client=mweb', command)
        self.assertIn('youtubepot-bgutilhttp:base_url=http://127.0.0.1:4417', command)
        self.assertEqual(command[command.index('--sleep-requests') + 1], '1')

    def test_bridge_keeps_configured_youtube_client(self):
        config = Path(self.temp.name)
        (config / 'sources.yaml').write_text('youtube_binary: /usr/local/bin/yt-dlp\n'
                                             'youtube_deno: /usr/local/bin/deno\n')
        (config / 'source-secrets.json').write_text('{}')
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            with patch.object(bridge, 'CONFIG', config), patch.object(bridge, 'STATE', config), \
                    patch.object(bridge, 'DB', self.db_path), patch.object(bridge, 'integrations', return_value={}):
                cfg, _ = bridge.configuration(db)
        self.assertEqual(cfg['youtube_binary'], '/usr/local/bin/yt-dlp')
        self.assertNotIn('youtube_player_client', cfg)
        self.assertNotIn('youtube_pot_provider_base_url', cfg)
        self.assertNotIn('youtube:player_client=', ' '.join(y.command(cfg)))

    def test_command_uses_private_cookie_jar_when_configured(self):
        command = y.command({'youtube_cookies_file': '/var/lib/asmarr/youtube-cookies.txt'})
        self.assertEqual(command[command.index('--cookies') + 1],
                         '/var/lib/asmarr/youtube-cookies.txt')

    @patch.object(y.subprocess, 'run')
    def test_failure_records_only_allowlisted_diagnostic_fields(self, run):
        run.return_value = Mock(returncode=1, stdout='', stderr='ERROR: connection refused https://secret.invalid/?token=secret')
        with self.assertRaisesRegex(y.YouTubeError, 'youtube_network_error'):
            y.run(['--dump-single-json', 'https://example.invalid'], self.cfg)
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            raw = db.execute('SELECT value FROM meta WHERE key=?', (y.DIAGNOSTIC_KEY,)).fetchone()[0]
        diagnostic = json.loads(raw)
        self.assertEqual(diagnostic['stage'], 'metadata')
        self.assertEqual(diagnostic['reason'], 'youtube_network_error')
        self.assertEqual(set(diagnostic), {'stage', 'reason', 'exitCode', 'client', 'timestamp'})
        self.assertNotIn('secret', raw)

    @patch.object(y.subprocess, 'run')
    def test_unknown_transfer_failure_is_not_called_metadata_failure(self, run):
        run.return_value = Mock(returncode=1, stdout='', stderr='unrecognized error')
        with self.assertRaisesRegex(y.YouTubeError, 'youtube_transfer_failed'):
            y.run(['--load-info-json', '/tmp/source.json'], self.cfg)

    @patch.object(y.subprocess, 'run')
    def test_unknown_metadata_failure_pauses_the_backlog(self, run):
        run.return_value = Mock(returncode=1, stdout='', stderr='unrecognized failure')
        with self.assertRaisesRegex(y.YouTubeError, 'youtube_metadata_failed'):
            y.run(['--dump-single-json', 'https://example.invalid'], self.cfg)
        with self.assertRaisesRegex(y.YouTubeError, 'youtube_paused_source'):
            y.run(['--dump-single-json', 'https://example.invalid'], self.cfg)
        self.assertEqual(run.call_count, 1)

    @patch.object(y.subprocess, 'run')
    def test_failed_challenge_with_missing_formats_pauses_the_backlog(self, run):
        run.return_value = Mock(returncode=1, stdout='', stderr=(
            'WARNING: n challenge solving failed: Some formats may be missing\n'
            'ERROR: Requested format is not available'))
        with self.assertRaisesRegex(y.YouTubeError, 'youtube_challenge_runtime_failed'):
            y.run(['--dump-single-json', 'https://example.invalid'], self.cfg)
        with self.assertRaisesRegex(y.YouTubeError, 'youtube_paused_source'):
            y.run(['--dump-single-json', 'https://example.invalid'], self.cfg)
        self.assertEqual(run.call_count, 1)

    @patch.object(y.subprocess, 'run')
    def test_sd_only_quality_failure_pauses_without_a_second_request(self, run):
        y.pause_quality_failure(self.cfg)
        with self.assertRaisesRegex(y.YouTubeError, 'youtube_paused_source'):
            y.run(['--dump-single-json', 'https://example.invalid'], self.cfg)
        run.assert_not_called()
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            diagnostic=json.loads(db.execute('SELECT value FROM meta WHERE key=?',
                                             (y.DIAGNOSTIC_KEY,)).fetchone()[0])
        self.assertEqual(diagnostic['reason'], 'youtube_hd_formats_unavailable')

    def test_low_bitrate_audio_is_rejected_and_pauses_source(self):
        work = Path(self.temp.name)
        output = work / 'audio.m4a'
        output.write_bytes(b'audio fixture')
        with patch.object(y, 'run', return_value=Mock(stdout=str(output))) as download, \
                patch.object(y.subprocess, 'run', return_value=Mock(stdout='{"streams":[{"bit_rate":"96000"}]}')):
            with self.assertRaisesRegex(y.YouTubeError, 'youtube_audio_bitrate_unavailable'):
                y.download({'id': 'example'}, work, self.cfg)
        download.assert_called_once()
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            state = json.loads(db.execute('SELECT value FROM meta WHERE key=?', (y.COOLDOWN_KEY,)).fetchone()[0])
        self.assertEqual(state['reason'], 'youtube_audio_bitrate_unavailable')
        self.assertGreater(state['blockedUntil'], 0)

    def test_expected_bitrate_audio_is_accepted(self):
        work = Path(self.temp.name)
        output = work / 'audio.m4a'
        output.write_bytes(b'audio fixture')
        with patch.object(y, 'run', return_value=Mock(stdout=str(output))), \
                patch.object(y.subprocess, 'run', return_value=Mock(stdout='{"streams":[{"bit_rate":"127999"}]}')):
            self.assertEqual(y.download({'id': 'example'}, work, self.cfg), output)

    @patch.object(y.subprocess, 'run')
    def test_missing_state_database_fails_closed(self, run):
        with self.assertRaisesRegex(y.YouTubeError, 'youtube_request_state_unavailable'):
            y.run(['--dump-single-json', 'https://example.invalid'],
                  dict(self.cfg, state_db=str(self.db_path) + '.missing'))
        run.assert_not_called()

    @patch.object(y.subprocess, 'run')
    def test_bot_check_starts_persistent_cooldown_without_repeating_requests(self, run):
        run.return_value = Mock(returncode=1, stdout='',
                                stderr="Sign in to confirm you're not a bot")
        with self.assertRaisesRegex(y.YouTubeError, 'youtube_bot_check'):
            y.run(['--dump-single-json', 'https://example.invalid/video'], self.cfg)
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            state = db.execute('SELECT value FROM meta WHERE key=?', (y.COOLDOWN_KEY,)).fetchone()[0]
        self.assertIn('youtube_bot_check', state)
        with self.assertRaisesRegex(y.YouTubeError, 'youtube_paused_source'):
            y.run(['--dump-single-json', 'https://example.invalid/video'], self.cfg)
        self.assertEqual(run.call_count, 1)

    @patch.object(y.subprocess, 'run')
    def test_successful_probe_clears_an_expired_cooldown(self, run):
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            db.execute('INSERT INTO meta VALUES(?,?)',
                       (y.COOLDOWN_KEY, '{"blockedUntil":0,"failures":2,"lastAttempt":0,"reason":"youtube_bot_check"}'))
        run.return_value = Mock(returncode=0, stdout='{}', stderr='WARNING: PO Token provider loaded')
        y.run(['--dump-single-json', 'https://example.invalid/video'], self.cfg)
        with contextlib.closing(sqlite3.connect(self.db_path)) as db:
            state = db.execute('SELECT value FROM meta WHERE key=?', (y.COOLDOWN_KEY,)).fetchone()[0]
        self.assertIn('"failures": 0', state)


if __name__ == '__main__':
    unittest.main(verbosity=2)
