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
                shelf = it.get('shelf')
                fresh = True if shelf == 'fresh' else False if shelf == 'long' else days_between(g['added'] or today, mhd) <= 90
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


# ---------------------------------------------------------------------------
# Angebote: taeglich bei Marktguru nach Angeboten fuer das eigene Sortiment suchen
# (inoffizielle Schnittstelle der Marktguru-Webseite, kostenlos, ohne KI)
# ---------------------------------------------------------------------------
import urllib.request, urllib.parse, urllib.error
OFF_DIR = os.path.join(DATA_DIR, 'angebote')
os.makedirs(OFF_DIR, exist_ok=True)
OFF_CFG = os.path.join(OFF_DIR, 'einstellungen.json')
OFF_RES = os.path.join(OFF_DIR, 'treffer.json')
MG_WEB = os.environ.get('MG_WEB', 'https://www.marktguru.de')
MG_API = os.environ.get('MG_API', 'https://api.marktguru.de/api/v1')
UA = ('Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 '
      '(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1')
off_lock = threading.Lock()
off_state = {'running': False}
STOP = set('und mit der die das den dem für fuer von vom aus ohne oder in im zum zur je ca'.split())


def off_cfg():
    try:
        with open(OFF_CFG, 'rb') as f:
            c = json.loads(f.read())
    except FileNotFoundError:
        c = {}
    c.setdefault('enabled', True)
    c.setdefault('plz', '')
    c.setdefault('apikey', None)
    c.setdefault('last', None)
    c.setdefault('notified', [])
    return c


def off_save(c):
    write_atomic(OFF_CFG, json.dumps(c, ensure_ascii=False, indent=1).encode())


def off_results():
    try:
        with open(OFF_RES, 'rb') as f:
            return json.loads(f.read())
    except FileNotFoundError:
        return {'updated': None, 'items': {}, 'error': None, 'searched': 0}


def http_get(url, headers=None, timeout=20):
    req = urllib.request.Request(url, headers=dict({'User-Agent': UA}, **(headers or {})))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode('utf-8', 'replace')


def mg_search(key, q, plz, limit=30):
    qs = urllib.parse.urlencode({'as': 'web', 'q': q, 'limit': limit, 'offset': 0, 'zipCode': plz})
    st, body = http_get('%s/offers/search?%s' % (MG_API, qs), {'x-apikey': key, 'accept': 'application/json'})
    return json.loads(body)


def mg_key_candidates(text):
    out = []
    for rx in (r'x-apikey\s*[\'"]?\s*[:=]\s*[\'"]([^\'"]{10,})[\'"]', r'apiKey\s*[:=]\s*[\'"]([^\'"]{10,})[\'"]'):
        out += re.findall(rx, text, re.I)
    out += [m for m in re.findall(r'[A-Za-z0-9+/]{40,80}={0,2}', text) if 40 <= len(m) <= 60 and '=' in m]
    seen, res = set(), []
    for x in out:
        if x not in seen:
            seen.add(x)
            res.append(x)
    return res


def mg_new_key(plz):
    """Den Schluessel holen, den auch die Marktguru-Webseite benutzt."""
    html = None
    for u in (MG_WEB + '/', MG_WEB + '/search?q=milch', MG_WEB + '/suche?q=milch'):
        try:
            html = http_get(u, {'accept': 'text/html'})[1]
            break
        except Exception:
            continue
    if not html:
        raise RuntimeError('Marktguru-Webseite nicht erreichbar')
    cands = mg_key_candidates(html)
    for src in re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', html, re.I)[:20]:
        if src.startswith('//'):
            src = 'https:' + src
        elif src.startswith('/'):
            src = MG_WEB + src
        if not src.startswith('http'):
            continue
        try:
            cands += mg_key_candidates(http_get(src)[1])
        except Exception:
            pass
    for k in dict.fromkeys(cands):
        try:
            mg_search(k, 'milch', plz or '10115', 1)
            return k
        except Exception:
            continue
    raise RuntimeError('Kein gültiger Marktguru-Schlüssel gefunden (Webseite geändert?)')


