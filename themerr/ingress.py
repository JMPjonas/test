"""Prefix-aware ingress proxy preserving Themerr's authentication and frame denial.

Only Home Assistant's ingress proxy can reach application routes. Native Themerr
opens top-level, so its frame-ancestors/X-Frame-Options protection stays intact.
"""
from contextlib import closing
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import html
import hashlib
import hmac
import json
import re
import ssl
from movie_organizer import Organizer
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

MAX_BODY = 2 * 1024 * 1024
PREFIX = re.compile(r'^/api/hassio_ingress/[A-Za-z0-9_-]+$')
ROUTES = r'(?:api|web|images|login|logout|setup|servers|settings|logs|activity|notifications|home|translations|theme|play_theme|status|favicon\.ico)(?=[/\s?\x22\x27`#)]|$)'
URL_LITERAL = re.compile(r'([\x22\x27`])(/' + ROUTES + r')')
ROOT_ATTR = re.compile(r'((?:href|action)=[\x22\x27])/(?=[\x22\x27])')
ROOT_ASSIGNMENT = re.compile(r'((?:location\.(?:href|assign|replace)|redirect)\s*(?:=|\()\s*[\x22\x27`])/(?=[\x22\x27`])')
HOP_HEADERS = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
               'te', 'trailers', 'transfer-encoding', 'upgrade', 'content-length'}


def authority(value):
    """Accept one HTTPS authority, never a URL, userinfo, or forwarded-host list."""
    if not value or not re.fullmatch(r'[A-Za-z0-9.:[\]-]+', value):
        raise ValueError('Invalid ingress host')
    parsed = urlsplit('https://' + value)
    if not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise ValueError('Invalid ingress host')
    return parsed.hostname.lower(), parsed.port or 443


def browser_headers(incoming, method):
    """Bridge HA's no-referrer policy without bypassing browser-origin or CSRF checks.

    Called only after validating the Supervisor source address and ingress path.
    HA replaces the response Referrer-Policy with no-referrer. Unsafe browser
    requests still carry Origin. Require that to match the trusted ingress host
    before providing the equivalent HTTPS referer to native Themerr. The native
    signed CSRF token and authenticated session remain mandatory.
    """
    lower = {key.lower(): value for key, value in incoming.items()}
    host = lower.get('x-forwarded-host') or lower.get('host', '')
    expected = authority(host)
    headers = {key: value for key, value in incoming.items()
               if key.lower() not in HOP_HEADERS | {'accept-encoding', 'x-ingress-path', 'host'}}
    headers['Host'] = host
    headers['Accept-Encoding'] = 'identity'
    if method not in ('GET', 'HEAD', 'OPTIONS', 'TRACE'):
        origin = lower.get('origin')
        referer = lower.get('referer')
        if not origin and not referer:
            raise ValueError('A same-origin browser request is required')
        for value, is_origin in ((origin, True), (referer, False)):
            if not value:
                continue
            parsed = urlsplit(value)
            if (parsed.scheme != 'https' or authority(parsed.netloc) != expected or
                    (is_origin and (parsed.path not in ('', '/') or parsed.query or parsed.fragment))):
                raise ValueError('A same-origin browser request is required')
        if not referer:
            headers['Referer'] = 'https://' + host + '/'
    return headers, host


def rewrite_text(text, prefix, host):
    text = URL_LITERAL.sub(lambda m: m[1] + prefix + m[2], text)
    text = ROOT_ATTR.sub(lambda m: m[1] + prefix + '/', text)
    text = ROOT_ASSIGNMENT.sub(lambda m: m[1] + prefix + '/', text)
    # Absolute same-origin links produced by Starlette's url_for.
    for scheme in ('https', 'http'):
        text = text.replace(scheme + '://' + host + '/', prefix + '/')
        text = text.replace(scheme + '://localhost:9494/', prefix + '/')
        text = text.replace(scheme + '://127.0.0.1:9494/', prefix + '/')
    return text


def rewrite_json(value, prefix):
    if isinstance(value, dict):
        return {key: prefix + item if key in {'redirect', 'redirect_url', 'next', 'location'}
                and isinstance(item, str) and item.startswith('/') and not item.startswith('//')
                else rewrite_json(item, prefix) for key, item in value.items()}
    if isinstance(value, list):
        return [rewrite_json(item, prefix) for item in value]
    return value


