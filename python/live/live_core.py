"""What every live broker shares: order records, fills, reports, reconciliation.

A broker (alpaca_broker, ccxt_broker, ibkr_broker) maps relay messages to
venue orders and venue events to updates; this file does the rest, once, on
the patterns of Reamer Server's reference broker connector (cgo/broker.go):

- Updates from any source (a stream, a poll, a lookup) go through push()
  into a ring of 4096, the oldest dropped with one log line when it is full,
  and one dispatcher thread applies them. Reports are staged under the lock
  and written to the relay after it is released.
- apply_update(): a status moves only forward and only when the venue sent
  one; the cumulative fill never goes back, so a duplicate or replayed event
  changes nothing. Fills are reported cumulative per intent.
- place(): an order sent with a client id the broker chose; a timeout or a
  duplicate is answered by looking the client id up, never by sending again.
  An order the venue does not confirm is 'unknown' until the reconcile finds
  it, and rejected if it never does.
- live_reconcile.py asks the venue for its orders and positions every 5 s
  and in full after each reconnect, and flags drift.
- Every order is in live_ledger's file, so a restart reports missed fills.
  Limits and the real-money rule are in live_limits.py.

Updates are dicts: cid or venue_id, and any of status ('new', 'partial',
'filled', 'cancelled', 'rejected', 'replaced'), cum (venue quantity filled
so far), avg (average price of cum), last_px, reason.
"""
import collections
import hashlib
import threading
import time
import traceback

from live_ledger import (close_ledger, ledger_path, open_ledger, write_counter, write_note,
                         write_order)
from live_link import READY
from relay_codec import BUY, PARTIAL, FILLED, CANCELLED, REJECTED

RING_MAX = 4096
RECONCILE_S = 5.0
UNKNOWN_GIVE_UP_S = 120.0
EPS = 1e-12
RANK = {'unknown': 0, 'new': 1, 'partial': 2, 'filled': 3, 'cancelled': 3, 'rejected': 3,
        'replaced': 3}
TERMINAL = ('filled', 'cancelled', 'rejected', 'replaced')


class Core:
    """Passive state of one broker's orders."""

    def __init__(self):
        self.venue, self.account, self.live = '', '', False
        self.lock = threading.Condition(threading.RLock())
        self.ring = collections.deque()
        self.ring_cv = threading.Condition()
        self.ring_dropped = False
        self.orders, self.venue_ids, self.intents = {}, {}, {}
        self.report = None          # the receiver's report, for orders from the ledger
        self.unsent = []            # reports with nowhere to go yet
        self.staged, self.fills, self.limits, self.last_px = [], [], {}, {}
        self.hook = None            # broker: hook(rec, inc, px, prev_status) -> False hides a cancel
        self.state, self.on_link = READY, None
        self.base, self.session_pos, self.drift, self.drift_seen = {}, {}, {}, {}
        self.n, self.cid_style, self.ledger = 0, 'plain', None
        self.stop, self.resync, self.threads = threading.Event(), threading.Event(), []


def new_core(venue, account, live=False, limits=None, directory=None, cid_style='plain'):
    core = Core()
    core.venue, core.account, core.live, core.cid_style = venue, str(account), live, cid_style
    core.limits = limits or {}
    core.ledger = open_ledger(ledger_path(venue, account, directory))
    core.n = core.ledger.n
    for cid, rec in core.ledger.orders.items():
        rec = dict(rec, cum=float(rec.get('cum') or 0), avg=float(rec.get('avg') or 0),
                   scale=float(rec.get('scale') or 1), qty=float(rec.get('qty') or 0))
        core.orders[cid] = rec
        if rec.get('venue_id'):
            core.venue_ids[str(rec['venue_id'])] = cid
        meta = _intent(core, rec['intent'], rec['instrument'], rec['side'])
        meta['cum'] += rec['cum']
        meta['scale'] = rec['scale']
    _start(core, _dispatch_loop, 'dispatch')
    return core


def _start(core, fn, name, *args):
    t = threading.Thread(target=fn, args=(core,) + args, daemon=True,
                         name=f'{core.venue} {name}')
    t.start()
    core.threads.append(t)


def _intent(core, intent, instrument, side):
    return core.intents.setdefault(intent, {'cum': 0.0, 'scale': 1.0, 'instrument': instrument,
                                            'side': side, 'report': None})


def attach_report(core, report):
    """The receiver's report, used for orders no relay message names yet."""
    with core.lock:
        core.report, waiting, core.unsent = report, core.unsent, []
        core.staged.extend((report, args) for _, args in waiting)
    flush(core)