def search_terms(name):
    """Aus „Fusilli Barilla 500 g“ wird „fusilli barilla“ (Mengen und Zahlen raus)."""
    t = norm(name)
    af = bool(re.search(r'\b0[ ,.]?0\b|\b00\b|alkoholfrei', (name or '').lower().replace(',', ' ')) or 'alkoholfrei' in t)
    words = [w for w in t.split() if not re.search(r'\d', w) and w not in EINHEIT and w not in PACKUNG
             and w not in ('g', 'kg', 'ml', 'l', 'stk', 'x', 'st', 'alkoholfrei') and w not in STOP and len(w) >= 2]
    return words + (['__af'] if af and words else [])


def offer_text(o):
    parts = [(o.get('product') or {}).get('name'), (o.get('brand') or {}).get('name'), o.get('description')]
    return norm(' '.join(p for p in parts if p))


AF_RX = re.compile(r'(\b0[ ,.]?0\b|\b00\b|alkoholfrei|alkfrei|null komma null)')


def offer_matches(words, text):
    compact = text.replace(' ', '')
    if '__af' in words:  # alkoholfreier Artikel: Angebot muss auch alkoholfrei sein
        if not AF_RX.search(text):
            return False
        words = [w for w in words if w != '__af']
    for w in words:
        alts = [w] + [x.replace(' ', '') for x in SYNONYME.get(w, [])]
        if not any(a in compact for a in alts if len(a) >= 3) and w not in text.split():
            return False
    return True


def store_ok(advertisers, stores):
    if not stores:
        return True
    names = [norm(a.get('name')).replace(' ', '') for a in advertisers or []]
    for st in stores:
        s_ = norm(st).replace(' ', '')
        if s_ and any(s_ in n or n in s_ for n in names if n):
            return True
    return False


