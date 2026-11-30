"""Interactive Brokers behind the relay, through TWS or IB Gateway: a broker
for relay_receiver.Receiver.

    pip install "reamer-py[ibkr]"     # ib_async

    from ibkr_broker import IbkrBroker
    broker = IbkrBroker()             # paper: TWS on 7497 (IB Gateway paper: port=4002)

TWS or IB Gateway must be running and logged in, with the API enabled. The
account is the one TWS manages; a paper account (DU...) needs mode='paper',
any other mode='live', confirm_live='<account id>' and limits (live_limits.py).
Ports: TWS 7497 paper / 7496 live, IB Gateway 4002 / 4001; REAMER_IB_PORT and
REAMER_IB_CLIENT_ID override.

Instruments are written as ibkr_map.py shows (AAPL, EUR.USD, ES:202612:CME,
BTC/USD). An entry with a take profit and a stop loss is a native bracket
(parent, then both exits, the last one transmitting all three); modify_position's
exits are an OCA group. A replace modifies the order in place. A close first
cancels the instrument's resting exits. gtc, ioc and good-till-date map to IB's.

Fills come from IB's events, with a reconcile under them (ibkr_sync.py); every
order is in a ledger under ~/.reamer/live, so a restart reports the fills it
missed. Orders and positions stay at IB when the program stops.
"""
import os
import threading

import ibkr_sync as sync
from ibkr_map import contract, exit_order, make_order
from ibkr_sync import IbDown, ib_call, new_pace
from live_core import (TERMINAL, attach_report, close_core, drop, flush, intent_cum, new_core,
                       next_cid, note, notes, retire, say, track, wait_idle)
from live_limits import check_limits, make_limits, require_live
from live_link import DISCONNECTED, READY, stop_link, wait_ready
from live_reconcile import link_changed, set_base, start_reconcile
from relay_codec import BUY, SELL, LIMIT, NEW, REJECTED, is_exit

PORTS = {'paper': 7497, 'live': 7496}


class IbkrError(Exception):
    """An order IB refused, or that could not be sent; its text goes to the relay."""


def load_ib():
    try:
        import ib_async
    except ImportError:
        raise ImportError('ib_async is not installed: pip install "reamer-py[ibkr]"') from None
    return ib_async


