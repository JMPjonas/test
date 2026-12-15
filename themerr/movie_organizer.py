"""One-purpose movie-folder migration with durable journals and Jellyfin user-data backups.

No arbitrary paths, shell commands, credentials in responses, or overwriting moves.
Only the already-connected Jellyfin and the configured Film root are accepted.
"""
from collections import defaultdict
from contextlib import closing
import ctypes
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request
import xml.etree.ElementTree as ET

VIDEO = {'.mkv', '.mp4', '.avi', '.m4v', '.mov', '.wmv', '.mpg', '.mpeg', '.ts', '.m2ts', '.webm', '.divx', '.flv', '.ogm', '.3gp', '.iso'}
SIDECAR = {'.srt', '.sub', '.idx', '.ass', '.ssa', '.vtt', '.sup', '.nfo', '.jpg', '.jpeg', '.png', '.webp', '.bif', '.xml', '.txt'}
USER_FIELDS = ('Played', 'PlayCount', 'PlaybackPositionTicks', 'IsFavorite', 'LastPlayedDate', 'Likes', 'Rating')


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix('.tmp')
    fd = os.open(temporary, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    if os.getuid() == 0: os.fchown(fd, 1000, 1000)
    with os.fdopen(fd, 'w') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.flush(); os.fsync(stream.fileno())
    os.replace(temporary, path)


def fingerprint(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        raise ValueError('Kun almindelige filer kan flyttes')
    digest = hashlib.blake2b(digest_size=20)
    digest.update(str(info.st_size).encode())
    with path.open('rb') as stream:
        digest.update(stream.read(65536))
        if info.st_size > 65536:
            stream.seek(max(65536, info.st_size - 65536)); digest.update(stream.read(65536))
    return {'size': info.st_size, 'mtime_ns': info.st_mtime_ns, 'sample': digest.hexdigest()}


def guarded(root, path):
    root = Path(root)
    path = Path(path)
    if root.is_symlink() or root.resolve() != root.absolute():
        raise ValueError('Filmmappens rod må ikke være et symbolsk link')
    relative = path.absolute().relative_to(root.absolute())
    current = root
    for part in relative.parts:
        if part in ('..', '.', ''):
            raise ValueError('Ugyldig sti')
        current = current / part
        if current.is_symlink():
            raise ValueError('Symbolske links springes over')
    return path


def rename_no_replace(source, destination):
    """Linux atomic renameat2: fail rather than overwrite any existing destination."""
    libc = ctypes.CDLL(None, use_errno=True)
    function = getattr(libc, 'renameat2', None)
    if function is None:
        raise RuntimeError('Filsystemet mangler understøttet flytning uden overskrivning')
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if function(-100, os.fsencode(source), -100, os.fsencode(destination), 1):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(destination))


def filesystem_probe(root):
    """Read-only mount checks; the pilot verifies real rename support.

    The user requires that nothing on the HDD be deleted, including test files
    and empty directories, so this check creates no disposable media data.
    """
    root = guarded(root, root)
    if not os.access(root, os.W_OK) or os.statvfs(root).f_flag & os.ST_RDONLY:
        raise PermissionError('Filmmappen kan ikke skrives med appens aktuelle rettigheder')


def plan_movies(root, items):
    """Plan known movies from mixed folders; leave existing dedicated folders alone."""
    root = Path(root).absolute()
    if not root.is_dir():
        raise ValueError('Filmmappen er ikke monteret')
    by_parent = defaultdict(list)
    skipped = []
    for item in items:
        try:
            path = guarded(root, item.get('Path', ''))
            if path.suffix.lower() not in VIDEO or not path.is_file():
                continue
            versions = {m.get('Path') for m in item.get('MediaSources', []) if m.get('Path')}
            if len(versions) > 1:
                skipped.append({'title': item.get('Name'), 'path': str(path), 'reason': 'Flere medieversioner skal gennemgås samlet'})
                continue
            by_parent[path.parent].append((path, item))
        except (ValueError, OSError):
            skipped.append({'title': item.get('Name'), 'reason': 'Sti udenfor filmmappen eller symbolsk link'})
    groups = []
    dedicated = 0
    for parent, entries in sorted(by_parent.items(), key=lambda pair: str(pair[0])):
        videos = [p for p in parent.iterdir() if p.suffix.lower() in VIDEO and p.is_file()]
        if parent != root and len(videos) == 1 and len(entries) == 1:
            dedicated += 1
            continue
        reserved = {p.name.casefold() for p in parent.iterdir()}
        stems = [p.stem.casefold() for p in videos]
        for path, item in sorted(entries, key=lambda pair: pair[0].name.casefold()):
            stem = path.stem
            if re.search(r'(?i)[ ._-](?:cd|disc|disk|part|pt)[ ._-]*[0-9]+$', stem):
                skipped.append({'title': item.get('Name'), 'path': str(path), 'reason': 'Film opdelt i flere dele kræver samlet kontrol'})
                continue
            if not stem or stem.endswith(('.', ' ')) or stems.count(stem.casefold()) != 1:
                skipped.append({'title': item.get('Name'), 'path': str(path), 'reason': 'Flere versioner eller tvetydigt mappenavn'})
                continue
            folder = guarded(root, parent / stem)
            if folder.name.casefold() in reserved:
                skipped.append({'title': item.get('Name'), 'path': str(path), 'reason': 'Målmappe findes allerede'})
                continue
            reserved.add(folder.name.casefold())
            associated = []
            for other in parent.iterdir():
                if other == path or other.suffix.lower() not in SIDECAR or not other.is_file() or other.is_symlink():
                    continue
                name = other.name.casefold()
                matching = [candidate for candidate in stems if name.startswith(candidate) and
                            len(name) > len(candidate) and name[len(candidate)] in '.-_ ']
                if matching and max(matching, key=len) == stem.casefold():
                    associated.append(other)
            files = [path, *sorted(associated)]
            groups.append({'id': item['Id'], 'title': item.get('Name', stem), 'item': item,
                           'folder': str(folder), 'source_movie': str(path),
                           'target_movie': str(folder / path.name),
                           'files': [{'source': str(p), 'target': str(folder / p.name), **fingerprint(p)} for p in files]})
    return {'root': str(root), 'groups': groups, 'dedicated': dedicated, 'skipped': skipped,
            'video_count': len(groups), 'file_count': sum(len(g['files']) for g in groups),
            'bytes': sum(f['size'] for g in groups for f in g['files'])}


def movie_nfo(item):
    root = ET.Element('movie')
    for source, target in (('Name', 'title'), ('OriginalTitle', 'originaltitle'), ('SortName', 'sorttitle'),
                           ('ProductionYear', 'year'), ('Overview', 'plot'), ('OfficialRating', 'mpaa')):
        if item.get(source) is not None:
            ET.SubElement(root, target).text = str(item[source])
    for genre in item.get('Genres', []):
        ET.SubElement(root, 'genre').text = str(genre)
    for provider, value in item.get('ProviderIds', {}).items():
        if provider.lower() in ('tmdb', 'imdb', 'tvdb') and value:
            ET.SubElement(root, 'uniqueid', {'type': provider.lower(), 'default': 'true' if provider.lower() == 'tmdb' else 'false'}).text = str(value)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


class MoveJournal:
    def __init__(self, root, path):
        self.root, self.path = Path(root), Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.getuid() == 0: os.chown(self.path.parent, 1000, 1000)

    def log(self, event):
        fd = os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        if os.getuid() == 0: os.fchown(fd, 1000, 1000)
        with os.fdopen(fd, 'a') as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + '\n'); stream.flush(); os.fsync(stream.fileno())

    def move(self, group):
        folder = guarded(self.root, group['folder'])
        if folder.exists():
            raise FileExistsError('Målmappen findes allerede: ' + str(folder))
        for entry in group['files']:
            source = guarded(self.root, entry['source'])
            if fingerprint(source) != {key: entry[key] for key in ('size', 'mtime_ns', 'sample')}:
                raise ValueError('Filen er ændret siden flyttelisten: ' + source.name)
        self.log({'event': 'mkdir_intent', 'path': str(folder)})
        folder.mkdir()
        self.log({'event': 'mkdir', 'path': str(folder)})
        done = []
        try:
            for entry in group['files']:
                source, target = guarded(self.root, entry['source']), guarded(self.root, entry['target'])
                self.log({'event': 'move_intent', **entry})
                rename_no_replace(source, target)
                done.append(entry)
                if fingerprint(target) != {key: entry[key] for key in ('size', 'mtime_ns', 'sample')}:
                    raise ValueError('Kontrolaftryk ændret efter flytning: ' + target.name)
                self.log({'event': 'moved', **entry})
            nfo = Path(group['target_movie']).with_suffix('.nfo')
            if not nfo.exists():
                data = movie_nfo(group['item'])
                self.log({'event': 'nfo_intent', 'path': str(nfo), 'data': data.decode()})
                with nfo.open('xb') as stream:
                    stream.write(data); stream.flush(); os.fsync(stream.fileno())
                self.log({'event': 'nfo', 'path': str(nfo), 'data': data.decode()})
            return len(done)
        except Exception:
            for entry in reversed(done):
                rename_no_replace(entry['target'], entry['source'])
                self.log({'event': 'rolled_back', **entry})
            # Preserve even empty directories: no deletion on the media disk.
            raise

    def rollback(self):
        records = [json.loads(line) for line in self.path.read_text().splitlines()]
        moves = {}
        for record in records:
            if record['event'] in ('move_intent', 'moved'):
                moves[(record['source'], record['target'])] = record
            elif record['event'] == 'rolled_back':
                moves.pop((record['source'], record['target']), None)
        for record in moves.values():
            source, target = guarded(self.root, record['source']), guarded(self.root, record['target'])
            if source.exists() and not target.exists():
                continue
            if source.exists() or not target.exists() or fingerprint(target) != {key: record[key] for key in ('size', 'mtime_ns', 'sample')}:
                raise ValueError('Tilbagerulning kræver kontrol: ' + target.name)
        # Generated NFO files and empty folders are also retained on rollback.
        for record in reversed(list(moves.values())):
            source, target = guarded(self.root, record['source']), guarded(self.root, record['target'])
            if source.exists() and not target.exists(): continue
            rename_no_replace(target, source)
            self.log({'event': 'rolled_back', **{k: v for k, v in record.items() if k != 'event'}})


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        raise ValueError('Jellyfin-omdirigering afvist')


