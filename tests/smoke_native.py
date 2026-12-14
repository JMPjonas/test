"""Exercise the adapter against the official executable using disposable test data.

Usage: python3 tests/smoke_native.py /absolute/path/to/themerr
Never connects to a real Jellyfin server and never uses user credentials.
"""
import http.client
from http.cookies import SimpleCookie
from html.parser import HTMLParser
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
PREFIX = '/api/hassio_ingress/test/ui'


class Form(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.inputs = {}
        self.assets = []
        self.feed(source)

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == 'input' and attrs.get('name'):
            self.inputs[attrs['name']] = attrs.get('value', '')
        if tag in ('script', 'link'):
            value = attrs.get('src') or attrs.get('href') or ''
            if value.startswith('/'):
                self.assets.append(value)


def run(binary):
    with tempfile.TemporaryDirectory() as work:
        work = Path(work)
        native = work / 'themerr'
        shutil.copy2(binary, native)
        env = dict(os.environ, HA_THEMERR_EXECUTABLE=str(native),
                   HA_THEMERR_CONFIG_DIR=str(work / 'config'), HA_THEMERR_DATA_DIR=str(work / 'data'))
        cookies = {}
        def request(path, method='GET', form=None, use_ingress=True, origin='https://test.example', admin=False):
            # Reproduce HA Cloud: internal Host, external X-Forwarded-Host and
            # no Referer because HA unconditionally sets Referrer-Policy:no-referrer.
            headers = {'Host': '127.0.0.1:8123', 'X-Forwarded-Host': 'test.example', 'Origin': origin}
            if use_ingress:
                headers['X-Ingress-Path'] = '/api/hassio_ingress/test'
            if admin:
                headers['X-Remote-User-Groups'] = 'system-admin,system-users'
                headers['X-Remote-User-Id'] = 'test-only-user'
            if cookies:
                headers['Cookie'] = '; '.join(k + '=' + v for k, v in cookies.items())
            body = urlencode(form) if form is not None else None
            if body is not None:
                headers['Content-Type'] = 'application/x-www-form-urlencoded'
            connection = http.client.HTTPConnection('127.0.0.1', 8099, timeout=30)
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            headers_out = dict(response.getheaders())
            content = response.read()
            for name, value in response.getheaders():
                if name.lower() == 'set-cookie':
                    parsed = SimpleCookie(); parsed.load(value)
                    for key, morsel in parsed.items():
                        assert morsel['secure']
                        assert morsel['httponly']
                        assert morsel['path'] == PREFIX + '/'
                        cookies[key] = morsel.value
            connection.close()
            return response.status, headers_out, content

        with (work / 'log').open('w+') as log:
            process = subprocess.Popen([sys.executable, str(ROOT / 'themerr/start.py')], env=env,
                                       stdout=log, stderr=subprocess.STDOUT)
            try:
                for _ in range(90):
                    if process.poll() is not None:
                        raise RuntimeError('Adapter exited before readiness')
                    try:
                        if request('/healthz')[0] == 200:
                            break
                    except (OSError, http.client.HTTPException):
                        pass
                    time.sleep(1)
                else:
                    raise RuntimeError('Readiness timeout')
                assert request('/launcher', use_ingress=False)[0] == 403
                assert request('/launcher')[0] == 200
                assert request('/organizer/')[0] == 403
                status, _, body = request('/organizer/', admin=True)
                assert status == 200
                organizer_form = Form(body.decode()).inputs
                assert request('/organizer/', 'POST', {'csrf': 'invalid', 'action': 'preview'}, admin=True)[0] == 400
                assert request('/organizer/', 'POST', {**organizer_form, 'action': 'preview'}, admin=True,
                               origin='https://other.example')[0] == 400
                status, headers, body = request('/ui/authorize')
                assert status == 302, status
                assert headers['location'] == PREFIX + '/setup'
                status, headers, body = request('/ui/setup')
                assert status == 200, status
                assert headers['x-frame-options'] == 'DENY'
                assert "frame-ancestors 'none'" in headers['content-security-policy']
                form = Form(body.decode())
                assert '<meta name="referrer" content="same-origin">' in body.decode()
                assert 'username' in form.inputs and 'password' in form.inputs
                for asset in form.assets:
                    assert asset.startswith(PREFIX + '/'), asset
                    assert request(asset[len('/api/hassio_ingress/test'):])[0] == 200, asset
                form.inputs.update(username='adapter-test', password=secrets.token_urlsafe(24))
                form.inputs['confirm_password'] = form.inputs['password']
                assert request('/ui/setup', 'POST', form.inputs, origin='https://evil.example')[0] == 400
                assert request('/ui/setup', 'POST', form.inputs, origin='null')[0] == 400
                status, headers, _ = request('/ui/setup', 'POST', form.inputs)
                assert status == 302, status
                status, _, body = request('/ui/')
                assert status == 200, status
                assert request('/ui/api/settings')[0] == 200
                assert request('/ui/servers')[0] == 200
                assert request('/ui/settings/')[0] == 200
                key_before = (work / 'data/secrets/credentials.key').read_bytes()
                process.terminate(); process.wait(timeout=15)
                process = subprocess.Popen([sys.executable, str(ROOT / 'themerr/start.py')], env=env,
                                           stdout=log, stderr=subprocess.STDOUT)
                for _ in range(90):
                    try:
                        if request('/healthz')[0] == 200:
                            break
                    except (OSError, http.client.HTTPException):
                        pass
                    time.sleep(1)
                else:
                    raise RuntimeError('Restart readiness timeout')
                assert (work / 'data/secrets/credentials.key').read_bytes() == key_before
                # Themerr can rotate its browser-session secret on startup. Re-login
                # proves the administrator survives without assuming session lifetime.
                cookies.clear()
                status, _, page = request('/ui/login')
                assert status == 200
                login = Form(page.decode()).inputs
                login.update(username=form.inputs['username'], password=form.inputs['password'])
                assert request('/ui/login', 'POST', login)[0] == 302
                assert request('/ui/api/settings')[0] == 200
                log.flush(); log.seek(0)
                text = log.read()
                assert (work / 'data/secrets/setup-token').read_text() not in text
                print('PASS: startup, ingress restriction, HTTPS, setup, assets, cookies, CSRF, login, dashboard, servers, settings, restart persistence')
            finally:
                process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill(); process.wait()


if __name__ == '__main__':
    run(Path(sys.argv[1]).resolve())
