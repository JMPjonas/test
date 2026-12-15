"""Home Assistant lifecycle adapter; never print setup tokens or encryption keys."""
import base64
import configparser
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import urllib.request

from ingress import make_server

SETUP_URL = re.compile(r'https?://(?:127\.0\.0\.1|localhost)(?::\d+)?/setup\?token=([A-Za-z0-9._~-]+)')


def prepare(config_dir: Path, data_dir: Path):
    """Keep the encryption key separate from the user-visible app configuration."""
    config_dir.mkdir(parents=True, exist_ok=True)
    secret_dir = data_dir / 'secrets'
    secret_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(secret_dir, 0o700)
    key_path = secret_dir / 'credentials.key'
    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if key_path.is_symlink() or not key_path.is_file():
            raise RuntimeError('Invalid persistent credential-key path')
    else:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(base64.urlsafe_b64encode(os.urandom(32)) + b'\n')
    os.chmod(key_path, 0o600)
    path = config_dir / 'config.ini'
    if not path.exists():
        # ConfigObj's INI format accepts these ordinary, non-secret defaults.
        defaults = configparser.ConfigParser(interpolation=None)
        defaults.optionxform = str
        defaults.read_dict({
            'General': {'LAUNCH_BROWSER': 'False', 'SYSTEM_TRAY': 'False'},
            'Network': {'SSL': 'True', 'HTTP_HOST': '0.0.0.0', 'HTTP_PORT': '9494', 'MCP_HTTP': 'False'},
            'Jellyfin': {'BOOL_MOVIE_SUPPORT': 'True', 'BOOL_SERIES_SUPPORT': 'True',
                         'BOOL_COLLECTION_SUPPORT': 'True', 'BOOL_OVERWRITE_USER_THEMES': 'False',
                         'BOOL_BACKUP_USER_THEMES': 'True', 'WAIT_FOR_IDLE': 'True'},
            'Themerr': {'INT_UPDATE_THEMES_INTERVAL': '1440', 'BOOL_SCAN_ON_BOOT': 'False'},
            'Logging': {'DEBUG_LOGGING': 'False'},
        })
        with path.open('w') as stream:
            defaults.write(stream)
        os.chmod(path, 0o600)
    return key_path, secret_dir / 'setup-token'


def copy_logs(stream, token_path: Path):
    for line in stream:
        match = SETUP_URL.search(line)
        if match:
            temporary = token_path.with_suffix('.tmp')
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w') as output:
                output.write(match.group(1))
            os.replace(temporary, token_path)
            line = SETUP_URL.sub('[Open Themerr in Home Assistant to complete setup]', line)
        print(line, end='', flush=True)


def main():
    if '--healthcheck' in sys.argv:
        with urllib.request.urlopen('http://127.0.0.1:8099/healthz', timeout=4) as response:
            return 0 if response.status == 200 else 1
    config_dir = Path(os.environ.get('HA_THEMERR_CONFIG_DIR', '/config'))
    data_dir = Path(os.environ.get('HA_THEMERR_DATA_DIR', '/data'))
    key_path, token_path = prepare(config_dir, data_dir)
    if os.getuid() == 0:
        # Only the app's two private storage locations are owned by this process.
        for directory in (config_dir, data_dir, key_path.parent):
            os.chown(directory, 1000, 1000)
        for path in (key_path, config_dir / 'config.ini'):
            os.chown(path, 1000, 1000)
        # A queued, HA-admin-authorized migration is a single bounded process,
        # with no HTTP listener. It exits after that one job (maximum 30 minutes).
        # Both HTTP and native Themerr then run with their usual low privileges.
        if (data_dir / 'movie-organization/root-job.json').is_file():
            subprocess.Popen([sys.executable, str(Path(__file__).with_name('movie_organizer.py')),
                              '--run-queued', str(config_dir), str(data_dir)], close_fds=True)
        os.setgroups([])
        os.setgid(1000)
        os.setuid(1000)
    environment = dict(os.environ, THEMERR_TOKEN_KEY_FILE=str(key_path), PYINSTALLER_SUPPRESS_SPLASH_SCREEN='1')
    executable = os.environ.get('HA_THEMERR_EXECUTABLE', '/opt/themerr/themerr')
    child = subprocess.Popen([executable, '--config', str(config_dir / 'config.ini'), '--nolaunch'],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=environment)
    threading.Thread(target=copy_logs, args=(child.stdout, token_path), daemon=True).start()
    server = make_server(config_dir, token_path)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def stop(signum, frame):
        child.terminate()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        result = child.wait()
        return 0 if result == -signal.SIGTERM else result
    finally:
        server.shutdown()


if __name__ == '__main__':
    sys.exit(main())
