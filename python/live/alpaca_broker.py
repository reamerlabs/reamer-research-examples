"""Alpaca paper trading behind the relay: a broker for relay_receiver.Receiver.

on_bar's orders go to your Alpaca paper account and its fills come back to
rr.Relay as positions. Standard library only; paper-api.alpaca.markets only.

    from relay_receiver import Receiver
    from relay_transport import default_address
    from alpaca_broker import AlpacaPaperBroker

    broker = AlpacaPaperBroker()   # ALPACA_API_KEY_ID, ALPACA_API_SECRET_KEY
    with broker, Receiver(default_address('reamer-live'), broker) as receiver, \
            rr.Relay(receiver.address, ['SPY']) as relay:
        ...   # on each closed bar: broker.mark('SPY', bar), then relay.send(...)

Stocks and ETFs: an entry with a take profit and a stop loss is a bracket
order (with one of them, OTO), so Alpaca holds the exits; modify_position's
exits are an OCO order, or one limit or stop. A change Alpaca cannot make in
place cancels the group and submits what is left. A close first cancels the
instrument's resting exits, which hold the shares.

Crypto (BTC/USD): Alpaca has no stop, bracket or OCO crypto orders and no
crypto shorts. Stop entries are refused; the exits fire from the bars passed
to mark(), the stop first, as market orders.

Fills are polled every second. gtc and ioc map to Alpaca's; good-till-date
is refused. Orders and positions stay in the account when the program stops.
"""
import datetime
import os
import threading
import time

from alpaca_api import PAPER_URL, ENDED, GONE, AlpacaClient, AlpacaError, is_crypto, num, price
from relay_receiver import BUY, SELL, MARKET, LIMIT, STOP
from relay_receiver import NEW, PARTIAL, FILLED, CANCELLED, REJECTED, is_exit

TIF = {1: 'gtc', 2: 'ioc'}
TYPE = {MARKET: 'market', LIMIT: 'limit', STOP: 'stop'}


