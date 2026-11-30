"""The orders a live broker placed, on disk, so a restart picks up where it was.

One JSON line per change, flushed and fsynced before the call returns:

  {"k": "order", "cid": ..., "intent": ..., "instrument": ..., "side": 0,
   "venue_id": ..., "status": ..., "cum": ..., "avg": ..., "scale": 1.0,
   "retired": false, "at": <epoch s>}
  {"k": "note", "ns": "group", "key": ..., "v": {...}}   a broker's own state
  {"k": "meta", "n": 41}                                  the client id counter

The last line for a cid (or an ns/key) wins. open_ledger() reads the file
and rewrites it compacted, so it holds one line per order. No keys and no
account secrets are written; the account id is in the file name only.

Where: REAMER_LIVE_DIR, or %APPDATA%\\Reamer\\live on Windows, or
~/.reamer/live elsewhere.
"""
import json
import os
import re
import sys
import threading

ORDER_FIELDS = ('cid', 'intent', 'instrument', 'side', 'venue_id', 'status', 'cum', 'avg',
                'scale', 'retired', 'qty', 'at')


class Ledger:
    """Passive: the open file and what it held when opened."""

    def __init__(self):
        self.path = ''
        self.fh = None
        self.orders = {}
        self.notes = {}
        self.n = 0
        self.lock = threading.Lock()


def ledger_dir():
    if os.environ.get('REAMER_LIVE_DIR'):
        return os.environ['REAMER_LIVE_DIR']
    if sys.platform == 'win32' and os.environ.get('APPDATA'):
        return os.path.join(os.environ['APPDATA'], 'Reamer', 'live')
    return os.path.join(os.path.expanduser('~'), '.reamer', 'live')


def ledger_path(venue, account, directory=None):
    safe = re.sub(r'[^A-Za-z0-9_.-]', '_', f'{venue}-{account}') or 'live'
    return os.path.join(directory or ledger_dir(), safe + '.jsonl')


def _read(path, led):
    try:
        fh = open(path, encoding='utf-8')
    except FileNotFoundError:
        return
    with fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue    # a line cut short by a crash: the ones before it stand
            if r.get('k') == 'order' and r.get('cid'):
                led.orders[r['cid']] = {f: r.get(f) for f in ORDER_FIELDS}
            elif r.get('k') == 'note':
                led.notes[(r.get('ns'), r.get('key'))] = r.get('v')
            elif r.get('k') == 'meta':
                led.n = max(led.n, int(r.get('n') or 0))


def _line(fh, record):
    fh.write(json.dumps(record, separators=(',', ':')) + '\n')


def open_ledger(path):
    """Load path, rewrite it compacted, and keep it open for appends."""
    led = Ledger()
    led.path = path
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    _read(path, led)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        _line(fh, {'k': 'meta', 'n': led.n})
        for rec in led.orders.values():
            _line(fh, dict(rec, k='order'))
        for (ns, key), v in led.notes.items():
            if v is not None:
                _line(fh, {'k': 'note', 'ns': ns, 'key': key, 'v': v})
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    if hasattr(os, 'chmod'):
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    led.fh = open(path, 'a', encoding='utf-8')
    return led


def _append(led, record):
    with led.lock:
        if led.fh is None:
            return
        _line(led.fh, record)
        led.fh.flush()
        os.fsync(led.fh.fileno())


def write_order(led, rec):
    _append(led, dict({f: rec.get(f) for f in ORDER_FIELDS}, k='order'))


def write_note(led, ns, key, value):
    """A broker's own record, or None to drop it at the next compaction."""
    led.notes[(ns, key)] = value
    _append(led, {'k': 'note', 'ns': ns, 'key': key, 'v': value})


def write_counter(led, n):
    led.n = n
    _append(led, {'k': 'meta', 'n': n})


def close_ledger(led):
    with led.lock:
        if led.fh is not None:
            led.fh.flush()
            os.fsync(led.fh.fileno())
            led.fh.close()
            led.fh = None
