"""Alpaca behind the relay, paper or live: a broker for relay_receiver.Receiver.

on_bar's orders go to your Alpaca account and its fills come back to
rr.Relay as positions. Standard library only.

    from relay_receiver import Receiver
    from relay_transport import default_address
    from alpaca_broker import AlpacaBroker

    broker = AlpacaBroker()   # paper; ALPACA_API_KEY_ID, ALPACA_API_SECRET_KEY
    with broker, Receiver(default_address('reamer-live'), broker) as receiver, \\
            rr.Relay(receiver.address, ['SPY']) as relay:
        ...   # on each closed bar: broker.mark('SPY', bar), then relay.send(...)

Real money: AlpacaBroker(mode='live', confirm_live='<account number>',
limits={'max_notional': ..., 'max_position': ...}). The account number must
be the one Alpaca reports for the keys; live_limits.py has the limits.

Stocks and ETFs: an entry with a take profit and a stop loss is a bracket
order (with one of them, OTO), so Alpaca holds the exits; modify_position's
exits are an OCO order, or one limit or stop. A change Alpaca cannot make in
place cancels the group and submits what is left. A close first cancels the
instrument's resting exits, which hold the shares. Fractional quantities go
as plain market orders for the day, as Alpaca requires.

Crypto (BTC/USD): Alpaca has no stop, bracket or OCO crypto orders and no
crypto shorts. Stop entries are refused; the exits fire from the bars passed
to mark(), the stop first, as market orders.

Fills come from Alpaca's trade_updates stream, with a REST reconcile under
it (alpaca_sync.py); every order is in a ledger under ~/.reamer/live, so a
restart reports the fills it missed. gtc and ioc map to Alpaca's;
good-till-date is refused. Orders and positions stay in the account when the
program stops. AlpacaPaperBroker is the paper-only name of earlier releases.
"""
import datetime
import os

import alpaca_groups as grp
import alpaca_sync as sync
from alpaca_api import (PAPER_URL, LIVE_URL, AlpacaClient, AlpacaError, classify, is_crypto, num,
                        price, to_update)
from alpaca_groups import TIF
from alpaca_stream import start_stream
from live_core import (apply_update, attach_report, close_core, drop, flush, intent_cum,
                       new_core, next_cid, note, notes, place, position, retire, say, track,
                       wait_idle)
from live_limits import check_limits, make_limits, require_live
from live_link import READY, stop_link
from live_reconcile import set_base, start_reconcile
from relay_codec import BUY, SELL, MARKET, LIMIT, STOP, NEW, CANCELLED, REJECTED, is_exit

