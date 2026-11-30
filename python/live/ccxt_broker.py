"""A crypto exchange behind the relay through ccxt: a broker for relay_receiver.Receiver.

    pip install "reamer-py[ccxt]"

    from ccxt_broker import CcxtBroker
    broker = CcxtBroker('binance')   # the exchange's sandbox (testnet)
    # keys: CCXT_API_KEY, CCXT_SECRET and, where the exchange has one, CCXT_PASSWORD

Instruments are ccxt unified symbols: BTC/USDT for spot, BTC/USDT:USDT for a
USDT perpetual. Quantities are the exchange's order amounts (coins on spot,
contracts on swaps and futures) at its precision: an amount the exchange
would round, or one under its minimum, is refused with the reason.

Real money: CcxtBroker('binance', mode='live', confirm_live='<account id>',
limits={'max_notional': ..., 'max_position': ...}). The account id is the
exchange and a hash of the key ('binance-1a2b3c4d'), printed by
`live_paper.py --venue ccxt:binance --live`; live_limits.py has the limits.

Exits: on swaps and futures with stop orders, a position's take profit and
stop loss rest at the exchange as reduce-only orders, and this broker cancels
one when the other fills. On spot, and where the exchange has no stop orders,
they fire from the bars passed to mark(), the stop first, as market orders.
Each symbol's way is printed once.

Fills come from watch_orders (ccxt pro) where the exchange has it, with a
REST reconcile under it (ccxt_sync.py); every order is in a ledger under
~/.reamer/live, so a restart reports the fills it missed. gtc and ioc limit
orders map to the exchange's; good-till-date is refused. Orders and positions
stay on the exchange when the program stops.
"""
import os

import ccxt_orders as orders
import ccxt_sync as sync
from ccxt_caps import CcxtError, amount, caps, check_size, classify, positions, short_account
from live_core import (attach_report, close_core, defer, flush, intent_cum, new_core, note,
                       notes, say, wait_idle)
from live_limits import check_limits, make_limits, require_live
from live_link import READY, stop_link
from live_reconcile import set_base, start_reconcile
from relay_codec import BUY, SELL, LIMIT, STOP, NEW, CANCELLED, REJECTED, is_exit


def make_exchange(exchange_id, key, secret, password, market_type, live, watch):
    """The ccxt exchange (and its ccxt pro twin for watch_orders, or None)."""
    try:
        import ccxt
    except ImportError:
        raise ImportError('ccxt is not installed: pip install "reamer-py[ccxt]"') from None
    if not exchange_id or not hasattr(ccxt, exchange_id):
        raise ValueError(f'ccxt has no exchange {exchange_id!r}')
    cfg = {'apiKey': key, 'secret': secret, 'enableRateLimit': True,
           'options': {'defaultType': market_type}}
    if password:
        cfg['password'] = password
    ex, pro = getattr(ccxt, exchange_id)(dict(cfg)), None
    if watch:
        try:
            import ccxt.pro as ccxt_pro
            pro = getattr(ccxt_pro, exchange_id)(dict(cfg))
        except (ImportError, AttributeError):
            pro = None
    if not live:
        try:
            for x in (ex, pro):
                if x is not None:
                    x.set_sandbox_mode(True)
        except Exception as e:
            raise ValueError(f'{exchange_id} has no sandbox in ccxt ({e})') from None
    return ex, pro