def restore_document_policy(text, policy):
    """Restore Themerr's own same-origin policy in HTML, after HA rewrites headers.

    With HA's no-referrer header, Chromium navigation forms can send Origin:null
    as well as no Referer. A document-level policy restores native behavior for
    this document only. Cross-origin referrers remain suppressed.
    """
    if policy == 'same-origin':
        return re.sub(r'(<head\b[^>]*>)',
                      r'\1<meta name="referrer" content="same-origin">', text, count=1, flags=re.I)
    return text


def make_server(config_dir, token_path, address=('0.0.0.0', 8099)):
    organizer = Organizer(config_dir, token_path.parent.parent, deferred=True)
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, fmt, *args):
            # Request paths may contain short-lived credentials. Do not log them.
            return

        def output(self, status, body, content_type='text/html; charset=utf-8', extra_headers=None):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)

        def dispatch(self):
            if self.path == '/healthz':
                try:
                    with closing(HTTPSConnection('localhost', 9494, context=self.tls(), timeout=3)) as connection:
                        connection.request('GET', '/status')
                        response = connection.getresponse()
                        response.read()
                        self.output(200 if response.status == 200 else 503, b'OK', 'text/plain')
                except (OSError, ssl.SSLError):
                    self.output(503, b'Starting', 'text/plain')
                return
            ingress = self.headers.get('X-Ingress-Path', '').rstrip('/')
            if self.client_address[0] not in {'172.30.32.2', '127.0.0.1', '::1'} or not PREFIX.fullmatch(ingress):
                self.output(403, b'Home Assistant ingress required', 'text/plain')
                return
            prefix = ingress + '/ui'
            path = urlsplit(self.path)
            if path.path.startswith('/organizer'):
                # Supervisor removes caller-supplied remote-user headers and adds its
                # authenticated HA identity. This function is restricted to HA admins.
                groups = self.headers.get('X-Remote-User-Groups', '')
                user = self.headers.get('X-Remote-User-Id', '')
                if 'system-admin' not in {x.strip() for x in groups.split(',')} or not user:
                    self.output(403, b'Home Assistant administrator identity required', 'text/plain')
                    return
                key = (token_path.parent / 'credentials.key').read_bytes()
                nonce = hmac.new(key, ('movie-organizer:' + ingress + ':' + user).encode(), hashlib.sha256).hexdigest()
                if self.command == 'POST':
                    try:
                        browser_headers(self.headers, self.command)
                        length = int(self.headers.get('Content-Length', '0'))
                        if length < 0 or length > 16384 or self.headers.get('Transfer-Encoding'):
                            raise ValueError('Invalid request')
                        fields = parse_qs(self.rfile.read(length).decode())
                        if not hmac.compare_digest(fields.get('csrf', [''])[0], nonce):
                            raise ValueError('Formularen skal genindlæses')
                        organizer.start(fields.get('action', [''])[0], fields.get('digest', [''])[0])
                    except (ValueError, OSError) as error:
                        self.output(400, html.escape(str(error)).encode(), 'text/plain; charset=utf-8')
                        return
                    self.send_response(303)
                    self.send_header('Location', ingress + '/organizer/')
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                if self.command not in ('GET', 'HEAD'):
                    self.output(405, b'Method not allowed', 'text/plain'); return
                state, plan = organizer.public_state(), organizer.public_plan()
                refresh = '<meta http-equiv="refresh" content="10">' if state.get('running') or state.get('pending_root_job') else ''
                def form(action, label):
                    return ('<form method="post"><input type="hidden" name="csrf" value="' + nonce +
                            '"><input type="hidden" name="digest" value="' + html.escape(plan['digest'] if plan else '') +
                            '"><button name="action" value="' + action + '">' + label + '</button></form>')
                body = ('<!doctype html><html lang="da"><head><meta charset="utf-8">'
                        '<meta name="referrer" content="same-origin"><meta name="viewport" content="width=device-width,initial-scale=1">' +
                        refresh + '<title>Filmmapper</title><style>body{font:16px system-ui;max-width:1100px;margin:24px auto;padding:16px}'
                        'button{padding:12px;margin:8px 0}td,th{padding:8px;border-bottom:1px solid #ccc;text-align:left;overflow-wrap:anywhere}'
                        'table{width:100%;table-layout:fixed}pre{white-space:pre-wrap}</style></head><body><h1>Filmmapper</h1>'
                        '<p>Kun den konfigurerede filmmappe. Ingen overskrivning. Brugerstatus gemmes før flytning.</p>'
                        '<h2>' + html.escape(state.get('phase', '')) + '</h2><pre>' + html.escape(json.dumps(state, ensure_ascii=False, indent=2)) + '</pre>')
                if state.get('pending_root_job'):
                    body += '<p>Genstart Themerr-appen fra Home Assistants appindstillinger. Kun det bestilte flyttejob får systemrettigheder og afslutter sig derefter.</p>'
                if not state.get('running') and not state.get('pending_root_job'):
                    body += form('preview', 'Lav flytteliste og sikkerhedskopi')
                    if plan:
                        body += form('pilot', 'Prøveflyt én film og kontrollér brugerstatus')
                        if state.get('pilot_verified'):
                            body += form('apply', 'Flyt resten og kontrollér brugerstatus')
                        if state.get('backup'):
                            body += form('reconcile', 'Genkontrollér scanning og brugerstatus')
                        if state.get('completed'):
                            body += form('rollback', 'Rul flytninger tilbage fra journal')
                if plan:
                    body += ('<h2>Flytteliste: ' + str(plan['count']) + ' film / ' + str(plan['files']) +
                             ' filer</h2><p>Allerede i egne mapper: ' + str(plan['dedicated']) + '</p><table>'
                             '<tr><th>Film</th><th>Fra</th><th>Til</th><th>Tilhørende filer</th></tr>')
                    for row in plan['groups']:
                        body += '<tr>' + ''.join('<td>' + html.escape(str(value)) + '</td>' for value in
                                                 (row['title'], row['from'], row['to'], len(row['files']) - 1)) + '</tr>'
                    body += '</table><h2>Springes over</h2><pre>' + html.escape(json.dumps(plan['skipped'], ensure_ascii=False, indent=2)) + '</pre>'
                body += '<p><a href="' + html.escape(ingress + '/launcher') + '">Til Themerr</a></p></body></html>'
                self.output(200, body.encode(), extra_headers={'Content-Security-Policy':
                            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"}); return
            if path.path == '/connection-check':
                # Read-only browser probe: no account fields, secrets, or state changes.
                # Only request authorities are displayed; never cookies or URL paths.
                mode = parse_qs(path.query).get('mode', ['app'])[-1]
                policy = '<meta name="referrer" content="same-origin">' if mode == 'app' else ''
                def safe_origin(value):
                    if not value:
                        return '(missing)'
                    try:
                        parsed = urlsplit(value)
                        return parsed.scheme + '://' + parsed.netloc if parsed.netloc else '(opaque/null)'
                    except ValueError:
                        return '(invalid)'
                report = {
                    'Host': self.headers.get('Host', '(missing)'),
                    'X-Forwarded-Host': self.headers.get('X-Forwarded-Host', '(missing)'),
                    'Origin': safe_origin(self.headers.get('Origin')),
                    'Referer origin': safe_origin(self.headers.get('Referer')),
                }
                verdict = 'Klar til kontrol'
                if self.command == 'POST':
                    try:
                        browser_headers(self.headers, self.command)
                        verdict = 'Browserkontrol godkendt'
                    except ValueError:
                        verdict = 'Browserkontrol afvist'
                body = ('<!doctype html><html lang="da"><head><meta charset="utf-8">' + policy +
                        '<title>Forbindelseskontrol</title></head><body><h1>' + verdict + '</h1><pre>' +
                        html.escape(json.dumps(report, indent=2)) + '</pre><form method="post" action="' +
                        html.escape(ingress + '/connection-check?mode=' + mode) +
                        '"><button type="submit">Kontrollér forbindelsen</button></form><p><a href="' +
                        html.escape(ingress + '/connection-check?mode=ha') + '">Home Assistant-standard</a></p>' +
                        '<p><a href="' + html.escape(ingress + '/connection-check?mode=app') +
                        '">Themerr-politik</a></p><p><a href="' + html.escape(ingress + '/launcher') +
                        '">Til Themerr</a></p></body></html>').encode()
                self.output(200, body)
                return
            if path.path in ('/', '/launcher'):
                body = ('<!doctype html><html lang="da"><meta charset="utf-8"><meta name="viewport" '
                        'content="width=device-width, initial-scale=1"><title>Themerr</title>'
                        '<body style="font:18px system-ui;padding:32px;max-width:640px;margin:auto">'
                        '<h1>Themerr</h1><p>Åbn temamusik til Jellyfin i et separat vindue.</p>'
                        '<p><a target="_top" href="' + html.escape(prefix + '/authorize') + '">Åbn Themerr</a></p>'
                        '<p>Brugerfladen bruger sin egen loginbeskyttelse.</p><p><a target="_top" href="' +
                        html.escape(ingress + '/organizer/') + '">Administrér filmmapper</a></p></body></html>').encode()
                self.output(200, body)
                return
            if not path.path.startswith('/ui/'):
                self.output(404, b'Not found', 'text/plain')
                return
            upstream_path = path.path[3:]
            query = path.query
            if upstream_path == '/authorize' and self.command in ('GET', 'HEAD'):
                upstream_path = '/setup'
                try:
                    token = token_path.read_text().strip()
                except FileNotFoundError:
                    token = ''
                if token:
                    query = urlencode({**{k: v[-1] for k, v in parse_qs(query).items()}, 'token': token})
            if upstream_path == '/setup' and self.command == 'POST':
                # The native signup form sends its own hidden one-time token.
                pass
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                self.output(400, b'Invalid body length', 'text/plain')
                return
            if length < 0 or length > MAX_BODY or self.headers.get('Transfer-Encoding'):
                self.output(413, b'Request too large', 'text/plain')
                return
            body = self.rfile.read(length) if length else None
            try:
                headers, host = browser_headers(self.headers, self.command)
            except ValueError:
                self.output(400, b'A same-origin browser request is required', 'text/plain')
                return
            # Native CSRF validation checks Origin/Referer path-independent.
            try:
                with closing(HTTPSConnection('localhost', 9494, context=self.tls(), timeout=90)) as connection:
                    connection.request(self.command, urlunsplit(('', '', upstream_path, query, '')), body, headers)
                    response = connection.getresponse()
                    result = response.read()
                    status = response.status
                    response_headers = response.getheaders()
            except (OSError, ssl.SSLError):
                self.output(502, b'Themerr starter. Pr\xc3\xb8v igen om lidt.', 'text/plain; charset=utf-8')
                return
            content_type = next((v for k, v in response_headers if k.lower() == 'content-type'), '')
            if any(kind in content_type for kind in ('text/html', 'javascript', 'text/css')):
                result = rewrite_text(result.decode('utf-8'), prefix, host).encode()
                if 'text/html' in content_type:
                    policy = next((v for k, v in response_headers if k.lower() == 'referrer-policy'), '')
                    result = restore_document_policy(result.decode('utf-8'), policy).encode()
            elif 'application/json' in content_type:
                try:
                    result = json.dumps(rewrite_json(json.loads(result), prefix)).encode()
                except (ValueError, UnicodeDecodeError):
                    pass
            self.send_response(status)
            for key, value in response_headers:
                lower = key.lower()
                if lower in HOP_HEADERS | {'content-encoding'}:
                    continue
                if lower == 'location':
                    target = urlsplit(value)
                    if not target.netloc or target.netloc in {host, 'localhost:9494', '127.0.0.1:9494'}:
                        value = prefix + target.path + ('?' + target.query if target.query else '')
                elif lower == 'set-cookie':
                    value = re.sub(r'(?i)(;\s*Path=)/(?=;|$)', r'\g<1>' + prefix + '/', value)
                self.send_header(key, value)
            self.send_header('Content-Length', str(len(result)))
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(result)

        def tls(self):
            # Verify against the app's actual persisted certificate, including localhost.
            return ssl.create_default_context(cafile=str(config_dir / 'cert.pem'))

        do_GET = dispatch
        do_HEAD = dispatch
        do_POST = dispatch
        do_PUT = dispatch
        do_PATCH = dispatch
        do_DELETE = dispatch

    return ThreadingHTTPServer(address, Handler)