class AlpacaPaperBroker:
    """Keys default to ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY. fills
    lists Alpaca's fills as (intent_id, instrument, side, qty, price, epoch
    s); account is Alpaca's account record at start."""

    def __init__(self, api_key_id=None, api_secret_key=None, base_url=PAPER_URL, poll=1.0):
        key_id = api_key_id or os.environ.get('ALPACA_API_KEY_ID')
        secret = api_secret_key or os.environ.get('ALPACA_API_SECRET_KEY')
        if not key_id or not secret:
            raise ValueError('No Alpaca paper keys: pass api_key_id= and api_secret_key=, '
                             'or set ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY')
        self._api, self._poll_s = AlpacaClient(key_id, secret, base_url), poll
        self._lock = threading.Condition(threading.RLock())
        self.received = 0
        self.fills = []
        self._groups = {}     # entry intent id, or a position's exit base -> group
        self._ids = {}        # Alpaca order id -> intent id
        self._seen = {}       # Alpaca order id -> (status, filled qty, average price)
        self._cum = {}        # intent id -> filled qty over all its Alpaca orders
        self._retired = set() # Alpaca ids this broker cancelled to resubmit
        self._asked = set()   # exits the relay cancelled
        self._scale = {}      # crypto intent id -> the relay's qty per Alpaca qty
        self._n = 0
        self._since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)
        self.account = self._api.call('GET', '/v2/account')
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()

    def _submit(self, g, intent, body):
        """POST one order (with its legs), mapped back to intent ids."""
        self._n += 1
        cid = f'{intent}~{self._n}'
        body = dict(body, symbol=g['instrument'], client_order_id=cid)
        try:
            order = self._api.call('POST', '/v2/orders', body)
        except AlpacaError as e:
            if 'unique' not in str(e):
                raise
            order = self._api.call('GET', '/v2/orders:by_client_order_id', params={'client_order_id': cid})
        self._map(g, order, intent)
        for leg in order.get('legs') or []:
            self._map(g, leg, g['base'] + (':tp' if leg.get('type') == 'limit' else ':sl'))
        return order

    def _map(self, g, order, intent):
        self._ids[order['id']] = intent
        g['live'][intent] = order['id']
        self._seen.setdefault(order['id'], ('new', 0.0, 0.0))

    def _cancel_wait(self, ids):
        """Cancel Alpaca orders and wait until each has ended, taking any
        fill that came first. Their cancellations are not reported."""
        self._retired.update(ids)
        for oid in ids:
            try:
                self._api.call('DELETE', f'/v2/orders/{oid}')
            except AlpacaError:
                pass   # already ended, or cancelled with its group
        for oid in ids:
            for _ in range(40):
                o = self._api.call('GET', f'/v2/orders/{oid}', params={'nested': 'true'})
                for x in [o] + (o.get('legs') or []):
                    self._update(x)
                if o['status'] in ENDED:
                    break
                time.sleep(0.25)
            else:
                raise AlpacaError(f'Alpaca order {oid} did not cancel')

    # ---- groups ----------------------------------------------------------
    def _group(self, base, instrument, entry_side, qty, entry, report):
        g = {'base': base, 'instrument': instrument, 'side': entry_side, 'qty': qty,
             'entry': entry, 'filled': 0.0 if entry else qty, 'tp': 0.0, 'sl': 0.0,
             'live': {}, 'report': report, 'done': False}
        self._groups[base] = g
        return g

    def _exit_side(self, g): return SELL if g['side'] == BUY else BUY

    def _entry_body(self, g, qty):
        o = g['entry']
        body = {'side': 'buy' if o['side'] == BUY else 'sell', 'type': TYPE[o['order_type']],
                'qty': num(qty), 'time_in_force': TIF[o['time_in_force']]}
        if o['order_type'] == LIMIT:
            body['limit_price'] = price(g['instrument'], o['limit_price'])
        if o['order_type'] == STOP:
            body['stop_price'] = price(g['instrument'], o['stop_price'])
        if not is_crypto(g['instrument']) and (g['tp'] or g['sl']):
            body['order_class'] = 'bracket' if g['tp'] and g['sl'] else 'oto'
            if g['tp']:
                body['take_profit'] = {'limit_price': price(g['instrument'], g['tp'])}
            if g['sl']:
                body['stop_loss'] = {'stop_price': price(g['instrument'], g['sl'])}
        return body

    def _submit_exits(self, g):
        """A position's exits at Alpaca: OCO, one limit or one stop. Crypto
        exits stay here and fire from mark()."""
        qty = g['filled'] - self._cum.get(g['base'] + ':tp', 0) - self._cum.get(g['base'] + ':sl', 0)
        if is_crypto(g['instrument']) or qty <= 0 or not (g['tp'] or g['sl']):
            return
        sym = g['instrument']
        body = {'side': 'buy' if self._exit_side(g) == BUY else 'sell', 'qty': num(qty),
                'time_in_force': 'gtc'}
        if g['tp'] and g['sl']:
            body.update(type='limit', order_class='oco',
                        take_profit={'limit_price': price(sym, g['tp'])},
                        stop_loss={'stop_price': price(sym, g['sl'])})
            self._submit(g, g['base'] + ':tp', body)
        elif g['tp']:
            self._submit(g, g['base'] + ':tp', dict(body, type='limit', limit_price=price(sym, g['tp'])))
        else:
            self._submit(g, g['base'] + ':sl', dict(body, type='stop', stop_price=price(sym, g['sl'])))

    def _regroup(self, g):
        """Cancel the group at Alpaca and submit what is left of it."""
        self._cancel_wait([oid for oid in g['live'].values()
                           if self._seen.get(oid, ('',))[0] not in ENDED])
        g['live'] = {}
        if g['done']:
            return
        if g['entry'] is not None:
            left = g['qty'] - g['filled']
            if left > 0:
                self._submit(g, g['base'], self._entry_body(g, left))
        if g['filled'] > 0:
            self._submit_exits(g)

    # ---- relay messages --------------------------------------------------
    def _handled(self):
        self.received += 1
        self._lock.notify_all()

    def on_order(self, o, report):
        with self._lock:
            iid, sym = o['intent_id'], o['instrument']
            try:
                if o['time_in_force'] not in TIF:
                    raise AlpacaError('Alpaca has no good-till-date orders; use gtc or ioc')
                if is_exit(iid):
                    self._on_exit(o, report)
                else:
                    if is_crypto(sym) and o['order_type'] == STOP:
                        raise AlpacaError('Alpaca has no stop orders for crypto')
                    if o['is_close'] and not is_crypto(sym):
                        self._free_exits(sym)
                    g = self._group(iid, sym, o['side'], o['quantity'], o, report)
                    g['tp'], g['sl'] = o['take_profit'], o['stop_loss']
                    qty = o['quantity']
                    if is_crypto(sym) and o['side'] == SELL:
                        qty = self._held(iid, sym, qty)
                    self._submit(g, iid, self._entry_body(g, qty))
                    report(iid, sym, o['side'], NEW, 0.0, 0.0)
            except AlpacaError as e:
                report(iid, sym, o['side'], REJECTED, 0.0, 0.0, reason=str(e))
            self._handled()

    def _on_exit(self, o, report):
        """An exit modify_position places on an open position: held until its
        one-cancels-other partner arrives, then sent with it."""
        base, level = o['intent_id'][:-3], o['intent_id'][-2:]
        g = self._groups.get(base)
        if g is None or g['entry'] is not None:
            entry_side = SELL if o['side'] == BUY else BUY
            g = self._group(base, o['instrument'], entry_side, o['quantity'], None, report)
        g[level] = o['limit_price'] if o['order_type'] == LIMIT else o['stop_price']
        partner = o.get('linked_intent_id')
        if partner and not g[partner[-2:]]:
            return   # its partner is the next message
        self._submit_exits(g)

    def _held(self, intent, sym, qty):
        """Alpaca takes its crypto fee in the coin bought, so a sell of the
        whole position is capped at what the account holds; its fill counts
        as the full quantity to the relay."""
        try:
            held = float(self._api.call('GET', f'/v2/positions/{sym.replace("/", "")}')['qty_available'])
        except AlpacaError:
            return qty   # no position: Alpaca refuses the sell, as it should
        if 0 < held < qty:
            self._scale[intent] = qty / held
            return held
        return qty

    def _free_exits(self, sym):
        """A close needs the shares the instrument's resting exits hold."""
        for g in self._groups.values():
            if g['instrument'] == sym and not g['done']:
                exits = [oid for i, oid in g['live'].items() if is_exit(i)
                         and self._seen.get(oid, ('',))[0] not in ENDED]
                if exits:
                    self._cancel_wait(exits)
                    g['done'] = True

    def on_cancel(self, c, report):
        with self._lock:
            t = c['target_order_id']
            base = t[:-3] if is_exit(t) else t
            g = self._groups.get(base)
            try:
                if g is not None and is_exit(t):
                    self._asked.add(t)
                    active = g['filled'] > 0 and g[t[-2:]]
                    g[t[-2:]] = 0.0
                    if not is_crypto(g['instrument']):
                        self._regroup(g)
                    if active:
                        report(t, g['instrument'], self._exit_side(g), CANCELLED,
                               self._cum.get(t, 0.0), 0.0)
                elif g is not None and g['live'].get(t):
                    self._api.call('DELETE', f'/v2/orders/{g["live"][t]}')
            except AlpacaError as e:
                print(f'alpaca: cancel {t}: {e}', flush=True)
            self._handled()

    def on_replace(self, r, report):
        with self._lock:
            t = r['target_order_id']
            base = t[:-3] if is_exit(t) else t
            g = self._groups.get(base)
            try:
                if g is not None:
                    self._replace(g, t, r)
                    side = self._exit_side(g) if is_exit(t) else g['side']
                    report(t, g['instrument'], side, NEW, self._cum.get(t, 0.0), 0.0)
            except AlpacaError as e:
                print(f'alpaca: replace {t}: {e}', flush=True)
            self._handled()

    def _replace(self, g, t, r):
        sym = g['instrument']
        if is_exit(t):
            level = t[-2:]
            g[level] = r['limit_price'] or r['stop_price'] or g[level]
            oid = g['live'].get(t)
            if is_crypto(sym) or not oid:
                return
            field = 'limit_price' if level == 'tp' else 'stop_price'
            try:
                new = self._api.call('PATCH', f'/v2/orders/{oid}', {field: price(sym, g[level])})
                self._retired.add(oid)
                self._map(g, new, t)
            except AlpacaError:
                self._regroup(g)   # OTO legs cannot be replaced
            return
        o = g['entry']
        if r['quantity'] > 0:
            g['qty'] = o['quantity'] = r['quantity']
        for f in ('limit_price', 'stop_price'):
            if r[f]:
                o[f] = r[f]
        g['tp'], g['sl'] = r['take_profit'] or g['tp'], r['stop_loss'] or g['sl']
        if not is_crypto(sym) or g['live'].get(t):
            self._regroup(g)

    # ---- bars and fills ----------------------------------------------------
    def wait_for(self, count, timeout=30.0):
        """Block until count relay messages have been handled."""
        with self._lock:
            if not self._lock.wait_for(lambda: self.received >= count, timeout):
                raise TimeoutError(f'{self.received} of {count} relay messages handled')

    def mark(self, instrument, bar):
        """Fire crypto take profits and stop losses this bar reaches, the stop
        first. Stocks' exits rest at Alpaca, so this does nothing for them."""
        if not is_crypto(instrument):
            return
        with self._lock:
            for g in list(self._groups.values()):
                if g['instrument'] != instrument or g['done'] or g['filled'] <= 0:
                    continue
                long = g['side'] == BUY
                hit_sl = g['sl'] and (bar['low'] <= g['sl'] if long else bar['high'] >= g['sl'])
                hit_tp = g['tp'] and (bar['high'] >= g['tp'] if long else bar['low'] <= g['tp'])
                if not (hit_sl or hit_tp):
                    continue
                g['done'] = True
                intent = g['base'] + (':sl' if hit_sl else ':tp')
                body = {'side': 'sell' if long else 'buy', 'type': 'market', 'time_in_force': 'gtc',
                        'qty': num(self._held(intent, instrument, g['filled']) if long else g['filled'])}
                try:
                    self._submit(g, intent, body)
                except AlpacaError as e:
                    g['report'](intent, instrument, self._exit_side(g), REJECTED, 0.0, 0.0,
                                reason=str(e))

    def _update(self, x):
        intent = self._ids.get(x['id'])
        if intent is None:
            return
        st = x['status']
        filled = float(x.get('filled_qty') or 0)
        avg = float(x.get('filled_avg_price') or 0)
        prev = self._seen.get(x['id'], ('new', 0.0, 0.0))
        if (st, filled) == prev[:2]:
            return
        self._seen[x['id']] = (st, filled, avg)
        base = intent[:-3] if is_exit(intent) else intent
        g = self._groups[base]
        side = self._exit_side(g) if is_exit(intent) else g['side']
        sym, report = g['instrument'], g['report']
        inc = filled - prev[1]
        if inc > 0:
            px = (avg * filled - prev[2] * prev[1]) / inc
            cum = self._cum[intent] = self._cum.get(intent, 0.0) + inc
            self.fills.append((intent, sym, side, inc, px, int(time.time())))
            if is_exit(intent) or (g['entry'] and g['entry']['is_close']):
                g['done'] = st == 'filled' or g['done']
            elif g['entry'] is not None:
                g['filled'] += inc
            cum = round(cum * self._scale.get(intent, 1.0), 9)
            report(intent, sym, side, FILLED if st == 'filled' else PARTIAL, cum, px)
        elif st in GONE and x['id'] not in self._retired:
            if not is_exit(intent) or intent in self._asked:
                report(intent, sym, side, CANCELLED, self._cum.get(intent, 0.0), 0.0)
        elif st == 'rejected':
            report(intent, sym, side, REJECTED, self._cum.get(intent, 0.0), 0.0,
                   reason='Alpaca rejected the order')

    def _poll_loop(self):
        while not self._stop.wait(self._poll_s):
            try:
                self.poll()
            except AlpacaError as e:
                print(f'alpaca: {e}', flush=True)

    def poll(self):
        """Read Alpaca's orders since the oldest unfinished one and report
        what changed. Runs every second on its own thread."""
        t0 = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)
        orders = self._api.call('GET', '/v2/orders', params={
            'status': 'all', 'nested': 'true', 'limit': 500, 'direction': 'asc',
            'after': self._since.strftime('%Y-%m-%dT%H:%M:%SZ')})
        with self._lock:
            oldest = None
            for o in orders:
                group = [o] + (o.get('legs') or [])
                for x in group:
                    self._update(x)
                if oldest is None and o['id'] in self._ids and any(
                        x['status'] not in ENDED for x in group):
                    oldest = o['created_at']
            if oldest is None and len(orders) == 500:
                oldest = orders[-1]['created_at']
            if oldest is None:
                self._since = max(self._since, t0)
            else:
                t = datetime.datetime.fromisoformat(oldest[:19]).replace(tzinfo=datetime.timezone.utc)
                self._since = t - datetime.timedelta(seconds=1)

    def close(self):
        self._stop.set()
        self._thread.join(timeout=5)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
