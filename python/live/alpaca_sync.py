"""alpaca_broker's return path: Alpaca order records into live_core updates.

The trade_updates stream (alpaca_stream.py) is the fast path. This is the
reconcile under it, on live_core's reconcile thread:

- every 5 s (every second while the stream is down, and every tick without
  a stream) GET /v2/orders since the oldest unfinished order, the old poll;
- every tick, a lookup by client id of any order Alpaca never confirmed;
- in full, at start and after every reconnect, a GET of each order the
  ledger holds as working, so fills made while this process was away are
  reported;
- every 5 s, positions against the ledger (position drift).

A REST outage marks the broker's link down, and new orders are refused
until a call succeeds again.
"""
import datetime
import time

from alpaca_api import (ENDED, AlpacaDown, AlpacaError, AlpacaTimeout, is_crypto,
                        position_symbol, to_update)
from live_core import RECONCILE_S, apply_update, find, live_orders, track
from live_link import DISCONNECTED, READY
from live_reconcile import check_positions, link_changed
from relay_codec import is_exit

DRIFT_TOL = 0.005    # Alpaca's crypto fee comes out of the coin bought


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def norm(broker, x):
    """x as an update of one of this broker's records, or None."""
    core = broker.core
    rec = find(core, None, x.get('id'))
    if rec is None:
        rec = core.orders.get(x.get('client_order_id'))
        if rec is None or (rec['venue_id'] and rec['venue_id'] != x.get('id')):
            return None
    return to_update(x, rec['cid'])


def leg_intent(g, leg):
    return g['base'] + (':tp' if leg.get('type') == 'limit' else ':sl')


def adopt(broker, g, order, rec):
    """Apply order to rec and track its legs (bracket, OTO and OCO exits)."""
    core = broker.core
    apply_update(core, to_update(order, rec['cid']))
    for leg in order.get('legs') or []:
        cid = 'leg:' + leg['id']
        if cid not in core.orders:
            track(core, cid, leg_intent(g, leg), g['instrument'], broker.exit_side(g),
                  float(leg.get('qty') or 0), venue_id=leg['id'], report=g['report'])
        g['live'][leg_intent(g, leg)] = cid
        apply_update(core, to_update(leg, cid))
    broker.save(g)


def take(broker, order):
    """A top-level Alpaca order and its legs, applied if they are ours."""
    u = norm(broker, order)
    if u is None:
        return False
    rec = broker.core.orders[u['cid']]
    g = broker.group_of(rec['intent'])
    if g is not None and order.get('legs'):
        adopt(broker, g, order, rec)
    else:
        apply_update(broker.core, u)
        for leg in order.get('legs') or []:
            v = norm(broker, leg)
            if v is not None:
                apply_update(broker.core, v)
    return True


def on_stream(broker, order, event):
    """trade_updates: a leg comes as its own order, so look each one up."""
    with broker.core.lock:
        take(broker, order)
        broker.core.lock.notify_all()
    broker.flush()


def poll_orders(broker):
    t0 = utc_now() - datetime.timedelta(seconds=5)
    orders = broker.api.call('GET', '/v2/orders', params={
        'status': 'all', 'nested': 'true', 'limit': 500, 'direction': 'asc',
        'after': broker.since.strftime('%Y-%m-%dT%H:%M:%SZ')})
    with broker.core.lock:
        oldest = None
        for o in orders:
            ours = take(broker, o)
            if oldest is None and ours and any(
                    x['status'] not in ENDED for x in [o] + (o.get('legs') or [])):
                oldest = o['created_at']
        if oldest is None and len(orders) == 500:
            oldest = orders[-1]['created_at']
        if oldest is None:
            broker.since = max(broker.since, t0)
        else:
            t = datetime.datetime.fromisoformat(oldest[:19]).replace(tzinfo=datetime.timezone.utc)
            broker.since = t - datetime.timedelta(seconds=1)


def refresh(broker, everything):
    """GET each working order the ledger holds (everything), or only those
    Alpaca never confirmed, by client id."""
    with broker.core.lock:
        recs = [dict(r) for r in live_orders(broker.core)
                if everything or (r['status'] == 'unknown' and not r['venue_id'])]
    for rec in recs:
        try:
            if rec['venue_id']:
                x = broker.api.call('GET', f'/v2/orders/{rec["venue_id"]}', params={'nested': 'true'})
            else:
                x = broker.api.order_by_cid(rec['cid'])
        except (AlpacaDown, AlpacaTimeout):
            raise
        except AlpacaError:
            continue     # 404: the reconcile window or the give-up rule has it
        if x is None:
            continue
        with broker.core.lock:
            take(broker, x)
        broker.flush()


def venue_positions(broker):
    rows = broker.api.call('GET', '/v2/positions') or []
    with broker.core.lock:
        names = {position_symbol(r['instrument']): r['instrument']
                 for r in broker.core.orders.values()}
    out = {}
    for p in rows:
        q = abs(float(p.get('qty') or 0)) * (-1.0 if p.get('side') == 'short' else 1.0)
        out[names.get(p['symbol'], p['symbol'])] = q
    return out


def check(broker):
    venue = venue_positions(broker)
    with broker.core.lock:
        floors = {}
        for intent, sym, side, qty, px, at in broker.core.fills:
            if is_crypto(sym):
                floors[sym] = floors.get(sym, 0.0) + DRIFT_TOL * qty
    check_positions(broker.core, venue, tol=DRIFT_TOL, floors=floors)


def step(broker, full):
    """live_core's reconcile step: runs every tick, in full after a reconnect."""
    core = broker.core
    now = time.monotonic()
    stream_up = broker.stream is not None and broker.stream.link.state == READY
    try:
        if full or not stream_up or now - broker.last_poll >= broker.poll_s:
            broker.last_poll = now
            poll_orders(broker)
        refresh(broker, full)
        if broker.based and (full or now - broker.last_pos >= RECONCILE_S):
            broker.last_pos = now
            check(broker)
    except (AlpacaDown, AlpacaTimeout) as e:
        if core.state == READY:
            print(f'alpaca: link down ({e}); new orders are refused until Alpaca answers',
                  flush=True)
            link_changed(core, DISCONNECTED)
        return
    if core.state != READY:
        print('alpaca: link up', flush=True)
        link_changed(core, READY)


def exits_of(broker, g):
    """g's working exit records."""
    return [c for i, c in g['live'].items() if is_exit(i) and c in broker.core.orders
            and broker.core.orders[c]['status'] not in ('filled', 'cancelled', 'rejected',
                                                        'replaced')]