def offers_run(force=False):
    """Eine Suche fuer alle Artikel des Standardsortiments und der Einkaufsliste."""
    if off_state['running']:
        return False
    off_state['running'] = True
    try:
        c = off_cfg()
        plz = re.sub(r'\D', '', c.get('plz') or '')
        res = {'updated': int(time.time()), 'items': {}, 'error': None, 'searched': 0}
        if len(plz) != 5:
            res['error'] = 'Bitte in den Einstellungen deine Postleitzahl eintragen.'
            write_atomic(OFF_RES, json.dumps(res, ensure_ascii=False).encode())
            return True
        with lock:
            S = (load_state() or {}).get('state') or {}
        stores = [x.get('name') for x in S.get('stores') or [] if x.get('name')]
        extra = S.get('extra') or {}
        items = [it for it in S.get('items') or []
                 if it.get('min') is not None or it.get('max') is not None or extra.get(it['id'])]
        # gleiche Suchbegriffe nur einmal abfragen (z. B. verknuepfte Packungsgroessen)
        by_q = {}
        for it in items[:80]:
            w = search_terms(it.get('name'))
            if not w or len(' '.join(x for x in w if x != '__af')) < 3:
                continue
            q = ' '.join(x for x in w if x != '__af')
            by_q.setdefault(q, []).append((it, w))
        key = c.get('apikey')
        today = now_local().date().isoformat()
        horizon = (now_local().date() + timedelta(days=7)).isoformat()
        for q, lst in by_q.items():
            data = None
            for attempt in (1, 2):
                try:
                    if not key:
                        key = mg_new_key(plz)
                        c['apikey'] = key
                    data = mg_search(key, q, plz)
                    break
                except urllib.error.HTTPError as e:
                    if e.code in (401, 403) and attempt == 1:
                        key = None
                        continue
                    res['error'] = 'Marktguru antwortet mit Fehler %s' % e.code
                    break
                except Exception as e:
                    res['error'] = str(e)[:200]
                    break
            if res['error'] and data is None and res['searched'] == 0:
                break
            if data is None:
                continue
            res['searched'] += 1
            hits = []
            for o in data.get('results') or []:
                dates = o.get('validityDates') or []
                to = (dates[0].get('to') or '')[:10] if dates else ''
                fr = (dates[0].get('from') or '')[:10] if dates else ''
                if to and to < today:
                    continue
                if fr and fr > horizon:  # nur bis eine Woche im Voraus
                    continue
                if not store_ok(o.get('advertisers'), stores):
                    continue
                txt = offer_text(o)
                hits.append((o, txt, fr, to))
            for it, w in lst:
                mine = []
                for o, txt, fr, to in hits:
                    if not offer_matches(w, txt):
                        continue
                    adv = ', '.join(a.get('name') for a in o.get('advertisers') or [] if a.get('name'))
                    title = ' '.join(x for x in [(o.get('brand') or {}).get('name'), (o.get('product') or {}).get('name')] if x)
                    mine.append({'id': o.get('id'), 'store': adv, 'price': o.get('price'), 'old': o.get('oldPrice'),
                                 'title': title or o.get('description') or '', 'desc': (o.get('description') or '')[:140],
                                 'from': fr, 'to': to})
                mine.sort(key=lambda x: (x['price'] is None, x['price'] or 0))
                if mine:
                    res['items'][it['id']] = mine[:5]
            time.sleep(1.0)  # hoeflich bleiben
        with off_lock:
            c2 = off_cfg()
            c2['apikey'] = key
            c2['last'] = today
            notified = set(c2.get('notified') or [])
            new = []
            for iid, lst in res['items'].items():
                for h in lst:
                    if h['id'] is not None and h['id'] not in notified:
                        new.append((iid, h))
                        notified.add(h['id'])
            c2['notified'] = list(notified)[-2000:]
            off_save(c2)
        write_atomic(OFF_RES, json.dumps(res, ensure_ascii=False).encode())
        if new and not force:
            names = {it['id']: it['name'] for it in S.get('items') or []}
            seen, lines = set(), []
            for iid, h in new:
                if iid in seen:
                    continue
                seen.add(iid)
                p = ('%.2f €' % h['price']).replace('.', ',') if h['price'] is not None else ''
                wd = ''
                if h.get('from') and h['from'] > today:
                    d_ = date.fromisoformat(h['from'])
                    wd = ' (erst ab %s %d.%d.)' % (['Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa', 'So'][d_.weekday()], d_.day, d_.month)
                lines.append('%s: %s %s%s' % (names.get(iid, '?'), h['store'], p, wd))
            body = '\n'.join(lines[:4]) + ('\nund %d weitere' % (len(lines) - 4) if len(lines) > 4 else '')
            try:
                push_send({'title': 'Vorrat: %d Angebot%s für dich' % (len(lines), '' if len(lines) == 1 else 'e'),
                           'body': body, 'url': './#angebote'})
            except Exception as e:
                print('Angebots-Mitteilung:', repr(e), flush=True)
        return True
    finally:
        off_state['running'] = False


def offers_loop():
    """Einmal am Tag, eine Stunde vor der MHD-Mitteilung (frühestens 5 Uhr)."""
    time.sleep(30)
    while True:
        try:
            c = off_cfg()
            n = now_local()
            hour = max(5, int(push_cfg().get('hour', 8)) - 1)
            if c.get('enabled') and c.get('plz') and n.hour >= hour and c.get('last') != n.date().isoformat():
                offers_run()
        except Exception as e:
            print('Angebots-Schleife:', repr(e), flush=True)
        time.sleep(300)


# ---------------------------------------------------------------------------
# Kuechenscanner: Barcode gescannt -> ein Stueck ausbuchen
# Unbekannte oder leere Artikel landen als offene Scans in der App.
# ---------------------------------------------------------------------------
def take_from_group(S, g, n, who, t_ms):
    batches = sorted(((b, it) for it in g for b in it.get('batches') or [] if float(b.get('qty') or 0) > 0),
                     key=lambda x: x[0].get('mhd') or '9999-99-99')
    left, used = n, {}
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
            S['log'].append({'id': 'scan' + secrets.token_hex(5), 't': t_ms, 'itemId': it['id'], 'name': it['name'],
                             'menge': it.get('menge') or '', 'type': 'out',
                             'qty': sum(u['qty'] for u in used[it['id']]), 'who': who, 'used': used[it['id']]})
    return used