class Jellyfin:
    def __init__(self, config_dir, data_dir):
        from cryptography.fernet import Fernet
        self.database = Path(config_dir) / 'themerr.db'
        with closing(sqlite3.connect(f'file:{self.database}?mode=ro', uri=True)) as connection:
            servers = connection.execute('SELECT id, url FROM jellyfin_servers').fetchall()
            identity = connection.execute('SELECT value FROM app_settings WHERE key=?', ('jellyfin_client_id',)).fetchone()
            if len(servers) != 1 or not identity:
                raise ValueError('Der skal være præcis én gemt Jellyfin-forbindelse')
            self.server_id, self.server_url = servers[0]
            slot = 'plex_token_ciphertext:jellyfin:' + identity[0] + ':' + self.server_id
            encrypted = connection.execute('SELECT value FROM app_settings WHERE key=?', (slot,)).fetchone()
            if not encrypted:
                raise ValueError('Jellyfins gemte forbindelse mangler')
        key = (Path(data_dir) / 'secrets/credentials.key').read_bytes().strip()
        self._token = Fernet(key).decrypt(encrypted[0].encode()).decode()
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        libraries = self.api('GET', '/Library/VirtualFolders')
        movies = [x for x in libraries if x.get('CollectionType') == 'movies']
        if len(movies) != 1 or len(movies[0].get('Locations', [])) != 1:
            raise ValueError('Der skal være ét filmbibliotek med én rodmappe')
        self.library_id = movies[0]['ItemId'].replace('-', '')
        self.root = Path(movies[0]['Locations'][0])
        if not self.root.is_absolute() or not self.root.is_relative_to('/media') or self.root == Path('/media'):
            raise ValueError('Filmbibliotekets rod skal ligge i Home Assistants medielager')

    def api(self, method, path, body=None, **query):
        if not path.startswith('/') or path.startswith('//'):
            raise ValueError('Ugyldig API-sti')
        address = self.server_url.rstrip('/') + path + ('?' + urlencode(query) if query else '')
        headers = {'Authorization': 'MediaBrowser Token="' + self._token + '"',
                   'Accept': 'application/json; profile="PascalCase"'}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        request = Request(address, json.dumps(body).encode() if body is not None else None, headers, method=method)
        try:
            with self.opener.open(request, timeout=90) as response:
                data = response.read(32 * 1024 * 1024)
                return json.loads(data) if data else None
        except HTTPError as error:
            raise RuntimeError(f'Jellyfin svarede HTTP {error.code} ved {method} {path}') from None

    def items(self, user=None):
        query = dict(parentId=self.library_id, recursive='true', includeItemTypes='Movie',
                     fields='Path,MediaSources,ProviderIds,Overview,Genres,OriginalTitle,SortName',
                     enableImages='false', enableUserData='true', limit=1000)
        if user: query['userId'] = user
        data = self.api('GET', '/Items', **query)
        if data.get('TotalRecordCount', 0) > 1000:
            raise ValueError('Biblioteket er større end migrationsgrænsen')
        return data['Items']

    def snapshot(self):
        info = self.api('GET', '/System/Info')
        if info.get('Id', '').replace('-', '') != self.server_id.split(':')[-1]:
            raise ValueError('Forkert Jellyfin-server')
        users = self.api('GET', '/Users')
        return {'created': datetime.now(timezone.utc).isoformat(), 'info': info,
                'items': self.items(), 'users': [{'Id': u['Id'], 'Name': u['Name']} for u in users],
                'userdata': {u['Id']: {i['Id']: i.get('UserData', {}) for i in self.items(u['Id'])} for u in users},
                'libraries': self.api('GET', '/Library/VirtualFolders')}

    def check_user_api(self, snapshot):
        # A broken Swagger generator must not be mistaken for an unusable API.
        # Exercise the documented update with the existing unchanged values, then
        # verify every user's record, before any existing media file is moved.
        if not snapshot['items']:
            raise ValueError('Filmbiblioteket er tomt')
        identity = snapshot['items'][0]['Id']
        for user in snapshot['users']:
            wanted = user_fields(snapshot['userdata'][user['Id']][identity])
            self.api('POST', '/UserItems/' + identity + '/UserData', wanted, userId=user['Id'])
        for user in snapshot['users']:
            actual = next(x for x in self.items(user['Id']) if x['Id'] == identity)
            if user_fields(actual.get('UserData', {})) != user_fields(snapshot['userdata'][user['Id']][identity]):
                raise ValueError('Brugerstatus-API bevarede ikke de eksisterende værdier for ' + user['Name'])

    def paused(self, value=None):
        with closing(sqlite3.connect(self.database, timeout=30)) as connection:
            previous = bool(connection.execute('SELECT enabled FROM jellyfin_servers WHERE id=?', (self.server_id,)).fetchone()[0])
            if value is not None:
                connection.execute('UPDATE jellyfin_servers SET enabled=? WHERE id=?', (int(not value), self.server_id)); connection.commit()
            return not previous

    def watch(self, enabled=None):
        libraries = self.api('GET', '/Library/VirtualFolders')
        library = next(x for x in libraries if x['ItemId'].replace('-', '') == self.library_id)
        options = library['LibraryOptions']
        previous = options.get('EnableRealtimeMonitor', False)
        if enabled is not None:
            options['EnableRealtimeMonitor'] = enabled
            self.api('POST', '/Library/VirtualFolders/LibraryOptions', {'Id': self.library_id, 'LibraryOptions': options})
        return previous

    def idle(self):
        return not any(x.get('NowPlayingItem') for x in self.api('GET', '/Sessions'))