def note(core, ns, key, value):
    write_note(core.ledger, ns, key, value)


def notes(core, ns):
    return {k: v for (n, k), v in core.ledger.notes.items() if n == ns and v is not None}


# ---- orders ------------------------------------------------------------------
def next_cid(core, intent):
    core.n += 1
    write_counter(core.ledger, core.n)
    if core.cid_style == 'short':   # venues with 32-36 character ids
        return 'rr' + hashlib.sha1(f'{core.account}|{intent}~{core.n}'.encode()).hexdigest()[:22]
    return f'{intent}~{core.n}'


def track(core, cid, intent, instrument, side, qty=0.0, venue_id=None, report=None,
          status='unknown', scale=1.0):
    """A new order record. scale is the relay's quantity per venue quantity."""
    rec = {'cid': cid, 'intent': intent, 'instrument': instrument, 'side': side,
           'venue_id': str(venue_id) if venue_id else None, 'status': status, 'cum': 0.0,
           'avg': 0.0, 'scale': scale, 'retired': False, 'qty': float(qty), 'at': time.time()}
    core.orders[cid] = rec
    if venue_id:
        core.venue_ids[str(venue_id)] = cid
    meta = _intent(core, intent, instrument, side)
    meta['scale'] = scale
    if report is not None:
        meta['report'] = report
    write_order(core.ledger, rec)
    return rec


def drop(core, rec):
    """rec was refused before the venue took it: the caller reports that."""
    rec['status'], rec['retired'] = 'rejected', True
    write_order(core.ledger, rec)


def say(core, report, intent, instrument, side, status, cum=0.0, px=0.0, reason=''):
    """Stage a report for an intent that may have no order record."""
    args, rep = (intent, instrument, side, status, cum, px, reason), report or core.report
    (core.staged if rep else core.unsent).append((rep, args))


def bind(core, rec, venue_id):
    rec['venue_id'] = str(venue_id)
    core.venue_ids[str(venue_id)] = rec['cid']
    write_order(core.ledger, rec)


def find(core, cid=None, venue_id=None):
    if venue_id is not None and str(venue_id) in core.venue_ids:
        return core.orders.get(core.venue_ids[str(venue_id)])
    return core.orders.get(cid) if cid else None


def retire(core, rec):
    """The broker cancelled rec itself, to resubmit: its end is not reported."""
    rec['retired'] = True
    write_order(core.ledger, rec)


def intent_cum(core, intent):
    meta = core.intents.get(intent)
    return round(meta['cum'] * meta['scale'], 9) if meta else 0.0


def live_orders(core, instrument=None):
    return [r for r in core.orders.values() if r['status'] not in TERMINAL
            and (instrument is None or r['instrument'] == instrument)]


def position(core, instrument):
    return core.base.get(instrument, 0.0) + core.session_pos.get(instrument, 0.0)


def emit(core, intent, status, cum, px, reason=''):
    """Stage one OrderUpdate for the relay. flush() writes it."""
    meta = core.intents.get(intent) or {}
    rep = meta.get('report') or core.report
    args = (intent, meta.get('instrument', ''), meta.get('side', BUY), status, cum, px, reason)
    if rep is None:
        core.unsent.append((None, args))
    else:
        core.staged.append((rep, args))


def defer(core, fn):
    """Run fn() after the lock is released (a venue call a hook needs)."""
    core.staged.append((fn, None))


def flush(core):
    with core.lock:
        staged, core.staged = core.staged, []
    for fn, args in staged:
        guard(f'{core.venue} report', fn, *(args or ()))


def guard(what, fn, *args):
    """Call fn; a raise is logged, never fatal. Returns the exception or None."""
    try:
        fn(*args)
    except Exception as e:
        print(f'{what}: {type(e).__name__}: {e}', flush=True)
        traceback.print_exc()
        return e
    return None


# ---- updates -------------------------------------------------------------------
def push(core, update):
    with core.ring_cv:
        if len(core.ring) >= RING_MAX:
            core.ring.popleft()
            if not core.ring_dropped:
                core.ring_dropped = True
                print(f'{core.venue}: update ring full ({RING_MAX}); dropping the oldest, '
                      'the reconcile will catch up', flush=True)
        core.ring.append(update)
        core.ring_cv.notify()