class IbkrBroker:
    """mode 'paper' (the default) or 'live'. ib= and ib_module= take a ready
    ib_async IB object and module instead. fills, connected and drift are as
    on AlpacaBroker; account is the IB account id."""

    def __init__(self, host='127.0.0.1', port=None, client_id=None, mode='paper',
                 confirm_live=None, limits=None, account=None, ib=None, ib_module=None,
                 ledger_dir=None, on_link=None, connect_timeout=15.0):
        if mode not in ('paper', 'live'):
            raise ValueError("mode must be 'paper' or 'live'")
        self.m = ib_module or load_ib()
        self.ib = ib if ib is not None else self.m.IB()
        port = int(port or os.environ.get('REAMER_IB_PORT') or PORTS[mode])
        client_id = int(client_id or os.environ.get('REAMER_IB_CLIENT_ID') or 17)
        self.core, self.loop, self.pace = None, None, new_pace()
        self.reasons, self.execs, self.exec_lock = {}, {}, threading.Lock()
        self.trades, self.contracts, self.by_conid = {}, {}, {}
        self.ib.orderStatusEvent += lambda t: sync.on_status(self, t)
        self.ib.execDetailsEvent += lambda t, f: sync.on_exec(self, t, f)
        self.ib.errorEvent += lambda *a: sync.on_error(self, *a)
        sync.start_ib_link(self, host, port, client_id, connect_timeout)
        if not wait_ready(self.link, connect_timeout + 2):
            stop_link(self.link)
            raise ConnectionError(f'TWS or IB Gateway is not answering at {host}:{port} '
                                  f'({self.link.last_error or "no connection"})')
        try:
            accounts = ib_call(self, self.ib.managedAccounts) or []
            self.account = account or (accounts[0] if accounts else '')
            if self.account not in accounts:
                raise ValueError(f'TWS manages {", ".join(accounts)}, not {self.account}')
            paper = self.account.startswith('DU')
            if paper != (mode == 'paper'):
                raise ValueError(f'{self.account} is a {"paper" if paper else "live"} account: '
                                 f"use mode='{'paper' if paper else 'live'}'")
            self.limits = make_limits(limits)
            self.live = require_live(mode, confirm_live, self.account, self.limits)
        except Exception:
            stop_link(self.link)
            raise
        self.core = new_core('ibkr' + ('' if self.live else '-paper'), self.account, self.live,
                             self.limits, ledger_dir)
        self.core.hook, self.core.on_link = self._hook, on_link
        self._lock = self.core.lock
        self.received, self.last_poll, self.based = 0, 0.0, False
        self.groups = {k: dict(v, report=None) for k, v in notes(self.core, 'group').items()}
        sync.step(self, True)
        wait_idle(self.core)
        set_base(self.core, sync.venue_positions(self))
        self.based = True
        start_reconcile(self.core, lambda full: sync.step(self, full), every=1.0)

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

    def on_link_state(self, state):
        """The socket to TWS moved; IB's own 1100/1102 move the core too."""
        state = READY if state == READY else DISCONNECTED
        if self.core is not None and self.core.state != state:
            link_changed(self.core, state)

    def save(self, g):
        note(self.core, 'group', g['base'], {k: v for k, v in g.items() if k != 'report'})

    def group_of(self, intent):
        return self.groups.get(intent[:-3] if is_exit(intent) else intent)

    def exit_side(self, g):
        return SELL if g['side'] == BUY else BUY

    def contract_of(self, sym):
        """The qualified contract, once per instrument; one first seen after
        start gets its position at IB as its base."""
        c = self.contracts.get(sym)
        if c is not None:
            return c
        found = [x for x in (ib_call(self, self.ib.qualifyContractsAsync,
                                     contract(self.m, sym)) or []) if x and x.conId]
        if not found:
            raise IbkrError(f'IB does not know {sym}')
        c = self.contracts[sym] = found[0]
        self.by_conid[c.conId] = sym
        if self.based and sym not in self.core.base:
            have = sum(float(p.position) for p in ib_call(self, self.ib.positions, self.account)
                       or [] if p.contract.conId == c.conId)
            self.core.base[sym] = have - self.core.session_pos.get(sym, 0.0)
        return c

    def trade_of(self, cid):
        t = self.trades.get(cid)
        if t is None:
            for x in ib_call(self, self.ib.openTrades) or []:
                if x.order.orderRef == cid:
                    t = self.trades[cid] = x
        return t

    def _hook(self, rec, inc, px, prev):
        """live_core calls this on each change: the group's bookkeeping, and
        False hides an exit's cancel (IB cancels the other exit of a pair)."""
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

    # ---- sending ---------------------------------------------------------
    def _send(self, g, intent, order, side, qty):
        cid = next_cid(self.core, intent)
        rec = track(self.core, cid, intent, g['instrument'], side, qty, report=g['report'])
        order.orderRef = cid
        order.account = self.account
        try:
            self.trades[cid] = ib_call(self, self.ib.placeOrder,
                                       self.contract_of(g['instrument']), order)
        except (IbDown, IbkrError) as e:
            drop(self.core, rec)
            raise IbkrError(str(e)) from None
        g['live'][intent] = cid
        return rec

    def _cancel_wait(self, cids):
        """Cancel orders and wait until each has ended (its end not reported)."""
        recs = [self.core.orders[c] for c in cids if c in self.core.orders
                and self.core.orders[c]['status'] not in TERMINAL]
        for rec in recs:
            retire(self.core, rec)
            t = self.trade_of(rec['cid'])
            if t is not None:
                ib_call(self, self.ib.cancelOrder, t.order)
        if not self._lock.wait_for(lambda: all(r['status'] in TERMINAL for r in recs), 10.0):
            raise IbkrError('IB did not confirm the cancel in 10 s')

    def _exits_of(self, g):
        return [c for i, c in g['live'].items() if is_exit(i) and c in self.core.orders
                and self.core.orders[c]['status'] not in TERMINAL]

    def _submit_exits(self, g):
        """modify_position's exits: an OCA group (one fill cancels the other)."""
        self._cancel_wait(self._exits_of(g))
        held = g['filled'] - intent_cum(self.core, g['base'] + ':tp') \
            - intent_cum(self.core, g['base'] + ':sl')
        if g['done'] or held <= 0:
            return
        levels = [lv for lv in ('tp', 'sl') if g[lv]]
        oca = f'rr-{g["base"]}-{self.core.n}'
        for lv in levels:
            x = exit_order(self.m, self.exit_side(g), lv, held, g[lv])
            x.ocaGroup, x.ocaType = oca, 1
            self._send(g, g['base'] + ':' + lv, x, self.exit_side(g), held)

    # ---- relay messages --------------------------------------------------
    def _done(self):
        flush(self.core)
        with self._lock:
            self.received += 1
            self._lock.notify_all()

    def _handle(self, fn, *args):
        try:
            with self._lock:
                fn(*args)
        finally:
            self._done()

    def on_order(self, o, report):
        self._handle(self._order_or_reject, o, report)

    def _order_or_reject(self, o, report):
        try:
            self._order(o, report)
        except (IbkrError, IbDown) as e:
            say(self.core, report, o['intent_id'], o['instrument'], o['side'], REJECTED,
                0.0, 0.0, str(e))

    def _order(self, o, report):
        iid, sym = o['intent_id'], o['instrument']
        if self.core.state != READY:
            raise IbkrError('venue link down')
        self.contract_of(sym)
        if is_exit(iid):
            return self._on_exit(o, report)
        why = check_limits(self.core, o)
        if why:
            raise IbkrError(why)
        if o['is_close']:
            for g in self.groups.values():
                if g['instrument'] == sym and not g['done']:
                    self._cancel_wait(self._exits_of(g))
                    g['done'] = True
                    self.save(g)
        g = self.groups[iid] = {'base': iid, 'instrument': sym, 'side': o['side'],
                                'qty': o['quantity'], 'entry': o, 'filled': 0.0,
                                'tp': o['take_profit'], 'sl': o['stop_loss'], 'live': {},
                                'asked': [], 'report': report, 'done': False}
        parent = make_order(self.m, o['side'], o['order_type'], o['quantity'], o['limit_price'],
                            o['stop_price'], o['time_in_force'], o['expire_time'])
        levels = [lv for lv in ('tp', 'sl') if g[lv]]
        if levels:
            parent.orderId = ib_call(self, self.ib.client.getReqId)
            parent.transmit = False
        self._send(g, iid, parent, o['side'], o['quantity'])
        try:
            for i, lv in enumerate(levels):
                x = exit_order(self.m, self.exit_side(g), lv, o['quantity'], g[lv])
                x.parentId, x.transmit = parent.orderId, i == len(levels) - 1
                self._send(g, iid + ':' + lv, x, self.exit_side(g), o['quantity'])
        except IbkrError:
            # an untransmitted parent must not stay in TWS
            sent = [c for c in g['live'].values() if c in self.core.orders]
            for c in sent:
                t = self.trades.get(c)
                if t is not None:
                    try:
                        ib_call(self, self.ib.cancelOrder, t.order)
                    except IbDown:
                        pass
                drop(self.core, self.core.orders[c])
            del self.groups[iid]
            raise
        self.save(g)
        say(self.core, report, iid, sym, o['side'], NEW)

    def _on_exit(self, o, report):
        base, level = o['intent_id'][:-3], o['intent_id'][-2:]
        g = self.groups.get(base)
        if g is None or g['entry'] is not None:
            g = self.groups[base] = {
                'base': base, 'instrument': o['instrument'],
                'side': SELL if o['side'] == BUY else BUY, 'qty': o['quantity'], 'entry': None,
                'filled': o['quantity'], 'tp': 0.0, 'sl': 0.0, 'live': {}, 'asked': [],
                'report': report, 'done': False}
        g[level] = o['limit_price'] if o['order_type'] == LIMIT else o['stop_price']
        self.save(g)
        partner = o.get('linked_intent_id')
        if partner and not g[partner[-2:]]:
            return   # its partner is the next message
        self._submit_exits(g)

    def on_cancel(self, c, report):
        self._handle(self._cancel, c['target_order_id'])

    def _cancel(self, t):
        g = self.group_of(t)
        try:
            if g is None:
                return
            if is_exit(t):
                g['asked'].append(t)
                g[t[-2:]] = 0.0
                self.save(g)
            trade = self.trade_of(g['live'].get(t, ''))
            if trade is not None:
                ib_call(self, self.ib.cancelOrder, trade.order)
        except (IbkrError, IbDown) as e:
            print(f'ibkr: cancel {t}: {e}', flush=True)

    def on_replace(self, r, report):
        self._handle(self._replace_or_log, r, report)

    def _replace_or_log(self, r, report):
        t = r['target_order_id']
        g = self.group_of(t)
        if g is None:
            return
        try:
            self._replace(g, t, r)
            self.save(g)
            side = self.exit_side(g) if is_exit(t) else g['side']
            say(self.core, report, t, g['instrument'], side, NEW, intent_cum(self.core, t))
        except (IbkrError, IbDown) as e:
            print(f'ibkr: replace {t}: {e}', flush=True)

    def _modify(self, cid, **fields):
        """Change a working order in place: IB takes the same orderId again."""
        trade = self.trade_of(cid)
        if trade is None or self.core.orders.get(cid, {}).get('status') in TERMINAL:
            return
        for k, v in fields.items():
            if v:
                setattr(trade.order, k, v)
        trade.order.transmit = True
        ib_call(self, self.ib.placeOrder, self.contract_of(self.core.orders[cid]['instrument']),
                trade.order)
        if fields.get('totalQuantity'):
            self.core.orders[cid]['qty'] = float(fields['totalQuantity'])

    def _replace(self, g, t, r):
        if is_exit(t):
            level = t[-2:]
            g[level] = r['limit_price'] or r['stop_price'] or g[level]
            key = 'lmtPrice' if level == 'tp' else 'auxPrice'
            return self._modify(g['live'].get(t, ''), **{key: g[level]})
        o = g['entry']
        if r['quantity'] > 0:
            g['qty'] = o['quantity'] = r['quantity']
        self._modify(g['live'].get(t, ''), totalQuantity=r['quantity'],
                     lmtPrice=r['limit_price'], auxPrice=r['stop_price'])
        for lv, key in (('tp', 'lmtPrice'), ('sl', 'auxPrice')):
            new = r['take_profit'] if lv == 'tp' else r['stop_loss']
            if new or r['quantity'] > 0:
                g[lv] = new or g[lv]
                self._modify(g['live'].get(t + ':' + lv, ''), **{key: new},
                             totalQuantity=r['quantity'])

    # ---- bars ------------------------------------------------------------
    def wait_for(self, count, timeout=30.0):
        """Block until count relay messages have been handled."""
        with self._lock:
            if not self._lock.wait_for(lambda: self.received >= count, timeout):
                raise TimeoutError(f'{self.received} of {count} relay messages handled')

    def mark(self, instrument, bar):
        """Note the bar's close for max_notional. IB holds every exit."""
        self.core.last_px[instrument] = float(bar['close'])

    def close(self):
        close_core(self.core)
        stop_link(self.link)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
