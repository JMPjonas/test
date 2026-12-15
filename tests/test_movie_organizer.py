import errno
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'themerr'))
import movie_organizer as module
from movie_organizer import MoveJournal, Organizer, guarded, plan_movies, rename_no_replace, user_fields


def item(path, identity='old', name='Alpha'):
    return {'Id': identity, 'Path': str(path), 'Name': name, 'ProductionYear': 2001,
            'ProviderIds': {'Tmdb': '123', 'Imdb': 'tt1234567'}}


class FileMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.root = self.base / 'Film'; self.root.mkdir()
        self.journal = MoveJournal(self.root, self.base / 'private/moves.jsonl')

    def tearDown(self): self.temporary.cleanup()

    def put(self, name, data=b'video-data'):
        path = self.root / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(data); return path

    def test_associated_subtitles_and_art_are_grouped_without_prefix_mixups(self):
        a = self.put('Alpha.mkv'); b = self.put('Alphabets.mp4')
        self.put('Alpha.da.srt', b'danish'); self.put('Alpha.en.forced.srt', b'english')
        self.put('Alpha-fanart.jpg', b'art'); self.put('poster.jpg', b'global')
        result = plan_movies(self.root, [item(a), item(b, 'other')])
        first = result['groups'][0]
        self.assertEqual({Path(x['source']).name for x in first['files']},
                         {'Alpha.mkv', 'Alpha.da.srt', 'Alpha.en.forced.srt', 'Alpha-fanart.jpg'})
        self.journal.move(first)
        self.assertEqual((self.root / 'Alpha/Alpha.mkv').read_bytes(), b'video-data')
        self.assertEqual((self.root / 'Alpha/Alpha.da.srt').read_bytes(), b'danish')
        self.assertTrue(b.exists()); self.assertTrue((self.root / 'poster.jpg').exists())
        nfo = ET.parse(self.root / 'Alpha/Alpha.nfo').getroot()
        self.assertEqual(nfo.find("uniqueid[@type='tmdb']").text, '123')
        self.journal.rollback()
        self.assertEqual(a.read_bytes(), b'video-data')
        self.assertTrue((self.root / 'Alpha.da.srt').exists())
        self.assertTrue((self.root / 'Alpha/Alpha.nfo').exists())

    def test_longest_video_stem_owns_sidecar(self):
        a, b = self.put('Film.mkv'), self.put('Film.1080p.mkv')
        sub = self.put('Film.1080p.da.srt')
        result = plan_movies(self.root, [item(a), item(b, 'other')])
        owner = next(g for g in result['groups'] if g['id'] == 'other')
        self.assertIn(str(sub), [x['source'] for x in owner['files']])
        self.assertEqual(len(next(g for g in result['groups'] if g['id'] == 'old')['files']), 1)

    def test_dedicated_folder_is_unchanged(self):
        p = self.put('Already/Already.mkv')
        result = plan_movies(self.root, [item(p)])
        self.assertEqual(result['dedicated'], 1); self.assertFalse(result['groups'])

    def test_conflict_and_multiple_versions_are_skipped(self):
        p = self.put('Alpha.mkv'); (self.root / 'Alpha').mkdir()
        self.assertFalse(plan_movies(self.root, [item(p)])['groups'])
        (self.root / 'Alpha').rmdir(); self.put('Alpha.mp4')
        self.assertFalse(plan_movies(self.root, [item(p)])['groups'])

    def test_symlinks_and_sibling_prefix_escape_are_rejected(self):
        outside = self.base / 'FilmExtra'; outside.mkdir(); target = outside / 'Alpha.mkv'; target.write_bytes(b'outside')
        (self.root / 'Alpha.mkv').symlink_to(target)
        self.assertFalse(plan_movies(self.root, [item(self.root / 'Alpha.mkv')])['groups'])
        with self.assertRaises(ValueError): guarded(self.root, target)

    def test_stale_plan_does_not_move(self):
        p = self.put('Alpha.mkv'); group = plan_movies(self.root, [item(p)])['groups'][0]
        p.write_bytes(b'changed')
        with self.assertRaises(ValueError): self.journal.move(group)
        self.assertTrue(p.exists()); self.assertFalse((self.root / 'Alpha').exists())

    def test_atomic_rename_never_overwrites(self):
        a, b = self.put('a.txt', b'one'), self.put('b.txt', b'two')
        with self.assertRaises(FileExistsError): rename_no_replace(a, b)
        self.assertEqual(a.read_bytes(), b'one'); self.assertEqual(b.read_bytes(), b'two')

    def test_partial_group_failure_rolls_back_already_moved_files(self):
        p = self.put('Alpha.mkv'); sub = self.put('Alpha.da.srt', b'subtitle')
        group = plan_movies(self.root, [item(p)])['groups'][0]
        calls = 0
        def fail_second(source, target):
            nonlocal calls
            calls += 1
            if calls == 2: raise OSError(errno.EIO, 'fixture failure')
            rename_no_replace(source, target)
        with patch.object(module, 'rename_no_replace', fail_second):
            with self.assertRaises(OSError): self.journal.move(group)
        self.assertTrue(p.exists()); self.assertEqual(sub.read_bytes(), b'subtitle')
        self.assertTrue((self.root / 'Alpha').is_dir())


