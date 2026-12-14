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


# ---------------------------------------------------------------------------
# Siri: gesprochenen Satz verstehen und ausbuchen (oder Bestand nennen)
# ---------------------------------------------------------------------------
import secrets, unicodedata

ZAHLEN = {'ein': 1, 'eine': 1, 'einen': 1, 'einer': 1, 'eins': 1, 'einem': 1, 'zwei': 2, 'drei': 3,
          'vier': 4, 'fuenf': 5, 'sechs': 6, 'sieben': 7, 'acht': 8, 'neun': 9, 'zehn': 10,
          'elf': 11, 'zwoelf': 12}
FUELL = set('ich habe hab hatte mir mich bitte ausbuchen ausgebucht buche buch aus genommen entnommen '
            'verbraucht gebraucht aufgebraucht nimm nehme rausgenommen raus von vom dem der die das den des '
            'und mal gerade eben jetzt noch im in ist sind leer weg siri vorrat hey wir haben hast du da '
            'davon wieviel wie viel viele welche'.split())
EINHEIT = set('rolle rollen stueck stk dose dosen flasche flaschen tube tuben glas glaeser beutel '
              'tuete tueten tafel tafeln becher kiste kisten karton kartons schachtel schachteln riegel '
              'portion portionen'.split())
# Umgangssprache -> wie es oft im Artikelnamen steht
SYNONYME = {'klopapier': ['toilettenpapier', 'wc papier'], 'klorolle': ['toilettenpapier'], 'klorollen': ['toilettenpapier'],
            'toilettenpapier': ['klopapier'], 'zahnpasta': ['zahncreme'], 'zahncreme': ['zahnpasta'],
            'kuechenrolle': ['kuechenpapier', 'kuechentuch'], 'kuechenpapier': ['kuechenrolle'],
            'taschentuecher': ['tempo', 'papiertaschentuecher'], 'tempos': ['taschentuecher'],
            'nudeln': ['pasta'], 'pasta': ['nudeln'], 'spueli': ['spuelmittel'], 'deo': ['deodorant'],
            'deodorant': ['deo'], 'shampoo': ['haarshampoo'], 'muellbeutel': ['muellsaecke', 'muellbeutel'],
            'muellsaecke': ['muellbeutel'], 'tabs': ['spuelmaschinentabs'], 'kaffee': ['kaffeebohnen', 'kaffeepads']}
PACKUNG = {'packung', 'packungen', 'pack', 'packs', 'paket', 'pakete', 'packet'}


def norm(t):
    t = (t or '').lower().replace('ä', 'ae').replace('ö', 'oe').replace('ü', 'ue').replace('ß', 'ss')
    t = unicodedata.normalize('NFKD', t).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z0-9]+', ' ', t).strip()


def lev(a, b):
    if abs(len(a) - len(b)) > 2:
        return 9
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def tok_score(q, name_toks, compact):
    best = 0.0
    for n in name_toks:
        if q == n:
            return 1.0
        if len(q) >= 4 and (n.startswith(q) or q.startswith(n) and len(n) >= 4):
            best = max(best, .9)
        d = lev(q, n)
        if (len(q) >= 5 and d <= 1) or (len(q) >= 8 and d <= 2):
            best = max(best, .75)
    if len(q) >= 4 and q in compact:
        best = max(best, .85)
    return best


def count(it):
    return sum(float(b.get('qty') or 0) for b in it.get('batches') or [])


def fmt(n):
    return str(int(n)) if float(n).is_integer() else ('%.2f' % n).rstrip('0').rstrip('.').replace('.', ',')


def pieces(it):
    p = it.get('pieces')
    return p if p and (p.get('n') or 0) > 0 else None


def singular(label, n):
    if n != 1 or not label:
        return label
    if label.endswith('en') or label.endswith('ln'):
        return label[:-1]
    if label.endswith('s'):
        return label[:-1]
    return label


