"""ccxt_broker's return path: exchange order records into live_core updates.

- watch_orders (ccxt pro), when the exchange has it, on its own link thread
  with live_link's reconnect and backoff: the fast path;
- the reconcile, on live_core's reconcile thread: every `poll` seconds (5 s
  while watch_orders is up) the recent orders of each symbol with a working
  order, matched by order id or by client id;
- in full, at start and after every reconnect, a fetch of each order the
  ledger holds as working, so fills made while this process was away are
  reported;
- every 5 s, positions against the ledger (position drift).

A network error or a refused key marks the broker's link down, and new
orders are refused until the exchange answers again.
"""
import asyncio
import time

from ccxt_caps import classify, positions, to_update
from live_core import RECONCILE_S, apply_update, find, live_orders
from live_link import DISCONNECTED, READY, LinkFatal, new_link, start_link, touch
from live_reconcile import check_positions, link_changed
from relay_codec import BUY

LOOKBACK_S = 120.0


def norm(broker, x):
    """x as an update of one of this broker's records, or None."""
    core = broker.core
    rec = find(core, None, x.get('id'))
    if rec is None:
        rec = core.orders.get(x.get('clientOrderId'))
        if rec is None or (rec['venue_id'] and rec['venue_id'] != str(x.get('id'))):
            return None
    return to_update(x, rec['cid'])


def take(broker, x):
    u = norm(broker, x)
    if u is None:
        return False
    apply_update(broker.core, u)
    return True


def recent_orders(broker, sym, since_s):
    ex, has = broker.ex, broker.ex.has or {}
    since = int(since_s * 1000)
    if has.get('fetchOrders'):
        return list(ex.fetch_orders(sym, since) or [])
    out = list(ex.fetch_open_orders(sym) or [])
    if has.get('fetchClosedOrders'):
        out += ex.fetch_closed_orders(sym, since) or []
    if has.get('fetchCanceledOrders'):
        out += ex.fetch_canceled_orders(sym, since) or []
    return out


def lookup_cid(broker, sym, cid):
    """live_core.place()'s lookup: the order with client id cid, or None."""
    rec = broker.core.orders.get(cid)
    since = (rec['at'] if rec else time.time()) - LOOKBACK_S
    for x in recent_orders(broker, sym, since):
        if x.get('clientOrderId') == cid:
            return x
    return None


def fetch_one(broker, rec):
    ex = broker.ex
    if rec['venue_id'] and (ex.has or {}).get('fetchOrder'):
        try:
            return ex.fetch_order(rec['venue_id'], rec['instrument'])
        except Exception as e:
            if classify(e) in ('transient', 'fatal'):
                raise
            return None
    for x in recent_orders(broker, rec['instrument'], rec['at'] - LOOKBACK_S):
        if str(x.get('id')) == rec['venue_id'] or x.get('clientOrderId') == rec['cid']:
            return x
    return None


def apply_all(broker, xs):
    with broker.core.lock:
        for x in xs:
            take(broker, x)
        broker.core.lock.notify_all()
    broker.flush()


def poll(broker):
    with broker.core.lock:
        work = {}
        for r in live_orders(broker.core):
            work[r['instrument']] = min(work.get(r['instrument'], r['at']), r['at'])
    if not work:
        broker.ex.fetch_balance()   # a probe: an outage or a revoked key shows even when idle
    for sym, at in work.items():
        apply_all(broker, recent_orders(broker, sym, at - LOOKBACK_S))


def refresh(broker):
    """Each order the ledger holds as working, one by one."""
    with broker.core.lock:
        recs = [dict(r) for r in live_orders(broker.core)]
    for rec in recs:
        x = fetch_one(broker, rec)
        if x is not None:
            apply_all(broker, [x])


def venue_positions(broker):
    with broker.core.lock:
        syms = ({r['instrument'] for r in broker.core.orders.values()} | set(broker.core.base)
                | set(broker.caps_))
    by_kind = {}
    for sym in syms:
        try:
            by_kind.setdefault(broker.cap(sym).derivative, []).append(sym)
        except Exception:
            continue      # a ledger symbol the exchange no longer lists
    out = {}
    for derivative, names in by_kind.items():
        out.update(positions(broker.ex, names, derivative))
    return out


def check(broker):
    venue = venue_positions(broker)
    with broker.core.lock:
        floors = {}
        for intent, sym, side, qty, price, at in broker.core.fills:
            c = broker.caps_.get(sym)
            if c is not None and not c.derivative and side == BUY:
                floors[sym] = floors.get(sym, 0.0) + max(c.taker, 0.001) * qty
    check_positions(broker.core, venue, floors=floors)


def step(broker, full):
    """live_core's reconcile step: runs every tick, in full after a reconnect."""
    core, now = broker.core, time.monotonic()
    up = broker.watch is not None and broker.watch.state == READY
    try:
        if full:
            refresh(broker)
        if full or now - broker.last_poll >= (RECONCILE_S if up else broker.poll_s):
            broker.last_poll = now
            poll(broker)
        if broker.based and (full or now - broker.last_pos >= RECONCILE_S):
            broker.last_pos = now
            check(broker)
    except Exception as e:
        if classify(e) not in ('transient', 'fatal'):
            raise
        if core.state == READY:
            print(f'{core.venue}: link down ({type(e).__name__}: {e}); new orders are refused '
                  'until the exchange answers', flush=True)
            link_changed(core, DISCONNECTED)
        return
    if core.state != READY:
        print(f'{core.venue}: link up', flush=True)
        link_changed(core, READY)


def start_watch(broker, pro):
    """watch_orders on a link thread; each batch is applied as it comes."""
    link = new_link(f'{broker.core.venue} watch', heartbeat=3600.0, on_state=broker.on_watch)
    pending = {}

    def connect(link):
        return asyncio.new_event_loop()

    def serve(link, loop):
        try:
            while not link.stop.is_set():
                task = pending.get('task')
                if task is None:
                    task = pending['task'] = loop.create_task(pro.watch_orders())
                loop.run_until_complete(asyncio.wait([task], timeout=1.0))
                if not task.done():
                    continue
                pending.pop('task')
                try:
                    xs = task.result()
                except Exception as e:
                    if classify(e) == 'fatal':
                        raise LinkFatal(f'{type(e).__name__}: {e}') from e
                    raise
                touch(link)
                apply_all(broker, xs or [])
        finally:
            close(loop)     # on this thread: the loop is not safe to close from another

    def close(loop):
        task = pending.pop('task', None)
        try:
            if task is not None and not task.done():
                task.cancel()
                loop.run_until_complete(asyncio.wait([task], timeout=1.0))
            loop.run_until_complete(pro.close())
        finally:
            loop.close()

    start_link(link, connect, serve)
    return link