class AlpacaBroker:
    """mode 'paper' (the default) or 'live'. Keys default to
    ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY. fills lists the fills as
    (intent_id, instrument, side, qty, price, epoch s); account is Alpaca's
    account record at start; connected and drift tell the link and any
    position the ledger cannot explain."""

    def __init__(self, api_key_id=None, api_secret_key=None, mode='paper', confirm_live=None,
                 limits=None, base_url=None, poll=5.0, stream=True, ledger_dir=None,
                 rate_per_min=200, on_link=None):
        key_id = api_key_id or os.environ.get('ALPACA_API_KEY_ID')
        secret = api_secret_key or os.environ.get('ALPACA_API_SECRET_KEY')
        if not key_id or not secret:
            raise ValueError('No Alpaca keys: pass api_key_id= and api_secret_key=, '
                             'or set ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY')
        if mode not in ('paper', 'live'):
            raise ValueError("mode must be 'paper' or 'live'")
        base_url = base_url or (LIVE_URL if mode == 'live' else PAPER_URL)
        self.api = AlpacaClient(key_id, secret, base_url, live=mode == 'live',
                                rate_per_min=rate_per_min)
        self.account = self.api.call('GET', '/v2/account')
        if self.account.get('trading_blocked') or self.account.get('account_blocked'):
            raise ValueError('Alpaca says this account is blocked from trading')
        self.limits = make_limits(limits)
        self.live = require_live(mode, confirm_live, self.account.get('account_number', ''),
                                 self.limits)
        if self.live and self.account.get('pattern_day_trader'):
            print(f'alpaca: pattern day trader account, {self.account.get("daytrade_count", 0)} '
                  'day trades in the last 5 days', flush=True)
        self.core = new_core('alpaca' + ('' if self.live else '-paper'),
                             self.account.get('account_number') or 'account', self.live,
                             self.limits, ledger_dir)
        self.core.hook, self.core.on_link = self._hook, on_link
        self._lock = self.core.lock
        self.received, self.poll_s = 0, poll
        self.groups = {k: dict(v, report=None) for k, v in notes(self.core, 'group').items()}
        self.since = sync.utc_now() - datetime.timedelta(seconds=5)
        self.last_poll = self.last_pos = 0.0
        self.based, self.stream = False, None
        sync.step(self, True)             # the ledger's working orders, before anything new
        wait_idle(self.core)
        set_base(self.core, sync.venue_positions(self))
        self.based = True
        if stream:
            self.stream = start_stream(self.api.base, key_id, secret,
                                       lambda o, ev: sync.on_stream(self, o, ev), self._on_stream)
        start_reconcile(self.core, lambda full: sync.step(self, full), every=min(1.0, poll))

    # ---- state -----------------------------------------------------------
    @property
    def fills(self):
        return self.core.fills

    @property
    def connected(self):
        return self.core.state == READY

    @property
    def drift(self):
        return dict(self.core.drift)

    def attach(self, report):
        attach_report(self.core, report)

    def flush(self):
        flush(self.core)

    def _on_stream(self, state):
        if state == READY:
            self.core.resync.set()   # a full reconcile catches what the gap missed

    def save(self, g):
        note(self.core, 'group', g['base'], {k: v for k, v in g.items() if k != 'report'})

    def group_of(self, intent):
        return self.groups.get(intent[:-3] if is_exit(intent) else intent)

    def exit_side(self, g):
        return SELL if g['side'] == BUY else BUY

    def _hook(self, rec, inc, px, prev):
        """live_core calls this on each change: the group's bookkeeping, and
        False hides an exit's cancel (its OCO partner filled)."""
        intent = rec['intent']
        g = self.group_of(intent)
        if g is None:
            return True
        if inc > 0:
            if is_exit(intent) or (g['entry'] and g['entry']['is_close']):
                g['done'] = g['done'] or rec['status'] == 'filled'
            elif g['entry'] is not None:
                g['filled'] += inc
            self.save(g)
        return not is_exit(intent) or intent in g['asked']

    # ---- relay messages --------------------------------------------------
    def _done(self):
        flush(self.core)
        with self._lock:
            self.received += 1
            self._lock.notify_all()

    def on_order(self, o, report):
        iid, sym = o['intent_id'], o['instrument']
        try:
            with self._lock:
                try:
                    self._order(o, report)
                except AlpacaError as e:
                    say(self.core, report, iid, sym, o['side'], REJECTED, 0.0, 0.0, str(e))
        finally:
            self._done()

    def _order(self, o, report):
        iid, sym = o['intent_id'], o['instrument']
        if self.core.state != READY:
            raise AlpacaError('venue link down')
        if o['time_in_force'] not in TIF:
            raise AlpacaError('Alpaca has no good-till-date orders; use gtc or ioc')
        if is_exit(iid):
            return self._on_exit(o, report)
        if is_crypto(sym) and o['order_type'] == STOP:
            raise AlpacaError('Alpaca has no stop orders for crypto')
        qty = o['quantity']
        if not is_crypto(sym) and qty != int(qty) and (
                o['order_type'] != MARKET or o['take_profit'] or o['stop_loss']):
            raise AlpacaError('Alpaca takes fractional stock orders only as plain market orders')
        why = check_limits(self.core, o)
        if why:
            raise AlpacaError(why)
        if self.live and not is_crypto(sym) and o['side'] == SELL and not o['is_close']:
            self._check_short(sym, qty)
        if o['is_close'] and not is_crypto(sym):
            grp.free_exits(self, sym)
        g = grp.new_group(self, iid, sym, o['side'], qty, o, report)
        g['tp'], g['sl'] = o['take_profit'], o['stop_loss']
        scale = 1.0
        if is_crypto(sym) and o['side'] == SELL:
            qty, scale = grp.held(self, sym, qty)
        if grp.submit(self, g, iid, grp.entry_body(g, qty), scale) is not None:
            say(self.core, report, iid, sym, o['side'], NEW)

    def _check_short(self, sym, qty):
        if position(self.core, sym) - qty >= -1e-9:
            return
        asset = self.api.call('GET', f'/v2/assets/{sym}')
        if not (asset.get('shortable') and asset.get('easy_to_borrow')):
            raise AlpacaError(f'Alpaca cannot sell {sym} short (not shortable or not easy to borrow)')

    def _on_exit(self, o, report):
        """An exit modify_position places on an open position: held until its
        one-cancels-other partner arrives, then sent with it."""
        base, level = o['intent_id'][:-3], o['intent_id'][-2:]
        g = self.groups.get(base)
        if g is None or g['entry'] is not None:
            entry_side = SELL if o['side'] == BUY else BUY
            g = grp.new_group(self, base, o['instrument'], entry_side, o['quantity'], None, report)
        g[level] = o['limit_price'] if o['order_type'] == LIMIT else o['stop_price']
        self.save(g)
        partner = o.get('linked_intent_id')
        if partner and not g[partner[-2:]]:
            return   # its partner is the next message
        grp.submit_exits(self, g)

    def on_cancel(self, c, report):
        t = c['target_order_id']
        try:
            with self._lock:
                g = self.group_of(t)
                try:
                    if g is not None and is_exit(t):
                        g['asked'].append(t)
                        active = g['filled'] > 0 and g[t[-2:]]
                        g[t[-2:]] = 0.0
                        if not is_crypto(g['instrument']):
                            grp.regroup(self, g)
                        self.save(g)
                        if active:
                            say(self.core, report, t, g['instrument'], self.exit_side(g),
                                CANCELLED, intent_cum(self.core, t))
                    elif g is not None and g['live'].get(t) in self.core.orders:
                        vid = self.core.orders[g['live'][t]]['venue_id']
                        if vid:
                            self.api.call('DELETE', f'/v2/orders/{vid}')
                except AlpacaError as e:
                    print(f'alpaca: cancel {t}: {e}', flush=True)
        finally:
            self._done()

    def on_replace(self, r, report):
        t = r['target_order_id']
        try:
            with self._lock:
                g = self.group_of(t)
                try:
                    if g is not None:
                        self._replace(g, t, r)
                        self.save(g)
                        side = self.exit_side(g) if is_exit(t) else g['side']
                        say(self.core, report, t, g['instrument'], side, NEW,
                            intent_cum(self.core, t))
                except AlpacaError as e:
                    print(f'alpaca: replace {t}: {e}', flush=True)
        finally:
            self._done()

    def _replace(self, g, t, r):
        sym = g['instrument']
        if is_exit(t):
            level = t[-2:]
            g[level] = r['limit_price'] or r['stop_price'] or g[level]
            old = self.core.orders.get(g['live'].get(t))
            if is_crypto(sym) or old is None or not old['venue_id']:
                return
            field = 'limit_price' if level == 'tp' else 'stop_price'
            cid = next_cid(self.core, t)
            body = {field: price(sym, g[level]), 'client_order_id': cid}
            retire(self.core, old)
            rec = track(self.core, cid, t, sym, old['side'], old['qty'], report=g['report'])
            try:
                new = place(self.core, rec,
                            lambda: self.api.call('PATCH', f'/v2/orders/{old["venue_id"]}', body),
                            self.api.order_by_cid, classify)
            except AlpacaError:
                drop(self.core, rec)
                grp.regroup(self, g)   # OTO legs cannot be replaced
                return
            g['live'][t] = cid
            if new is not None:
                apply_update(self.core, to_update(new, cid))
            return
        o = g['entry']
        if r['quantity'] > 0:
            g['qty'] = o['quantity'] = r['quantity']
        for f in ('limit_price', 'stop_price'):
            if r[f]:
                o[f] = r[f]
        g['tp'], g['sl'] = r['take_profit'] or g['tp'], r['stop_loss'] or g['sl']
        if not is_crypto(sym) or g['live'].get(t):
            grp.regroup(self, g)

    # ---- bars ------------------------------------------------------------
    def wait_for(self, count, timeout=30.0):
        """Block until count relay messages have been handled."""
        with self._lock:
            if not self._lock.wait_for(lambda: self.received >= count, timeout):
                raise TimeoutError(f'{self.received} of {count} relay messages handled')

    def mark(self, instrument, bar):
        """Note the bar's close (for max_notional) and fire crypto take
        profits and stop losses this bar reaches, the stop first. Stocks'
        exits rest at Alpaca, so this fires nothing for them."""
        self.core.last_px[instrument] = float(bar['close'])
        if not is_crypto(instrument):
            return
        with self._lock:
            for g in list(self.groups.values()):
                if g['instrument'] != instrument or g['done'] or g['filled'] <= 0:
                    continue
                long = g['side'] == BUY
                hit_sl = g['sl'] and (bar['low'] <= g['sl'] if long else bar['high'] >= g['sl'])
                hit_tp = g['tp'] and (bar['high'] >= g['tp'] if long else bar['low'] <= g['tp'])
                if not (hit_sl or hit_tp):
                    continue
                g['done'] = True
                intent = g['base'] + (':sl' if hit_sl else ':tp')
                qty, scale = grp.held(self, instrument, g['filled']) if long else (g['filled'], 1.0)
                body = {'side': 'sell' if long else 'buy', 'type': 'market',
                        'time_in_force': 'gtc', 'qty': num(qty)}
                try:
                    grp.submit(self, g, intent, body, scale)
                except AlpacaError as e:
                    say(self.core, g['report'], intent, instrument, self.exit_side(g), REJECTED,
                        0.0, 0.0, str(e))
                self.save(g)
        flush(self.core)

    def close(self):
        if self.stream is not None:
            stop_link(self.stream.link)
        close_core(self.core)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class AlpacaPaperBroker(AlpacaBroker):
    """Paper only, with the positional arguments of earlier releases."""

    def __init__(self, api_key_id=None, api_secret_key=None, base_url=PAPER_URL, poll=1.0, **kw):
        super().__init__(api_key_id, api_secret_key, mode='paper', base_url=base_url, poll=poll,
                         **kw)
