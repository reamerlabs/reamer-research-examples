"""ccxt_broker's orders: submit, cancel and wait, exits, the spot fee cap.

A group is a passive dict, one per entry intent (or per position for
modify_position's exits), kept in the ledger as a note: base, instrument,
side, qty, entry (the relay's order), filled, tp, sl, live {intent: client
id}, asked (exits the relay cancelled), done. The caller holds the broker's
lock.
"""
import time

import ccxt_sync as sync
from ccxt_caps import ENDED, CcxtError, amount, classify, px, to_update
from live_core import TERMINAL, apply_update, drop, next_cid, place, retire, track
from relay_codec import BUY, LIMIT, STOP, is_exit

TIF = {1: 'GTC', 2: 'IOC'}


def new_group(broker, base, instrument, entry_side, qty, entry, report):
    g = {'base': base, 'instrument': instrument, 'side': entry_side, 'qty': qty,
         'entry': entry, 'filled': 0.0 if entry else qty, 'tp': 0.0, 'sl': 0.0,
         'live': {}, 'asked': [], 'report': report, 'done': False}
    broker.groups[base] = g
    return g


def submit(broker, g, intent, kind, qty, price=None, params=None, scale=1.0):
    """create_order with a client id; None while the exchange has not confirmed it."""
    core, ex, sym = broker.core, broker.ex, g['instrument']
    side = broker.exit_side(g) if is_exit(intent) else g['side']
    cid = next_cid(core, intent)
    rec = track(core, cid, intent, sym, side, qty, report=g['report'], scale=scale)
    params = dict(params or {}, clientOrderId=cid)
    word = 'buy' if side == BUY else 'sell'
    try:
        o = place(core, rec, lambda: ex.create_order(sym, kind, word, qty, price, params),
                  lambda c: sync.lookup_cid(broker, sym, c), classify)
    except Exception as e:
        drop(core, rec)
        raise CcxtError(f'{type(e).__name__}: {e}') from e
    g['live'][intent] = cid
    if o is not None:
        apply_update(core, to_update(o, cid))
    broker.save(g)
    return o


def cancel_wait(broker, cids):
    """Cancel orders and wait until each has ended, taking any fill that
    came first. Their cancellations are not reported."""
    core = broker.core
    recs = [core.orders[c] for c in cids if c in core.orders]
    for rec in recs:
        retire(core, rec)
        if rec['venue_id']:
            try:
                broker.ex.cancel_order(rec['venue_id'], rec['instrument'])
            except Exception as e:
                if classify(e) == 'transient':
                    raise CcxtError(f'cancel {rec["venue_id"]}: {e}') from e
                # OrderNotFound and the like: it has already ended
    for rec in recs:
        if not rec['venue_id']:
            continue
        for _ in range(40):
            o = sync.fetch_one(broker, rec)
            if o is None:
                break
            sync.take(broker, o)
            if o.get('status') in ENDED:
                break
            time.sleep(0.25)
        else:
            raise CcxtError(f'order {rec["venue_id"]} did not cancel')


def entry_args(broker, g, qty):
    """(type, price, params) for create_order."""
    o, sym = g['entry'], g['instrument']
    params = {}
    if o['is_close'] and broker.cap(sym).derivative:
        params['reduceOnly'] = True
    if o['order_type'] == LIMIT:
        params['timeInForce'] = TIF[o['time_in_force']]
        return 'limit', px(broker.ex, sym, o['limit_price']), params
    if o['order_type'] == STOP:
        params['triggerPrice'] = px(broker.ex, sym, o['stop_price'])
    return 'market', None, params


def venue_cum(broker, intent):
    return (broker.core.intents.get(intent) or {}).get('cum', 0.0)


def exits_of(broker, g):
    """g's working exit records."""
    return [c for i, c in g['live'].items() if is_exit(i) and c in broker.core.orders
            and broker.core.orders[c]['status'] not in TERMINAL]


def submit_exits(broker, g):
    """Reduce-only exits at the exchange for what the position holds; this
    broker cancels the other when one fills (ccxt_broker._hook)."""
    sym = g['instrument']
    left = g['filled'] - venue_cum(broker, g['base'] + ':tp') - venue_cum(broker, g['base'] + ':sl')
    if g['done'] or left <= 0 or not (g['tp'] or g['sl']) or not broker.cap(sym).native_exits:
        return
    qty = amount(broker.ex, sym, left)
    if qty <= 0:
        return
    if g['tp']:
        submit(broker, g, g['base'] + ':tp', 'limit', qty, px(broker.ex, sym, g['tp']),
               {'reduceOnly': True})
    if g['sl']:
        submit(broker, g, g['base'] + ':sl', 'market', qty, None,
               {'reduceOnly': True, 'triggerPrice': px(broker.ex, sym, g['sl'])})


def resize_exits(broker, g):
    """Cancel g's resting exits and submit them again for what is held now."""
    cancel_wait(broker, exits_of(broker, g))
    g['live'] = {i: c for i, c in g['live'].items() if not is_exit(i)}
    broker.save(g)
    submit_exits(broker, g)


def replace_entry(broker, g):
    """Cancel the working entry and submit what is left at its new terms."""
    cid = g['live'].get(g['base'])
    if cid in broker.core.orders and broker.core.orders[cid]['status'] not in TERMINAL:
        cancel_wait(broker, [cid])
    left = g['qty'] - g['filled']
    if g['done'] or left <= 0:
        return
    qty = amount(broker.ex, g['instrument'], left)
    if qty > 0:
        kind, price, params = entry_args(broker, g, qty)
        submit(broker, g, g['base'], kind, qty, price, params)


def held(broker, sym, qty):
    """Spot fees can come out of the coin bought, so a sell of the whole
    position is capped at the free balance; its fill counts as the full
    quantity to the relay. Returns (qty, scale)."""
    try:
        free = float(((broker.ex.fetch_balance() or {}).get('free') or {})
                     .get(broker.cap(sym).base) or 0)
    except Exception:
        return qty, 1.0   # the exchange refuses the sell if it is short
    capped = amount(broker.ex, sym, free) if 0 < free < qty else qty
    return (capped, qty / capped) if 0 < capped < qty else (qty, 1.0)


def free_exits(broker, sym):
    """A close ends the instrument's groups; resting exits are cancelled first."""
    for g in broker.groups.values():
        if g['instrument'] == sym and not g['done']:
            exits = exits_of(broker, g)
            if exits:
                cancel_wait(broker, exits)
            g['done'] = True
            broker.save(g)
