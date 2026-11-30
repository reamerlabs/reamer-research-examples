"""ibkr_broker's connection and return path.

ib_async runs on one asyncio loop, on the link thread: connect with a fixed
client id, then serve until TWS or IB Gateway goes away, with live_link's
backoff between tries (TWS's nightly restart is one of those). Any other
thread reaches IB through ib_call(), which runs the call on that loop and
waits for it, paced to 50 messages a second.

IB's events are the fast path, applied on the loop thread by pushing into
live_core's ring: orderStatusEvent for state, execDetailsEvent for fills
(by execId, so a repeat changes nothing), errorEvent for reasons and for
codes 1100/2110 (TWS lost IB) and 1101/1102 (it has them again). The
reconcile, on live_core's thread: in full after each connect, today's
executions, completed and open orders; every 5 s ib_async's own order list
and the account's positions against the ledger.
"""
import asyncio
import concurrent.futures
import inspect
import time

from ibkr_map import INFO, LINK_BACK, LINK_LOST, exec_update, to_update
from live_core import RECONCILE_S, push
from live_link import DISCONNECTED, READY, Bucket, new_link, start_link, take
from live_reconcile import check_positions, link_changed

CALL_S = 15.0
PACE_PER_S = 50


class IbDown(Exception):
    """TWS or IB Gateway is not there, or did not answer."""


def new_pace():
    return Bucket(PACE_PER_S, PACE_PER_S)


def ib_call(b, fn, *args):
    """fn(*args) on ib_async's loop (awaited if it is a coroutine)."""
    loop = b.loop
    if loop is None or b.link.state != READY:
        raise IbDown('IB link down')
    take(b.pace)

    async def run():
        r = fn(*args)
        return (await r) if inspect.isawaitable(r) else r

    fut = asyncio.run_coroutine_threadsafe(run(), loop)
    try:
        return fut.result(CALL_S)
    except concurrent.futures.TimeoutError:
        fut.cancel()
        raise IbDown(f'IB did not answer in {CALL_S:g} s') from None


def start_ib_link(b, host, port, client_id, timeout):
    b.link = new_link(f'ibkr {host}:{port}', heartbeat=3600.0, on_state=b.on_link_state)

    def connect(link):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(b.ib.connectAsync(host, port, clientId=client_id,
                                                      timeout=timeout))
        except BaseException:
            loop.close()
            raise
        b.loop = loop
        return loop

    def serve(link, loop):
        try:
            loop.run_until_complete(_watch(b, link))
        finally:
            b.loop = None
            try:
                b.ib.disconnect()
            except Exception:
                pass
            loop.close()

    start_link(b.link, connect, serve)


async def _watch(b, link):
    while not link.stop.is_set() and b.ib.isConnected():
        await asyncio.sleep(0.1)
    if not link.stop.is_set():
        link.last_error = 'TWS or IB Gateway closed the connection'


# ---- events (on the loop thread: they only push) ------------------------------
def on_status(b, trade):
    cid = trade.order.orderRef
    if b.core is None or cid not in b.core.orders:
        return
    u = to_update(trade, b.reasons.get(trade.order.orderId, ''))
    if u.get('status') == 'cancelled' and trade.order.orderId in b.reasons:
        u['status'] = 'rejected'      # IB refused it (error 201 and the like)
    push(b.core, u)


def add_exec(b, cid, execution):
    if b.core is None or cid not in b.core.orders:
        return
    with b.exec_lock:
        seen = b.execs.setdefault(cid, {})
        seen[execution.execId] = (float(execution.shares), float(execution.price))
        u = exec_update(cid, seen)
    qty = b.core.orders[cid].get('qty') or 0
    if qty and u['cum'] >= qty - 1e-9:
        u['status'] = 'filled'        # the execution can come before IB's Filled status
    push(b.core, u)


def on_exec(b, trade, fill):
    add_exec(b, fill.execution.orderRef or trade.order.orderRef, fill.execution)


def on_error(b, req_id, code, text, *rest):
    if b.core is None:
        return
    if code in LINK_LOST:
        if b.core.state == READY:
            print(f'ibkr: link down (IB {code}: {text}); new orders are refused', flush=True)
            link_changed(b.core, DISCONNECTED)
    elif code in LINK_BACK:
        print(f'ibkr: link up (IB {code})', flush=True)
        link_changed(b.core, READY)
    elif code not in INFO and req_id and req_id > 0:
        b.reasons[req_id] = f'IB {code}: {text}'


# ---- reconcile (on live_core's thread) -----------------------------------------
def resync(b):
    """Today's executions, completed and open orders, after each connect."""
    for f in ib_call(b, b.ib.reqExecutionsAsync) or []:
        add_exec(b, f.execution.orderRef, f.execution)
    done = ib_call(b, b.ib.reqCompletedOrdersAsync, True) or []
    for t in list(done) + list(ib_call(b, b.ib.openTrades) or []):
        on_status(b, t)


def venue_positions(b):
    with b.core.lock:
        syms = {r['instrument'] for r in b.core.orders.values()} | set(b.core.base)
    for sym in syms:
        try:
            b.contract_of(sym)
        except Exception:
            continue
    out = {}
    for p in ib_call(b, b.ib.positions, b.account) or []:
        sym = b.by_conid.get(p.contract.conId)
        if sym is not None:
            out[sym] = out.get(sym, 0.0) + float(p.position)
    return out


def step(b, full):
    """live_core's reconcile step: runs every tick, in full after a reconnect."""
    if b.link.state != READY:
        return
    now = time.monotonic()
    try:
        if full:
            resync(b)
        if full or now - b.last_poll >= RECONCILE_S:
            b.last_poll = now
            for t in ib_call(b, b.ib.trades) or []:
                on_status(b, t)       # an event this process missed
            if b.based:
                check_positions(b.core, venue_positions(b))
    except IbDown:
        return
