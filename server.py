#!/usr/bin/env python3
"""Vorrat-Server fuer den Raspberry Pi.

Liefert die App-Dateien aus dem Repository aus und speichert alle Daten
(Artikel, Bestaende, Buchungen, Fotos) im Datenordner /data.
Nur Python-Standardbibliothek, keine Zusatzpakete.
"""
import base64, json, os, re, shutil, threading, time
from datetime import date
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse

APP_DIR = os.environ.get('APP_DIR', '/app')
DATA_DIR = os.environ.get('DATA_DIR', '/data')
PORT = int(os.environ.get('PORT', '8080'))
STATE = os.path.join(DATA_DIR, 'state.json')
PHOTOS = os.path.join(DATA_DIR, 'photos')
BACKUPS = os.path.join(DATA_DIR, 'sicherungen')
KEEP_BACKUPS = 30
MAX_BODY = 30 * 1024 * 1024
ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
STATIC = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
          '.mjs': 'text/javascript; charset=utf-8', '.wasm': 'application/wasm',
          '.bin': 'application/octet-stream', '.png': 'image/png', '.ico': 'image/x-icon',
          '.svg': 'image/svg+xml', '.webmanifest': 'application/manifest+json'}
IMG_EXT = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp'}
EXT_IMG = {v: k for k, v in IMG_EXT.items()}
lock = threading.Lock()
os.makedirs(PHOTOS, exist_ok=True)
os.makedirs(BACKUPS, exist_ok=True)


def write_atomic(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_state():
    try:
        with open(STATE, 'rb') as f:
            return json.loads(f.read())
    except FileNotFoundError:
        return {'rev': 0, 'state': None}


def daily_backup():
    """Einmal pro Tag den Stand sichern, die letzten 30 Tage behalten."""
    if not os.path.exists(STATE):
        return
    target = os.path.join(BACKUPS, 'stand-%s.json' % date.today().isoformat())
    if not os.path.exists(target):
        shutil.copyfile(STATE, target)
        old = sorted(f for f in os.listdir(BACKUPS) if f.startswith('stand-'))
        for f in old[:-KEEP_BACKUPS]:
            os.remove(os.path.join(BACKUPS, f))


def photo_file(pid):
    for ext in EXT_IMG:
        p = os.path.join(PHOTOS, pid + ext)
        if os.path.exists(p):
            return p
    return None


class H(BaseHTTPRequestHandler):
    server_version = 'Vorrat'

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body=b'', ctype='application/json; charset=utf-8', extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def body(self):
        n = int(self.headers.get('Content-Length') or 0)
        if n > MAX_BODY:
            raise ValueError('zu gross')
        return self.rfile.read(n)

    # ---------- Routing ----------
    def route(self):
        path = urlparse(self.path).path
        if path.startswith('/api/'):
            return self.api(path[5:])
        if self.command not in ('GET', 'HEAD'):
            return self.send(405, {'error': 'nicht erlaubt'})
        return self.static(path)

    do_GET = do_HEAD = do_PUT = do_DELETE = do_POST = lambda self: self.safe()

    def safe(self):
        try:
            self.route()
        except ValueError as e:
            self.send(400, {'error': str(e)})
        except Exception as e:  # nie abstuerzen
            self.send(500, {'error': repr(e)})

    def static(self, path):
        name = path.lstrip('/') or 'index.html'
        ext = os.path.splitext(name)[1].lower()
        # nur App-Dateien direkt im Repo, keine versteckten Dateien, keine Unterordner
        if '/' in name or name.startswith('.') or ext not in STATIC:
            return self.send(404, 'Nicht gefunden', 'text/plain; charset=utf-8')
        fp = os.path.join(APP_DIR, name)
        if not os.path.isfile(fp):
            return self.send(404, 'Nicht gefunden', 'text/plain; charset=utf-8')
        with open(fp, 'rb') as f:
            data = f.read()
        cache = 'no-cache' if ext == '.html' else 'public, max-age=300'
        self.send(200, data, STATIC[ext], {'Cache-Control': cache})

    # ---------- API ----------
    def api(self, p):
        m = self.command
        if p == 'ping':
            return self.send(200, {'ok': True, 'app': 'vorrat-server', 'version': 1})
        if p == 'state':
            if m == 'GET':
                with lock:
                    return self.send(200, load_state(), extra={'Cache-Control': 'no-store'})
            if m == 'PUT':
                req = json.loads(self.body())
                if not isinstance(req, dict) or not isinstance(req.get('state'), dict):
                    raise ValueError('kein Stand')
                with lock:
                    cur = load_state()
                    if not req.get('force') and req.get('rev') != cur['rev']:
                        return self.send(409, cur)
                    daily_backup()
                    new = {'rev': cur['rev'] + 1, 'saved': int(time.time()), 'state': req['state']}
                    write_atomic(STATE, json.dumps(new, ensure_ascii=False).encode())
                return self.send(200, {'rev': new['rev']})
        if p == 'photos':
            if m == 'GET':
                ids = sorted({os.path.splitext(f)[0] for f in os.listdir(PHOTOS) if not f.endswith('.tmp')})
                return self.send(200, ids, extra={'Cache-Control': 'no-store'})
            if m == 'DELETE':
                with lock:
                    for f in os.listdir(PHOTOS):
                        os.remove(os.path.join(PHOTOS, f))
                return self.send(200, {'ok': True})
        if p.startswith('photos/'):
            pid = p[7:]
            if not ID_RE.match(pid):
                raise ValueError('ungueltige ID')
            if m in ('GET', 'HEAD'):
                fp = photo_file(pid)
                if not fp:
                    return self.send(404, {'error': 'kein Foto'})
                with open(fp, 'rb') as f:
                    data = f.read()
                return self.send(200, data, EXT_IMG[os.path.splitext(fp)[1]],
                                 {'Cache-Control': 'public, max-age=31536000, immutable'})
            if m == 'PUT':
                raw = self.body().decode('ascii', 'replace').strip()
                mm = re.match(r'^data:(image/(?:jpeg|png|webp));base64,(.+)$', raw, re.S)
                if not mm:
                    raise ValueError('kein Bild')
                data = base64.b64decode(mm.group(2))
                with lock:
                    old = photo_file(pid)
                    if old:
                        os.remove(old)
                    write_atomic(os.path.join(PHOTOS, pid + IMG_EXT[mm.group(1)]), data)
                return self.send(200, {'ok': True})
            if m == 'DELETE':
                with lock:
                    fp = photo_file(pid)
                    if fp:
                        os.remove(fp)
                return self.send(200, {'ok': True})
        return self.send(404, {'error': 'unbekannt'})


if __name__ == '__main__':
    print('Vorrat-Server laeuft auf Port %d, Daten in %s' % (PORT, DATA_DIR), flush=True)
    ThreadingHTTPServer(('0.0.0.0', PORT), H).serve_forever()