class CcxtBroker:
    """mode 'sandbox' (the default) or 'live'. exchange= takes a ready ccxt
    exchange instead (and pro= its ccxt pro twin). fills, connected and
    drift are as on AlpacaBroker; account is the id confirm_live takes."""

    def __init__(self, exchange_id=None, api_key=None, secret=None, password=None,
                 mode='sandbox', confirm_live=None, limits=None, market_type='spot',
                 exchange=None, pro=None, watch=True, poll=2.0, ledger_dir=None, on_link=None):
        if mode not in ('sandbox', 'live'):
            raise ValueError("mode must be 'sandbox' or 'live'")
        key = api_key or os.environ.get('CCXT_API_KEY')
        if exchange is None:
            secret = secret or os.environ.get('CCXT_SECRET')
            password = password or os.environ.get('CCXT_PASSWORD')
            if not key or not secret:
                raise ValueError('No exchange keys: pass api_key= and secret=, '
                                 'or set CCXT_API_KEY and CCXT_SECRET')
            exchange, pro = make_exchange(exchange_id, key, secret, password, market_type,
                                          mode == 'live', watch)
        self.ex = exchange
        self.account = short_account(exchange.id, key or getattr(exchange, 'apiKey', ''))
        self.limits = make_limits(limits)
        self.live = require_live(mode, confirm_live, self.account, self.limits,
                                 paper_modes=('sandbox',))
        self.ex.load_markets()
        self.core = new_core(f'ccxt-{exchange.id}' + ('' if self.live else '-sandbox'),
                             self.account, self.live, self.limits, ledger_dir, cid_style='short')
        self.core.hook, self.core.on_link = self._hook, on_link
        self._lock = self.core.lock
        self.received, self.poll_s, self.last_poll, self.last_pos = 0, poll, 0.0, 0.0
        self.groups = {k: dict(v, report=None) for k, v in notes(self.core, 'group').items()}
        self.caps_, self.based, self.watch = {}, False, None
        sync.step(self, True)             # the ledger's working orders, before anything new
        wait_idle(self.core)
        set_base(self.core, sync.venue_positions(self))
        self.based = True
        if watch and pro is not None and (pro.has or {}).get('watchOrders'):
            self.watch = sync.start_watch(self, pro)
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

    def on_watch(self, state):
        if state == READY:
            self.core.resync.set()   # a full reconcile catches what the gap missed

    def save(self, g):
        note(self.core, 'group', g['base'], {k: v for k, v in g.items() if k != 'report'})

    def group_of(self, intent):
        return self.groups.get(intent[:-3] if is_exit(intent) else intent)

    def exit_side(self, g):
        return SELL if g['side'] == BUY else BUY

    def cap(self, sym):
        """The symbol's Caps, read once; a symbol first seen after start gets
        its position at the exchange as its base."""
        c = self.caps_.get(sym)
        if c is not None:
            return c
        try:
            c = caps(self.ex, sym)
        except Exception as e:
            if classify(e) in ('transient', 'fatal'):
                raise
            raise CcxtError(f'{sym} is not a market on {self.ex.id}') from None
        self.caps_[sym] = c
        print(f'{self.core.venue}: {sym} exits ' + (
            'rest at the exchange as reduce-only orders' if c.native_exits
            else 'fire from mark() as market orders'), flush=True)
        if self.based and sym not in self.core.base:
            have = positions(self.ex, [sym], c.derivative).get(sym, 0.0)
            self.core.base[sym] = have - self.core.session_pos.get(sym, 0.0)
        return c

    def _hook(self, rec, inc, px, prev):
        """live_core calls this on each change: the group's bookkeeping. An
        exit that fills cancels its partner; an entry fill sizes the exits.
        False hides an exit's cancel the relay did not ask for."""
        intent = rec['intent']
        g = self.group_of(intent)
        if g is None:
            return True
        if inc > 0:
            if is_exit(intent) or (g['entry'] and g['entry']['is_close']):
                if rec['status'] == 'filled' and not g['done']:
                    g['done'] = True
                    if is_exit(intent):
                        defer(self.core, lambda: self._later(orders.cancel_wait, self,
                                                             orders.exits_of(self, g)))
            elif g['entry'] is not None:
                g['filled'] += inc
                if g['tp'] or g['sl']:
                    defer(self.core, lambda: self._later(orders.resize_exits, self, g))
            self.save(g)
        return not is_exit(intent) or intent in g['asked']

    def _later(self, fn, *args):
        with self._lock:
            try:
                fn(*args)
            except CcxtError as e:
                print(f'{self.core.venue}: {e}', flush=True)
        flush(self.core)

    # ---- relay messages --------------------------------------------------
    def _done(self):
        flush(self.core)
        with self._lock:
            self.received += 1
            self._lock.notify_all()

    def on_order(self, o, report):
        try:
            with self._lock:
                try:
                    self._order(o, report)
                except CcxtError as e:
                    say(self.core, report, o['intent_id'], o['instrument'], o['side'], REJECTED,
                        0.0, 0.0, str(e))
        finally:
            self._done()

    def _order(self, o, report):
        iid, sym = o['intent_id'], o['instrument']
        if self.core.state != READY:
            raise CcxtError('venue link down')
        if o['time_in_force'] not in orders.TIF:
            raise CcxtError('ccxt orders take gtc or ioc; good-till-date is not supported')
        c = self.cap(sym)
        if is_exit(iid):
            return self._on_exit(o, report)
        if o['order_type'] == STOP and not c.stop:
            raise CcxtError(f'{self.ex.id} has no stop orders in ccxt')
        why = check_limits(self.core, o)
        if why:
            raise CcxtError(why)
        qty = o['quantity']
        venue_qty = amount(self.ex, sym, qty)
        if abs(venue_qty - qty) > 1e-9 * max(1.0, qty):
            raise CcxtError(f'{sym}: quantity {qty:g} is not a multiple of the exchange step '
                            f'(it would be {venue_qty:g})')
        ref = o['limit_price'] or o['stop_price'] or self.core.last_px.get(sym)
        why = check_size(c, venue_qty, ref)
        if why:
            raise CcxtError(why)
        if o['is_close']:
            orders.free_exits(self, sym)
        g = orders.new_group(self, iid, sym, o['side'], qty, o, report)
        g['tp'], g['sl'] = o['take_profit'], o['stop_loss']
        scale = 1.0
        if not c.derivative and o['side'] == SELL:
            venue_qty, scale = orders.held(self, sym, venue_qty)
        kind, price, params = orders.entry_args(self, g, venue_qty)
        if orders.submit(self, g, iid, kind, venue_qty, price, params, scale) is not None:
            say(self.core, report, iid, sym, o['side'], NEW)

    def _on_exit(self, o, report):
        """An exit modify_position places on an open position: held until its
        partner arrives, then placed (or left to mark())."""
        base, level = o['intent_id'][:-3], o['intent_id'][-2:]
        g = self.groups.get(base)
        if g is None or g['entry'] is not None:
            entry_side = SELL if o['side'] == BUY else BUY
            g = orders.new_group(self, base, o['instrument'], entry_side, o['quantity'], None,
                                 report)
        g[level] = o['limit_price'] if o['order_type'] == LIMIT else o['stop_price']
        self.save(g)
        partner = o.get('linked_intent_id')
        if partner and not g[partner[-2:]]:
            return   # its partner is the next message
        orders.resize_exits(self, g)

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
                        orders.resize_exits(self, g)
                        if active:
                            say(self.core, report, t, g['instrument'], self.exit_side(g),
                                CANCELLED, intent_cum(self.core, t))
                    elif g is not None and g['live'].get(t) in self.core.orders:
                        rec = self.core.orders[g['live'][t]]
                        if rec['venue_id']:
                            self.ex.cancel_order(rec['venue_id'], rec['instrument'])
                            x = sync.fetch_one(self, rec)
                            if x is not None:
                                sync.take(self, x)
                except Exception as e:
                    print(f'{self.core.venue}: cancel {t}: {type(e).__name__}: {e}', flush=True)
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
                except CcxtError as e:
                    print(f'{self.core.venue}: replace {t}: {e}', flush=True)
        finally:
            self._done()

    def _replace(self, g, t, r):
        if is_exit(t):
            level = t[-2:]
            g[level] = r['limit_price'] or r['stop_price'] or g[level]
            orders.resize_exits(self, g)
            return
        o = g['entry']
        if r['quantity'] > 0:
            g['qty'] = o['quantity'] = r['quantity']
        for f in ('limit_price', 'stop_price'):
            if r[f]:
                o[f] = r[f]
        g['tp'], g['sl'] = r['take_profit'] or g['tp'], r['stop_loss'] or g['sl']
        orders.replace_entry(self, g)
        if g['filled'] > 0:
            orders.resize_exits(self, g)

    # ---- bars ------------------------------------------------------------
    def wait_for(self, count, timeout=30.0):
        """Block until count relay messages have been handled."""
        with self._lock:
            if not self._lock.wait_for(lambda: self.received >= count, timeout):
                raise TimeoutError(f'{self.received} of {count} relay messages handled')

    def mark(self, instrument, bar):
        """Note the bar's close (for max_notional) and fire the take profits
        and stop losses this bar reaches where the exchange does not hold
        them, the stop first."""
        self.core.last_px[instrument] = float(bar['close'])
        with self._lock:
            for g in list(self.groups.values()):
                if g['instrument'] != instrument or g['done'] or g['filled'] <= 0:
                    continue
                c = self.caps_.get(instrument)
                if c is None or c.native_exits:
                    continue
                long = g['side'] == BUY
                hit_sl = g['sl'] and (bar['low'] <= g['sl'] if long else bar['high'] >= g['sl'])
                hit_tp = g['tp'] and (bar['high'] >= g['tp'] if long else bar['low'] <= g['tp'])
                if not (hit_sl or hit_tp):
                    continue
                g['done'] = True
                intent = g['base'] + (':sl' if hit_sl else ':tp')
                qty, scale = g['filled'], 1.0
                if long and not c.derivative:
                    qty, scale = orders.held(self, instrument, qty)
                params = {'reduceOnly': True} if c.derivative else {}
                try:
                    orders.submit(self, g, intent, 'market', qty, None, params, scale)
                except CcxtError as e:
                    say(self.core, g['report'], intent, instrument, self.exit_side(g), REJECTED,
                        0.0, 0.0, str(e))
                self.save(g)
        flush(self.core)

    def close(self):
        if self.watch is not None:
            stop_link(self.watch)
        close_core(self.core)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