def user_fields(value):
    result = {key: value[key] for key in USER_FIELDS if key in value and value[key] is not None}
    if result.get('LastPlayedDate'):
        result['LastPlayedDate'] = datetime.fromisoformat(result['LastPlayedDate'].replace('Z', '+00:00')).astimezone(timezone.utc).isoformat()
    return result


class Organizer:
    def __init__(self, config_dir, data_dir, root=None, client_factory=Jellyfin, deferred=False):
        self.config_dir, self.data_dir = Path(config_dir), Path(data_dir)
        self.root = Path(root) if root is not None else None
        self.directory = self.data_dir / 'movie-organization'
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.getuid() == 0: os.chown(self.directory, 1000, 1000)
        self.state_path = self.directory / 'status.json'
        self.plan_path = self.directory / 'plan.json'
        self.client_factory = client_factory
        self.deferred = deferred
        self.lock = threading.Lock()
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {'phase': 'Ikke startet'}

    def update(self, **values):
        self.state.update(values); atomic_json(self.state_path, self.state)

    def start(self, action, digest=''):
        self.public_state()
        if action not in ('preview', 'pilot', 'apply', 'reconcile', 'rollback'):
            raise ValueError('Ukendt handling')
        if action == 'preview' and self.state.get('error') and self.state.get('completed'):
            raise ValueError('Tidligere flytning skal kontrolleres før en ny flytteliste')
        if self.state.get('running') or self.state.get('pending_root_job'):
            raise ValueError('En opgave kører eller afventer appgenstart')
        if self.deferred:
            request = {'action': action, 'digest': digest, 'created': time.time()}
            path = self.directory / 'root-job.json'
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, 'w') as stream:
                json.dump(request, stream); stream.flush(); os.fsync(stream.fileno())
            self.update(phase='Afventer genstart af Themerr-appen', pending_root_job=True, action=action, error=None)
            return
        if not self.lock.acquire(blocking=False):
            raise ValueError('En opgave kører allerede')
        self.update(running=True, action=action, error=None)
        threading.Thread(target=self.worker, args=(action, digest), daemon=True).start()

    def worker(self, action, digest):
        try:
            client = self.client_factory(self.config_dir, self.data_dir)
            if self.root is None:
                self.root = client.root
            elif getattr(client, 'root', self.root) != self.root:
                raise ValueError('Filmbibliotekets rod er ændret')
            if action == 'preview':
                self.update(phase='Gemmer metadata og brugerstatus')
                snapshot = client.snapshot()
                snapshot_path = self.directory / ('snapshot-' + str(time.time_ns()) + '.json')
                atomic_json(snapshot_path, snapshot)
                # Read-only diagnostics stay in private app state, never source code.
                self.update(root=str(self.root), worker_uid=os.getuid(), root_exists=self.root.exists(),
                            root_is_directory=self.root.is_dir(),
                            available_media=[p.name for p in Path('/media').iterdir()] if Path('/media').is_dir() else [])
                filesystem_probe(self.root)
                self.update(phase='Undersøger film og tilhørende filer')
                plan = plan_movies(self.root, snapshot['items'])
                plan['snapshot'] = str(snapshot_path)
                plan['digest'] = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
                atomic_json(self.plan_path, plan)
                self.update(phase='Flytteliste klar', count=plan['video_count'], files=plan['file_count'], dedicated=plan['dedicated'],
                            skipped=len(plan['skipped']), digest=plan['digest'], completed=[], pilot_verified=False)
            else:
                plan = json.loads(self.plan_path.read_text())
                if not digest or digest != plan['digest']:
                    raise ValueError('Flyttelisten skal kontrolleres igen')
                if action == 'apply' and not self.state.get('pilot_verified'):
                    raise ValueError('En prøveflytning skal være kontrolleret først')
                completed = self.state.get('completed', [])
                groups = [g for g in plan['groups'] if g['id'] not in completed]
                if action == 'pilot': groups = groups[:1]
                if action == 'rollback':
                    if not client.idle(): raise ValueError('Jellyfin afspiller noget')
                    old_watch, old_paused = client.watch(), client.paused()
                    try:
                        client.paused(True); client.watch(False)
                        MoveJournal(self.root, self.directory / 'moves.jsonl').rollback()
                        original = json.loads(Path(plan['snapshot']).read_text())
                        reverse = [{**g, 'source_movie': g['target_movie'], 'target_movie': g['source_movie']} for g in plan['groups'] if g['id'] in completed]
                        self.reconcile(client, original, reverse)
                        self.update(completed=[], pilot_verified=False)
                    finally:
                        client.watch(old_watch); client.paused(old_paused)
                elif action == 'reconcile':
                    moved = [g for g in self.state['batch_groups'] if g['id'] in completed]
                    if not moved:
                        raise ValueError('Ingen flyttede film at kontrollere')
                    self.reconcile(client, json.loads(Path(self.state['backup']).read_text()), moved)
                    if self.state.get('pending_restore'):
                        client.watch(self.state['old_watch']); client.paused(self.state['old_paused'])
                        self.update(pending_restore=False)
                elif groups:
                    if not client.idle():
                        raise ValueError('Der afspilles noget i Jellyfin. Flytningen er ikke startet')
                    before = client.snapshot()
                    backup = self.directory / ('before-move-' + str(time.time_ns()) + '.json')
                    atomic_json(backup, before)
                    self.update(phase='Afprøver lagring af uændret brugerstatus før flytning')
                    client.check_user_api(before)
                    old_watch, old_paused = client.watch(), client.paused()
                    self.update(backup=str(backup), batch_groups=groups, old_watch=old_watch, old_paused=old_paused,
                                phase='Sætter filovervågning og temabehandling på pause', pending_restore=True)
                    try:
                        client.paused(True); client.watch(False)
                        journal = MoveJournal(self.root, self.directory / 'moves.jsonl')
                        for index, group in enumerate(groups, 1):
                            if not client.idle():
                                raise ValueError('Afspilning startet. Flytning pauset')
                            current = next((x for x in before['items'] if x['Id'] == group['id']), None)
                            if not current or current.get('Path') != group['source_movie']:
                                raise ValueError('Jellyfins filsti er ændret siden flyttelisten')
                            group['item'] = current
                            self.update(phase='Flytter: ' + group['title'], progress=index, total=len(groups))
                            journal.move(group)
                            completed.append(group['id'])
                            self.update(completed=completed)
                        self.reconcile(client, before, groups)
                        if action == 'pilot': self.update(pilot_verified=True)
                    finally:
                        client.watch(old_watch); client.paused(old_paused)
                        self.update(pending_restore=False)
                self.update(phase='Prøveflytning kontrolleret' if action == 'pilot' else
                            'Tilbagerulning kontrolleret' if action == 'rollback' else 'Flytning og brugerstatus kontrolleret')
        except Exception as error:
            self.update(phase='Stoppet til kontrol', error=str(error))
        finally:
            self.update(running=False)
            self.lock.release()

    def reconcile(self, client, before, groups):
        self.update(phase='Scanner de nye filstier i Jellyfin')
        client.api('POST', '/Library/Refresh')
        deadline = time.monotonic() + 900
        expected = {g['target_movie'] for g in groups}
        old_paths = {g['source_movie'] for g in groups}
        while time.monotonic() < deadline:
            current = client.items()
            by_path = defaultdict(list)
            for item in current:
                for path in {item.get('Path'), *(m.get('Path') for m in item.get('MediaSources', []))} - {None}:
                    by_path[path].append(item)
            if expected.issubset(by_path) and not old_paths.intersection(by_path):
                break
            self.update(phase='Afventer Jellyfins scanning', matched=len(expected.intersection(by_path)), total=len(expected))
            time.sleep(10)
        else:
            raise ValueError('Jellyfin har ikke registreret alle nye filstier. Brugerstatus-backup er bevaret')
        mapping = {}
        for group in groups:
            found = by_path[group['target_movie']]
            if len(found) != 1:
                raise ValueError('Tvetydig identifikation efter flytning')
            mapping[group['id']] = found[0]['Id']
        self.update(phase='Kontrollerer og gendanner brugerstatus', matched=len(mapping))
        changes = 0
        for user in before['users']:
            actual = {i['Id']: i.get('UserData', {}) for i in client.items(user['Id'])}
            for old_id, new_id in mapping.items():
                wanted = user_fields(before['userdata'][user['Id']].get(old_id, {}))
                if wanted != user_fields(actual.get(new_id, {})):
                    client.api('POST', '/UserItems/' + new_id + '/UserData', wanted, userId=user['Id'])
                    changes += 1
            verified = {i['Id']: i.get('UserData', {}) for i in client.items(user['Id'])}
            for old_id, new_id in mapping.items():
                wanted = user_fields(before['userdata'][user['Id']].get(old_id, {}))
                if wanted != user_fields(verified.get(new_id, {})):
                    raise ValueError('Brugerstatus kunne ikke bekræftes for ' + user['Name'])
        atomic_json(self.directory / ('verified-' + str(time.time_ns()) + '.json'), {'mapping': mapping, 'users': before['users'], 'restored_records': changes})
        self.update(verified=len(mapping), restored_records=changes, verified_users=len(before['users']))

    def public_state(self):
        if self.deferred and self.state_path.exists():
            self.state = json.loads(self.state_path.read_text())
            if self.state.get('running') and self.state.get('worker_pid'):
                try: os.kill(self.state['worker_pid'], 0)
                except ProcessLookupError:
                    self.update(running=False, phase='Flytteprocessen er afsluttet — kontrollér journal', error='Afbrudt job')
                except PermissionError: pass
        result = dict(self.state)
        result.pop('batch_groups', None)
        return result

    def public_plan(self):
        if not self.plan_path.exists(): return None
        plan = json.loads(self.plan_path.read_text())
        return {'root': plan['root'], 'count': plan['video_count'], 'files': plan['file_count'],
                'dedicated': plan['dedicated'], 'digest': plan['digest'], 'skipped': plan['skipped'],
                'groups': [{'title': g['title'], 'from': g['source_movie'], 'to': g['target_movie'],
                            'files': [f['source'] for f in g['files']]} for g in plan['groups']]}