def parse_amount(m):
    t = (m or '').lower().replace(',', '.')
    r = re.search(r'(?:(\d+)\s*[x×]\s*)?(\d+(?:\.\d+)?)\s*(kg|kilo|g|gr|mg|ml|cl|l|liter|ltr)\b', t)
    if not r:
        return None
    k = int(r.group(1)) if r.group(1) else 1
    f = {'kg': ('kg', 1), 'kilo': ('kg', 1), 'g': ('kg', .001), 'gr': ('kg', .001), 'mg': ('kg', .000001),
         'l': ('l', 1), 'liter': ('l', 1), 'ltr': ('l', 1), 'ml': ('l', .001), 'cl': ('l', .01)}[r.group(3)]
    return f[0], float(r.group(2)) * k * f[1]


def need(S, it):
    """Gleiche Regel wie in der App: wie viel muss auf die Einkaufsliste?"""
    items = {i['id']: i for i in S['items']}
    linked = [items[x] for x in it.get('linked') or [] if x in items]
    extra = float((S.get('extra') or {}).get(it['id']) or 0)
    mn, mx = it.get('min'), it.get('max')
    unit = 'stk' if pieces(it) else (it.get('unit') if it.get('unit') in ('kg', 'l') else 'stk')
    if unit != 'stk':
        a = parse_amount(it.get('menge'))
        if not a or a[0] != unit or mn is None:
            return extra
        tot = 0.0
        for o in [it] + linked:
            b = parse_amount(o.get('menge'))
            if b and b[0] == unit:
                tot += count(o) * b[1]
        n = 0
        if tot <= mn + 1e-9:
            n = max(1, int((mx - tot) / a[1] + 1e-9)) if (mx is not None and mx > tot) else int((mn - tot) / a[1] + 1e-9) + 1
        return max(n, extra)
    c = count(it) + sum(count(o) for o in linked)
    P = pieces(it)
    n = 0
    if mn is not None and c <= mn:
        want = mx - c if (mx is not None and mx > c) else mn - c + 1
        n = max(1, -(-want // P['n'])) if P else want
    return max(n, extra)


def group_of(S, it):
    """Artikel plus alle mit ihm verknüpften (Bestand zählt zusammen)."""
    items = {i['id']: i for i in S['items']}
    seen, todo = set(), [it['id']]
    while todo:
        x = todo.pop()
        if x in seen or x not in items:
            continue
        seen.add(x)
        todo += items[x].get('linked') or []
        todo += [o['id'] for o in S['items'] if x in (o.get('linked') or [])]
    return [items[x] for x in seen]


def siri(text):
    raw = norm(text)
    frage = bool(re.match(r'^(wie ?viele?|haben wir|habe ich noch|hab ich noch|ist noch|sind noch|gibt es noch)', raw))
    words = raw.split()
    n, pack, rest = None, False, []
    for w in words:
        if w.isdigit() and n is None:
            n = int(w)
        elif w in ZAHLEN and n is None:
            n = ZAHLEN[w]
        elif w in PACKUNG:
            pack = True
        elif w in EINHEIT or w in FUELL:
            continue
        else:
            rest.append(w)
    n = n or 1
    with lock:
        cur = load_state()
        S = cur.get('state')
        if not S or not S.get('items'):
            return 'Im Vorrat ist noch nichts angelegt.'
        locs = {l['id']: l for l in S.get('locations') or []}
        loc_filter = None
        for l in locs.values():
            ln = norm(l.get('name'))
            if ln and ln in rest:
                loc_filter = l['id']
                rest = [w for w in rest if w != ln]
        if not rest:
            return 'Ich habe nicht verstanden, welcher Artikel. Sag zum Beispiel: eine Rolle Klopapier.'
        scored = []
        for it in S['items']:
            if loc_filter and it.get('locationId') != loc_filter:
                continue
            nt = norm(it.get('name')).split() + norm(it.get('cat')).split()
            compact = norm(it.get('name')).replace(' ', '') + ' ' + norm(it.get('cat')).replace(' ', '')
            sc = sum(max(tok_score(v, nt, compact) for v in [q] + [x.replace(' ', '') for x in SYNONYME.get(q, [])] + SYNONYME.get(q, []))
                     for q in rest) / len(rest)
            if sc >= .6:
                scored.append((sc, it))
        if not scored:
            return 'Ich habe nichts gefunden, das zu „%s“ passt.' % ' '.join(rest)
        top = max(s for s, _ in scored)
        cands = [it for s, it in scored if s >= top - .05]
        # Kandidaten zu Gruppen verknüpfter Artikel zusammenfassen
        groups = []
        for it in cands:
            g = group_of(S, it)
            ids = {x['id'] for x in g}
            if not any(ids == {x['id'] for x in gg} for gg in groups):
                groups.append(g)
        if len(groups) > 1:
            with_stock = [g for g in groups if sum(count(x) for x in g) > 0]
            if len(with_stock) == 1:
                groups = with_stock
            else:
                names = [sorted(g, key=lambda x: -count(x))[0]['name'] for g in (with_stock or groups)][:3]
                return 'Das passt auf mehrere Artikel: %s. Sag bitte genauer, welchen.' % ' oder '.join(names)
        g = groups[0]
        main = next((x for x in g if x.get('min') is not None or x.get('max') is not None), None) \
            or max(g, key=count)
        P = pieces(main)
        total = sum(count(x) for x in g)
        if P:
            lab = P.get('label') or 'Stück'
            einheit = lambda k: '%s %s' % (fmt(k), singular(lab, k))
        else:
            einheit = lambda k: '%s Stück' % fmt(k)
        if frage:
            if total <= 0:
                return '%s ist nicht mehr da.' % main['name']
            return 'Von %s sind noch %s da.' % (main['name'], einheit(total))
        if pack and P:
            n = n * P['n']
        if total <= 0:
            return '%s ist laut Vorrat schon aufgebraucht. Es wurde nichts ausgebucht.' % main['name']
        take = min(n, total)
        # frühestes MHD zuerst, über alle verknüpften Artikel hinweg
        batches = sorted(((b, it) for it in g for b in it.get('batches') or [] if float(b.get('qty') or 0) > 0),
                         key=lambda x: x[0].get('mhd') or '9999-99-99')
        left, used = take, {}
        for b, it in batches:
            if left <= 0:
                break
            t = min(float(b['qty']), left)
            b['qty'] = float(b['qty']) - t
            if float(b['qty']).is_integer():
                b['qty'] = int(b['qty'])
            left -= t
            used.setdefault(it['id'], []).append({'qty': int(t) if float(t).is_integer() else t,
                                                   'mhd': b.get('mhd'), 'added': b.get('added')})
        S.setdefault('log', [])
        for it in g:
            if it['id'] in used:
                it['batches'] = [b for b in it['batches'] if float(b.get('qty') or 0) > 0]
                q = sum(u['qty'] for u in used[it['id']])
                S['log'].append({'id': 'siri' + secrets.token_hex(5), 't': int(time.time() * 1000),
                                 'itemId': it['id'], 'name': it['name'], 'menge': it.get('menge') or '',
                                 'type': 'out', 'qty': q, 'who': 'Siri', 'used': used[it['id']]})
        daily_backup()
        new = {'rev': cur['rev'] + 1, 'saved': int(time.time()), 'state': S}
        write_atomic(STATE, json.dumps(new, ensure_ascii=False).encode())
        rest_total = total - take
        name = main['name'] if len(used) != 1 else next(x['name'] for x in g if x['id'] in used)
        msg = '%s %s ausgebucht.' % (einheit(take), name)
        if take < n:
            msg = 'Es waren nur noch %s da, die habe ich ausgebucht.' % einheit(take)
        msg += ' Jetzt ist nichts mehr da.' if rest_total <= 0 else ' Noch %s da.' % einheit(rest_total)
        if need(S, main) > 0:
            msg += ' Steht auf der Einkaufsliste.'
        return msg


# ---------------------------------------------------------------------------
# Mitteilungen (Web Push): taeglicher MHD-Hinweis aufs iPhone
# ---------------------------------------------------------------------------
from datetime import datetime, timedelta
try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.environ.get('TZ_NAME', 'Europe/Berlin'))
except Exception:
    TZ = None
PUSH_DIR = os.path.join(DATA_DIR, 'mitteilungen')
os.makedirs(PUSH_DIR, exist_ok=True)
PUSH_CFG = os.path.join(PUSH_DIR, 'einstellungen.json')
PUSH_KEY = os.path.join(PUSH_DIR, 'vapid_privat.pem')
push_lock = threading.Lock()


def now_local():
    return datetime.now(TZ) if TZ else datetime.now()


def push_cfg():
    try:
        with open(PUSH_CFG, 'rb') as f:
            c = json.loads(f.read())
    except FileNotFoundError:
        c = {}
    c.setdefault('hour', 8)
    c.setdefault('subs', [])
    c.setdefault('last', None)
    return c


def push_save(c):
    write_atomic(PUSH_CFG, json.dumps(c, ensure_ascii=False, indent=1).encode())


def vapid():
    from py_vapid import Vapid02
    if not os.path.exists(PUSH_KEY):
        v = Vapid02()
        v.generate_keys()
        v.save_key(PUSH_KEY)
    return Vapid02.from_file(PUSH_KEY)


def vapid_public():
    from cryptography.hazmat.primitives import serialization
    pk = vapid().public_key.public_bytes(serialization.Encoding.X962,
                                         serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(pk).decode().rstrip('=')


def days_between(a, b):
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def left_text(n):
    if n < -1:
        return 'seit %d Tagen abgelaufen' % -n
    if n == -1:
        return 'seit gestern abgelaufen'
    if n == 0:
        return 'läuft heute ab'
    if n == 1:
        return 'noch 1 Tag'
    return 'noch %d Tage' % n


def mhd_due(S, today):
    """Gleiche Regel wie in der App: frisch (hoechstens 90 Tage haltbar) -> 1 Tag vorher, sonst 14 Tage."""
    out = []
    for it in S.get('items') or []:
        groups = {}
        for b in it.get('batches') or []:
            if not float(b.get('qty') or 0) > 0 or not b.get('mhd'):
                continue
            g = groups.setdefault(b['mhd'], {'qty': 0, 'added': b.get('added')})
            g['qty'] += float(b['qty'])
            if b.get('added') and (not g['added'] or b['added'] < g['added']):
                g['added'] = b['added']
        for mhd, g in groups.items():
            try:
                fresh = days_between(g['added'] or today, mhd) <= 90
                left = days_between(today, mhd)
            except ValueError:
                continue
            if left <= (1 if fresh else 14):
                out.append((left, it['name'], mhd))
    return sorted(out)


def mhd_message(S, today):
    due = mhd_due(S, today)
    if not due:
        return None
    gone = len([d for d in due if d[0] < 0])
    soon = len(due) - gone
    parts = []
    if gone:
        parts.append('%d abgelaufen' % gone)
    if soon:
        parts.append('%d %s bald ab' % (soon, 'läuft' if soon == 1 else 'laufen'))
    title = 'Vorrat: ' + ', '.join(parts)
    if len(due) == 1:
        title = 'Vorrat: %s' % due[0][1]
    lines = ['%s: %s' % (n, left_text(l)) for l, n, _ in due[:4]]
    if len(due) > 4:
        lines.append('und %d weitere' % (len(due) - 4))
    return {'title': title, 'body': '\n'.join(lines), 'url': './#mhd'}


def push_send(payload, only=None):
    """An alle angemeldeten Geraete schicken. Abgemeldete Geraete fliegen raus."""
    from pywebpush import webpush, WebPushException
    with push_lock:
        c = push_cfg()
        v = vapid()
        ok, dead = 0, []
        for sub in c['subs']:
            if only and sub.get('endpoint') != only:
                continue
            try:
                webpush(sub, json.dumps(payload, ensure_ascii=False), vapid_private_key=v,
                        vapid_claims={'sub': sub.get('_sub') or 'mailto:vorrat@vorrat-app.de'},
                        ttl=12 * 3600, timeout=20)
                ok += 1
            except WebPushException as e:
                code = getattr(e.response, 'status_code', None)
                print('Push-Fehler', code, str(e)[:200], flush=True)
                if code in (404, 410):
                    dead.append(sub['endpoint'])
            except Exception as e:
                print('Push-Fehler', repr(e)[:200], flush=True)
        if dead:
            c['subs'] = [x for x in c['subs'] if x['endpoint'] not in dead]
            push_save(c)
        return ok


def push_loop():
    """Jede Minute pruefen: Ist die Uhrzeit erreicht und heute noch nichts verschickt?"""
    while True:
        try:
            n = now_local()
            c = push_cfg()
            today = n.date().isoformat()
            if c['subs'] and c.get('hour') is not None and n.hour >= int(c['hour']) and c.get('last') != today:
                with lock:
                    S = (load_state() or {}).get('state') or {}
                msg = mhd_message(S, today)
                if msg:
                    push_send(msg)
                with push_lock:
                    c = push_cfg()
                    c['last'] = today
                    push_save(c)
        except Exception as e:
            print('Mitteilungs-Schleife:', repr(e), flush=True)
        time.sleep(60)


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

    def push_api(self, p, m):
        if p == 'info' and m == 'GET':
            c = push_cfg()
            try:
                key = vapid_public()
            except Exception as e:
                return self.send(200, {'available': False, 'error': repr(e)})
            return self.send(200, {'available': True, 'key': key, 'hour': c['hour'], 'devices': len(c['subs']),
                                   'endpoints': [x['endpoint'][-24:] for x in c['subs']]},
                             extra={'Cache-Control': 'no-store'})
        if m != 'POST':
            return self.send(405, {'error': 'nicht erlaubt'})
        req = json.loads(self.body() or b'{}')
        if p == 'subscribe':
            sub = req.get('sub') or {}
            if not (isinstance(sub, dict) and str(sub.get('endpoint', '')).startswith('https://') and sub.get('keys')):
                raise ValueError('keine Anmeldung')
            origin = self.headers.get('Origin') or ''
            entry = {'endpoint': sub['endpoint'], 'keys': sub['keys'], 'added': int(time.time()),
                     '_sub': origin if origin.startswith('https://') else None}
            with push_lock:
                c = push_cfg()
                c['subs'] = [x for x in c['subs'] if x['endpoint'] != entry['endpoint']] + [entry]
                push_save(c)
            return self.send(200, {'ok': True, 'devices': len(c['subs'])})
        if p == 'unsubscribe':
            with push_lock:
                c = push_cfg()
                c['subs'] = [x for x in c['subs'] if x['endpoint'] != req.get('endpoint')]
                push_save(c)
            return self.send(200, {'ok': True})
        if p == 'settings':
            h = req.get('hour')
            if not (isinstance(h, int) and 0 <= h <= 23):
                raise ValueError('Uhrzeit')
            with push_lock:
                c = push_cfg()
                if c['hour'] != h:
                    c['hour'] = h
                    # neue Uhrzeit liegt heute noch vor uns -> heute nochmal erlauben
                    if now_local().hour < h:
                        c['last'] = None
                push_save(c)
            return self.send(200, {'ok': True})
        if p == 'test':
            with lock:
                S = (load_state() or {}).get('state') or {}
            msg = mhd_message(S, now_local().date().isoformat()) or {
                'title': 'Vorrat', 'body': 'Mitteilungen funktionieren. Gerade läuft kein MHD ab.', 'url': './#mhd'}
            n = push_send(msg, req.get('endpoint'))
            return self.send(200, {'ok': n > 0, 'sent': n})
        return self.send(404, {'error': 'unbekannt'})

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
        if p == 'siri':
            if m == 'POST':
                raw = self.body()
                try:
                    j = json.loads(raw)
                    text = j.get('text', '') if isinstance(j, dict) else str(j)
                except Exception:
                    text = raw.decode('utf-8', 'replace')
            else:
                from urllib.parse import parse_qs
                text = (parse_qs(urlparse(self.path).query).get('text') or [''])[0]
            return self.send(200, siri(text), 'text/plain; charset=utf-8', {'Cache-Control': 'no-store'})
        if p.startswith('push/'):
            return self.push_api(p[5:], m)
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
    threading.Thread(target=push_loop, daemon=True).start()
    ThreadingHTTPServer(('0.0.0.0', PORT), H).serve_forever()