def scan_out(ean, device, t_ms):
    ean = re.sub(r'\s', '', str(ean or ''))[:64]
    if not ean:
        raise ValueError('kein Barcode')
    with lock:
        cur = load_state()
        S = cur.get('state')
        if not S:
            raise ValueError('kein Vorrat angelegt')
        hits = [it for it in S.get('items') or [] if (it.get('ean') or '').strip() == ean]
        res = {'ok': True}
        if hits:
            g = []
            for h in hits:
                for x in group_of(S, h):
                    if x not in g:
                        g.append(x)
            if sum(count(x) for x in g) > 0:
                used = take_from_group(S, g, 1, device, t_ms)
                name = next(x['name'] for x in g if x['id'] in used)
                res.update(status='out', msg='1× %s ausgebucht' % name)
            else:
                S.setdefault('openScans', []).append({'id': 'os' + secrets.token_hex(5), 't': t_ms, 'ean': ean,
                                                      'device': device, 'reason': 'leer', 'itemId': hits[0]['id']})
                res.update(status='open', msg='%s ist laut Vorrat leer' % hits[0]['name'])
        else:
            S.setdefault('openScans', []).append({'id': 'os' + secrets.token_hex(5), 't': t_ms, 'ean': ean,
                                                  'device': device, 'reason': 'unbekannt'})
            res.update(status='open', msg='Barcode unbekannt')
        daily_backup()
        new = {'rev': cur['rev'] + 1, 'saved': int(time.time()), 'state': S}
        write_atomic(STATE, json.dumps(new, ensure_ascii=False).encode())
    print('Scan %s von %s: %s' % (ean, device, res['msg']), flush=True)
    return res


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
        if name in ('kuechenscanner.py', 'kuechenscanner.service'):
            fp = os.path.join(APP_DIR, name)
            with open(fp, 'rb') as f:
                data = f.read()
            host = self.headers.get('Host') or 'localhost:8080'
            base = ('https://' if '.ts.net' in host else 'http://') + host
            data = data.replace(b'__VORRAT_URL__', base.encode())
            return self.send(200, data, 'text/plain; charset=utf-8', {'Cache-Control': 'no-cache'})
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
        if p == 'scan' and m == 'POST':
            req = json.loads(self.body() or b'{}')
            t_ms = req.get('t')
            t_ms = int(t_ms) if isinstance(t_ms, (int, float)) and t_ms > 1e12 else int(time.time() * 1000)
            return self.send(200, scan_out(req.get('ean'), str(req.get('device') or 'Scanner')[:40], t_ms))
        if p == 'angebote' and m == 'GET':
            c = off_cfg()
            r = off_results()
            r.update({'plz': c['plz'], 'enabled': c['enabled'], 'running': off_state['running'], 'last': c['last']})
            return self.send(200, r, extra={'Cache-Control': 'no-store'})
        if p == 'angebote/settings' and m == 'POST':
            req = json.loads(self.body() or b'{}')
            with off_lock:
                c = off_cfg()
                if 'plz' in req:
                    c['plz'] = re.sub(r'\D', '', str(req['plz']))[:5]
                if 'enabled' in req:
                    c['enabled'] = bool(req['enabled'])
                off_save(c)
            return self.send(200, {'ok': True})
        if p == 'angebote/run' and m == 'POST':
            if off_state['running']:
                return self.send(200, {'ok': True, 'running': True})
            threading.Thread(target=offers_run, kwargs={'force': True}, daemon=True).start()
            return self.send(200, {'ok': True, 'running': True})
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
    threading.Thread(target=offers_loop, daemon=True).start()
    ThreadingHTTPServer(('0.0.0.0', PORT), H).serve_forever()
