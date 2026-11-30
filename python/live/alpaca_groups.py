"""alpaca_broker's order groups: an entry with its exits, as Alpaca holds them.

A group is a passive dict, one per entry intent (or per position for
modify_position's exits), kept in the ledger as a note so a restart knows
it: base, instrument, side, qty, entry (the relay's order), filled, tp, sl,
live {intent: client id}, asked (exits the relay cancelled), done. The
caller holds the broker's lock.
"""
import time

import alpaca_sync as sync
from alpaca_api import ENDED, AlpacaError, classify, is_crypto, num, position_symbol, price
from live_core import TERMINAL, drop, next_cid, place, retire, track
from relay_codec import BUY, MARKET, LIMIT, STOP, is_exit

TIF = {1: 'gtc', 2: 'ioc'}
TYPE = {MARKET: 'market', LIMIT: 'limit', STOP: 'stop'}


def new_group(broker, base, instrument, entry_side, qty, entry, report):
    g = {'base': base, 'instrument': instrument, 'side': entry_side, 'qty': qty,
         'entry': entry, 'filled': 0.0 if entry else qty, 'tp': 0.0, 'sl': 0.0,
         'live': {}, 'asked': [], 'report': report, 'done': False}
    broker.groups[base] = g
    return g


def submit(broker, g, intent, body, scale=1.0):
    """POST one order (with its legs); None while Alpaca has not confirmed it."""
    core = broker.core
    cid = next_cid(core, intent)
    side = broker.exit_side(g) if is_exit(intent) else g['side']
    rec = track(core, cid, intent, g['instrument'], side, float(body['qty']),
                report=g['report'], scale=scale)
    body = dict(body, symbol=g['instrument'], client_order_id=cid)
    try:
        order = place(core, rec, lambda: broker.api.call('POST', '/v2/orders', body),
                      broker.api.order_by_cid, classify)
    except AlpacaError:
        drop(core, rec)
        raise
    g['live'][intent] = cid
    if order is not None:
        sync.adopt(broker, g, order, rec)
    broker.save(g)
    return order


def cancel_wait(broker, cids):
    """Cancel orders and wait until each has ended, taking any fill that
    came first. Their cancellations are not reported."""
    recs = [broker.core.orders[c] for c in cids if c in broker.core.orders]
    for rec in recs:
        retire(broker.core, rec)
        if rec['venue_id']:
            try:
                broker.api.call('DELETE', f'/v2/orders/{rec["venue_id"]}')
            except AlpacaError:
                pass   # already ended, or cancelled with its group
    for rec in recs:
        if not rec['venue_id']:
            continue
        for _ in range(40):
            o = broker.api.call('GET', f'/v2/orders/{rec["venue_id"]}', params={'nested': 'true'})
            sync.take(broker, o)
            if o['status'] in ENDED:
                break
            time.sleep(0.25)
        else:
            raise AlpacaError(f'Alpaca order {rec["venue_id"]} did not cancel')


def entry_body(g, qty):
    o, sym = g['entry'], g['instrument']
    body = {'side': 'buy' if o['side'] == BUY else 'sell', 'type': TYPE[o['order_type']],
            'qty': num(qty), 'time_in_force': TIF[o['time_in_force']]}
    if o['order_type'] == LIMIT:
        body['limit_price'] = price(sym, o['limit_price'])
    if o['order_type'] == STOP:
        body['stop_price'] = price(sym, o['stop_price'])
    if not is_crypto(sym) and qty != int(qty):
        body['time_in_force'] = 'day'   # fractional: market, day only
    if not is_crypto(sym) and (g['tp'] or g['sl']):
        body['order_class'] = 'bracket' if g['tp'] and g['sl'] else 'oto'
        if g['tp']:
            body['take_profit'] = {'limit_price': price(sym, g['tp'])}
        if g['sl']:
            body['stop_loss'] = {'stop_price': price(sym, g['sl'])}
    return body


def venue_cum(broker, intent):
    return (broker.core.intents.get(intent) or {}).get('cum', 0.0)


def submit_exits(broker, g):
    """A position's exits at Alpaca: OCO, one limit or one stop. Crypto
    exits stay here and fire from mark()."""
    qty = g['filled'] - venue_cum(broker, g['base'] + ':tp') - venue_cum(broker, g['base'] + ':sl')
    if is_crypto(g['instrument']) or qty <= 0 or not (g['tp'] or g['sl']):
        return
    sym = g['instrument']
    body = {'side': 'buy' if broker.exit_side(g) == BUY else 'sell', 'qty': num(qty),
            'time_in_force': 'gtc'}
    if g['tp'] and g['sl']:
        body.update(type='limit', order_class='oco',
                    take_profit={'limit_price': price(sym, g['tp'])},
                    stop_loss={'stop_price': price(sym, g['sl'])})
        submit(broker, g, g['base'] + ':tp', body)
    elif g['tp']:
        submit(broker, g, g['base'] + ':tp', dict(body, type='limit', limit_price=price(sym, g['tp'])))
    else:
        submit(broker, g, g['base'] + ':sl', dict(body, type='stop', stop_price=price(sym, g['sl'])))


def regroup(broker, g):
    """Cancel the group at Alpaca and submit what is left of it."""
    cancel_wait(broker, [c for c in g['live'].values() if c in broker.core.orders
                         and broker.core.orders[c]['status'] not in TERMINAL])
    g['live'] = {}
    broker.save(g)
    if g['done']:
        return
    if g['entry'] is not None:
        left = g['qty'] - g['filled']
        if left > 0:
            submit(broker, g, g['base'], entry_body(g, left))
    if g['filled'] > 0:
        submit_exits(broker, g)


def held(broker, sym, qty):
    """Alpaca takes its crypto fee in the coin bought, so a sell of the
    whole position is capped at what the account holds; its fill counts as
    the full quantity to the relay. Returns (qty, scale)."""
    try:
        have = float(broker.api.call('GET', f'/v2/positions/{position_symbol(sym)}')['qty_available'])
    except AlpacaError:
        return qty, 1.0   # no position: Alpaca refuses the sell, as it should
    if 0 < have < qty:
        return have, qty / have
    return qty, 1.0


def free_exits(broker, sym):
    """A close needs the shares the instrument's resting exits hold."""
    for g in broker.groups.values():
        if g['instrument'] == sym and not g['done']:
            exits = sync.exits_of(broker, g)
            if exits:
                cancel_wait(broker, exits)
                g['done'] = True
                broker.save(g)