def run_queued(config_dir, data_dir):
    """One fixed-purpose job; no listener, shell, arbitrary operation or host access."""
    directory = Path(data_dir) / 'movie-organization'
    request_path = directory / 'root-job.json'
    info = request_path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 1000 or info.st_size > 16384:
        raise ValueError('Ugyldig flyttebestilling')
    request = json.loads(request_path.read_text())
    if request.get('action') not in ('preview', 'pilot', 'apply', 'reconcile', 'rollback') or not 0 <= time.time() - request.get('created', 0) <= 900:
        raise ValueError('Ugyldig eller udløbet flyttebestilling')
    os.replace(request_path, directory / ('job-' + str(time.time_ns()) + '.json'))
    organizer = Organizer(config_dir, data_dir)
    def expired(signum, frame):
        raise TimeoutError('Flyttejobbets tidsgrænse er nået; journal og filer er bevaret')
    signal.signal(signal.SIGALRM, expired)
    signal.alarm(1800)
    organizer.lock.acquire()
    organizer.update(running=True, pending_root_job=False, worker_pid=os.getpid(), error=None)
    try:
        organizer.worker(request['action'], request.get('digest', ''))
    finally:
        signal.alarm(0)


if __name__ == '__main__':
    if len(sys.argv) != 4 or sys.argv[1] != '--run-queued':
        raise SystemExit('Only a queued Home Assistant administrator job is supported')
    run_queued(sys.argv[2], sys.argv[3])