def _dispatch_loop(core):
    while not core.stop.is_set():
        with core.ring_cv:
            if not core.ring:
                core.ring_dropped = False
                core.ring_cv.wait(0.25)
            batch = list(core.ring)
            core.ring.clear()
        if not batch:
            continue
        with core.lock:
            for u in batch:
                guard(f'{core.venue} update', apply_update, core, u)
            core.lock.notify_all()
        flush(core)


def wait_idle(core, timeout=5.0):
    """Block until every pushed update is applied (tests, and before close)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with core.ring_cv:
            if not core.ring:
                break
        time.sleep(0.01)
    time.sleep(0.02)
    flush(core)


def apply_update(core, u):
    """Apply one venue update to its order and stage the relay reports. The
    caller holds core.lock. Returns False for an order this broker never sent."""
    rec = find(core, u.get('cid'), u.get('venue_id'))
    if rec is None:
        return False
    if u.get('venue_id') and not rec['venue_id']:
        bind(core, rec, u['venue_id'])
    prev, inc, px = rec['status'], 0.0, 0.0
    cum = u.get('cum')
    if cum is not None and float(cum) > rec['cum'] + EPS:
        cum, avg = float(cum), float(u.get('avg') or 0)
        inc = cum - rec['cum']
        px = (avg * cum - rec['avg'] * rec['cum']) / inc if avg > 0 else 0.0
        if px <= 0:
            px = float(u.get('last_px') or avg or 0)
        rec['avg'] = avg if avg > 0 else (rec['avg'] * rec['cum'] + px * inc) / cum
        rec['cum'] = cum
        rec['last_px'] = px
    st = u.get('status')
    if st in RANK and prev not in TERMINAL and (RANK[st] > RANK[prev] or st == prev):
        rec['status'] = st
    if inc <= 0 and rec['status'] == prev:
        return True
    rec['at'] = time.time()
    write_order(core.ledger, rec)
    show_cancel = core.hook(rec, inc, px, prev) if core.hook else True
    intent, meta = rec['intent'], core.intents[rec['intent']]
    if inc > 0:
        meta['cum'] += inc
        sign = 1.0 if rec['side'] == BUY else -1.0
        core.session_pos[rec['instrument']] = core.session_pos.get(rec['instrument'], 0.0) + sign * inc
        core.fills.append((intent, rec['instrument'], rec['side'], inc, px, int(time.time())))
        emit(core, intent, FILLED if rec['status'] == 'filled' else PARTIAL,
             intent_cum(core, intent), px)
    elif rec['status'] == 'filled':     # filled status after its last fill: that fill's price
        emit(core, intent, FILLED, intent_cum(core, intent), rec.get('last_px') or rec['avg'])
    if rec['status'] != prev and not rec['retired']:
        if rec['status'] == 'cancelled' and show_cancel is not False:
            emit(core, intent, CANCELLED, intent_cum(core, intent), 0.0, u.get('reason', ''))
        elif rec['status'] == 'rejected':
            emit(core, intent, REJECTED, intent_cum(core, intent), 0.0,
                 u.get('reason') or f'{core.venue} rejected the order')
    return True


# ---- placing -------------------------------------------------------------------
def place(core, rec, send, lookup, classify):
    """send() the order; on a timeout or a duplicate, find it by client id.
    Returns the venue's order, or None when it is unconfirmed ('unknown')."""
    try:
        return send()
    except Exception as e:
        kind = classify(e)
        if kind not in ('transient', 'duplicate'):
            raise
        first = e
    for wait in (0.0, 0.5, 1.5):
        time.sleep(wait)
        try:
            found = lookup(rec['cid'])
        except Exception as e:
            if classify(e) != 'transient':
                raise
            found = None
        if found is not None:
            return found
    if classify(first) == 'duplicate':
        raise first
    rec['status'], rec['at'] = 'unknown', time.time()
    write_order(core.ledger, rec)
    print(f'{core.venue}: {rec["cid"]} not confirmed ({first}); the reconcile will find it',
          flush=True)
    return None


def expire_unknown(core, now=None):
    """An order the venue has not shown for UNKNOWN_GIVE_UP_S is rejected."""
    now = time.time() if now is None else now
    for rec in list(core.orders.values()):
        if rec['status'] == 'unknown' and now - rec['at'] >= UNKNOWN_GIVE_UP_S:
            apply_update(core, {'cid': rec['cid'], 'status': 'rejected',
                                'reason': f'{core.venue} never confirmed the order'})


def close_core(core):
    wait_idle(core, 2.0)
    core.stop.set()
    core.resync.set()
    for t in core.threads:
        if t is not threading.current_thread():
            t.join(5.0)
    flush(core)
    close_ledger(core.ledger)
