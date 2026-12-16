#!/usr/bin/env python3
"""Kuechenscanner fuer die Vorrats-App (laeuft auf dem Raspberry Pi Zero).

Liest den USB-Barcodescanner direkt aus (er tippt wie eine Tastatur) und
schickt jeden Barcode an den Vorrats-Server auf dem grossen Pi. Dort wird
ein Stueck ausgebucht. Ist der Server gerade nicht erreichbar, bleiben die
Scans in einer Warteschlange und werden spaeter nachgeschickt.
"""
import json, os, threading, time, urllib.request
import evdev
from evdev import ecodes as E

URL = os.environ.get('VORRAT_URL', '__VORRAT_URL__').rstrip('/') + '/api/scan'
DEVICE = os.environ.get('SCANNER_NAME', 'Scanner Küche')
QUEUE = '/var/lib/kuechenscanner/warteschlange.json'
LED = '/sys/class/leds/ACT/brightness'

DIGITS = {getattr(E, 'KEY_%d' % i): str(i) for i in range(10)}
DIGITS.update({getattr(E, 'KEY_KP%d' % i): str(i) for i in range(10)})
LETTERS = {getattr(E, 'KEY_' + c): c for c in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'}
ENTER = {E.KEY_ENTER, E.KEY_KPENTER}
lock = threading.Lock()
wake = threading.Event()


def log(*a):
    print(*a, flush=True)


def led(pattern):
    """Gruene LED am Pi kurz blinken lassen (falls erlaubt)."""
    try:
        for on, off in pattern:
            open(LED, 'w').write('1'); time.sleep(on)
            open(LED, 'w').write('0'); time.sleep(off)
    except Exception:
        pass


def load_queue():
    try:
        with open(QUEUE) as f:
            return json.load(f)
    except Exception:
        return []


def save_queue(q):
    os.makedirs(os.path.dirname(QUEUE), exist_ok=True)
    tmp = QUEUE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(q, f)
    os.replace(tmp, QUEUE)


def sender():
    """Schickt die Warteschlange an den Server, bei Fehlern spaeter erneut."""
    while True:
        wake.wait(15)
        wake.clear()
        while True:
            with lock:
                q = load_queue()
            if not q:
                break
            item = q[0]
            try:
                req = urllib.request.Request(URL, data=json.dumps(item).encode(),
                                             headers={'Content-Type': 'application/json'}, method='POST')
                with urllib.request.urlopen(req, timeout=15) as r:
                    res = json.loads(r.read().decode() or '{}')
                log('gesendet', item['ean'], '->', res.get('msg'))
                led([(0.08, 0.08)] * 2 if res.get('status') == 'out' else [(0.6, 0.2)])
            except Exception as e:
                log('Server nicht erreichbar, neuer Versuch spaeter:', e)
                led([(0.05, 0.05)] * 5)
                break
            with lock:
                q = load_queue()
                if q and q[0] == item:
                    q.pop(0)
                    save_queue(q)


def find_scanner():
    for path in evdev.list_devices():
        d = evdev.InputDevice(path)
        keys = d.capabilities().get(E.EV_KEY, [])
        if E.KEY_ENTER in keys and E.KEY_1 in keys:
            return d
    return None


def read_loop():
    while True:
        dev = find_scanner()
        if not dev:
            time.sleep(3)
            continue
        log('Scanner gefunden:', dev.name)
        try:
            dev.grab()  # Eingaben nur fuer uns, nicht fuer die Konsole
        except Exception:
            pass
        buf = ''
        try:
            for ev in dev.read_loop():
                if ev.type != E.EV_KEY or ev.value != 1:
                    continue
                if ev.code in ENTER:
                    code = buf.strip()
                    buf = ''
                    if len(code) >= 6:
                        with lock:
                            q = load_queue()
                            q.append({'ean': code, 'device': DEVICE, 't': int(time.time() * 1000)})
                            save_queue(q)
                        log('gescannt', code)
                        wake.set()
                elif ev.code in DIGITS:
                    buf += DIGITS[ev.code]
                elif ev.code in LETTERS:
                    buf += LETTERS[ev.code]
        except OSError:
            log('Scanner getrennt, warte auf ihn ...')
            time.sleep(2)


if __name__ == '__main__':
    log('Kuechenscanner startet, Server:', URL)
    threading.Thread(target=sender, daemon=True).start()
    wake.set()
    read_loop()