class UserStateTests(unittest.TestCase):
    def test_deferred_job_does_not_elevate_or_execute_in_http_process(self):
        with tempfile.TemporaryDirectory() as work:
            service = Organizer(Path(work) / 'config', Path(work) / 'data', deferred=True)
            with patch.object(Organizer, 'worker') as worker:
                service.start('preview')
                worker.assert_not_called()
                request = service.directory / 'root-job.json'
                self.assertEqual(json.loads(request.read_text())['action'], 'preview')
                self.assertTrue(service.public_state()['pending_root_job'])
                with self.assertRaises(ValueError): service.start('preview')
                module.run_queued(service.config_dir, service.data_dir)
                self.assertFalse(request.exists())
                worker.assert_called_once_with('preview', '')

    def test_existing_encrypted_connection_is_reused_privately(self):
        from cryptography.fernet import Fernet
        with tempfile.TemporaryDirectory() as work:
            config, data = Path(work) / 'config', Path(work) / 'data'
            config.mkdir(); (data / 'secrets').mkdir(parents=True)
            key = Fernet.generate_key()
            (data / 'secrets/credentials.key').write_bytes(key)
            with sqlite3.connect(config / 'themerr.db') as db:
                db.execute('CREATE TABLE jellyfin_servers(id TEXT, url TEXT, enabled INTEGER)')
                db.execute('CREATE TABLE app_settings(key TEXT, value TEXT)')
                db.execute('INSERT INTO jellyfin_servers VALUES(?,?,1)', ('jellyfin:test-only-server', 'http://test-only-server:8096'))
                db.execute('INSERT INTO app_settings VALUES(?,?)', ('jellyfin_client_id', 'test-only-installation'))
                db.execute('INSERT INTO app_settings VALUES(?,?)',
                           ('plex_token_ciphertext:jellyfin:test-only-installation:jellyfin:test-only-server',
                            Fernet(key).encrypt(b'test-only-key').decode()))
            with patch.object(module.Jellyfin, 'api', return_value=[{'CollectionType': 'movies', 'ItemId': 'test-only-library', 'Locations': ['/media/test-only-library']} ]):
                client = module.Jellyfin(config, data)
            self.assertEqual(client._token, 'test-only-key')
            self.assertFalse(client.paused()); client.paused(True)
            self.assertTrue(client.paused()); client.paused(False)

    def test_filesystem_probe_cleans_up(self):
        with tempfile.TemporaryDirectory() as work:
            module.filesystem_probe(Path(work))
            self.assertEqual(list(Path(work).iterdir()), [])

    def test_restore_keeps_both_users_distinct_and_leaves_other_movies_alone(self):
        class Fake:
            def __init__(self):
                self.saved = {'u1': {'new': {'Played': False, 'PlayCount': 0, 'PlaybackPositionTicks': 0, 'IsFavorite': False}},
                              'u2': {'new': {'Played': False, 'PlayCount': 0, 'PlaybackPositionTicks': 0, 'IsFavorite': False}}}
                self.writes = []
            def items(self, user=None):
                if user: return [{'Id': k, 'UserData': v} for k, v in self.saved[user].items()]
                return [{'Id': 'new', 'Path': '/Film/Alpha/Alpha.mkv'}]
            def api(self, method, path, body=None, **query):
                if path == '/Library/Refresh': return None
                self.writes.append((query['userId'], path, body))
                self.saved[query['userId']]['new'] = body
        before = {'users': [{'Id': 'u1', 'Name': 'Admin'}, {'Id': 'u2', 'Name': 'Stue'}],
                  'userdata': {'u1': {'old': {'Played': True, 'PlayCount': 2, 'PlaybackPositionTicks': 55, 'IsFavorite': False}},
                               'u2': {'old': {'Played': False, 'PlayCount': 0, 'PlaybackPositionTicks': 0, 'IsFavorite': True}}}}
        with tempfile.TemporaryDirectory() as work:
            service = Organizer(Path(work) / 'config', Path(work) / 'data', root=Path(work) / 'Film')
            client = Fake()
            service.reconcile(client, before, [{'id': 'old', 'source_movie': '/Film/Alpha.mkv', 'target_movie': '/Film/Alpha/Alpha.mkv'}])
            self.assertEqual(client.saved['u1']['new'], before['userdata']['u1']['old'])
            self.assertEqual(client.saved['u2']['new'], before['userdata']['u2']['old'])
            self.assertEqual(len(client.writes), 2)
            self.assertEqual(service.state['verified_users'], 2)

    def test_dates_are_compared_as_instants(self):
        self.assertEqual(user_fields({'LastPlayedDate': '2026-12-01T10:00:00Z'}),
                         user_fields({'LastPlayedDate': '2026-12-01T11:00:00+01:00'}))


if __name__ == '__main__': unittest.main()
