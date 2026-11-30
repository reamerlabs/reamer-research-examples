"""Paper trading with Reamer Research alone: the quickstart's on_bar, live.

Reamer Research makes no network calls and reads no market data feed. Going
live takes three parts, and this script has all of them:

  1. A bar source. Each closed bar goes into a rolling window per ticker.
  2. Your strategy. The same on_bar as examples/quickstart.py, unchanged,
     called once per closed bar with a LiveData built from that window. It
     reads close, high, low and position(), which LiveData provides.
  3. rr.Relay, which sends the orders on_bar returns to a receiver over a
     Unix socket (loopback TCP on Windows) and reads the fills back as
     positions. The receiver here is
     relay_receiver.PaperBroker, which fills against the bars, or with
     --venue a broker: alpaca (alpaca_broker.AlpacaBroker), ccxt:<exchange>
     (ccxt_broker.CcxtBroker) or ibkr (ibkr_broker.IbkrBroker). For another
     broker, put its API behind the receiver the same way.

    python3 live/live_paper.py                  # replay sample_data/SAMPLE_5min.csv
    python3 live/live_paper.py bars.csv         # replay your own bars
    python3 live/live_paper.py --alpaca BTC/USD # Alpaca's free 1-minute crypto
                                                # bars, no key, until Ctrl-C
    python3 live/live_paper.py --alpaca SPY --venue alpaca
        # Alpaca's 1-minute IEX bars for SPY, orders to your Alpaca paper
        # account (ALPACA_API_KEY_ID, ALPACA_API_SECRET_KEY); crypto too.
        # --alpaca-paper is the same as --venue alpaca.
    python3 live/live_paper.py --alpaca AAPL --venue ibkr
        # orders to TWS or IB Gateway's paper account (pip install "reamer-py[ibkr]")
    python3 live/live_paper.py --symbol BTC/USDT --venue ccxt:binance
        # the exchange's own 1-minute bars, orders to its sandbox
        # (CCXT_API_KEY, CCXT_SECRET; pip install "reamer-py[ccxt]")

Several tickers: give several files, or SYMBOLS as SPY,QQQ, with --strategy
your_strategy.py (the quickstart trades one). They run on one clock as in a
backtest (live_steps.py): on_bar runs once per step with every ticker whose
bar closed, the others carried forward, and one relay holds every position.
--interval 15 trades 15-minute bars. --symbol with --venue ibkr takes IB's
own bars: python3 live/live_paper.py --symbol AUD.USD,NZD.USD --venue ibkr
--interval 15 --strategy fx.py

Exogenous data: --exogenous spy.exo.bin (or TICKER=PATH, once per ticker)
gives on_bar data.exogenous(ticker) from the backtest's sidecar;
LiveData.set_exogenous() adds values live.

Real money: add --live and --limits max_notional=5000,max_position=20 (plus
symbols=, max_qty=, max_open_orders= if wanted). KEY@SYMBOL=VALUE sets one
symbol's own limit: max_position@BTC/USD=0.5. The script asks you to type
the account id, shows the account and the limits, and starts only when you
type yes. Nothing else switches a broker to real money.

The relay needs a Reamer Research licence: Evaluation Mode has no live
trading, so rr.Relay raises a licence error until one is activated.
Linux, macOS and Windows.
"""
import argparse
import contextlib
import json
import pathlib
import sys
import time

import numpy as np
import reamer_research as rr

import live_steps as ls
from live_exogenous import ExoStore
from relay_receiver import Receiver, PaperBroker
from relay_transport import default_address

HERE = pathlib.Path(__file__).resolve().parent
LOOKBACK = 20


def on_bar(d):                         # examples/quickstart.py, unchanged
    c, h, l = d.close, d.high[1:], d.low[1:]
    if c[0] == 0: return               # warm-up: the window is still filling
    atr = (np.maximum(h, c[:-1]) - np.minimum(l, c[:-1])).mean()
    mid, px = c.mean(), c[-1]
    if d.position() == 0 and px < mid - 2 * atr:
        return rr.buy_market(10, take_profit=mid, stop_loss=px - 2 * atr)
    if d.position() == 0 and px > mid + 2 * atr:
        return rr.sell_market(10, take_profit=mid, stop_loss=px + 2 * atr)


class TickerWindow:
    """The last `lookback` bars of one ticker, oldest first and zero-padded
    while it fills, as a backtest's window is."""

    FIELDS = ('ts', 'open', 'high', 'low', 'close', 'volume', 'notional')

    def __init__(self, lookback):
        self._a = {f: np.zeros(lookback, np.int64 if f == 'ts' else np.float64)
                   for f in self.FIELDS}
        self.valid = False

    def push(self, bar):
        for f in self.FIELDS:
            self._a[f][:-1] = self._a[f][1:]
            self._a[f][-1] = bar[f]
        self.valid = True

    def carry(self):
        """A step this ticker had no bar in: its last bar again, with no
        volume or notional, as a backtest forward-fills it."""
        if self._a['ts'][-1]:
            last = {f: self._a[f][-1] for f in self.FIELDS}
            last['volume'] = last['notional'] = 0.0
            self.push(last)
        self.valid = False

    def __getattr__(self, name):
        try:
            return self._a[name]
        except KeyError:
            raise AttributeError(name) from None


class LiveData:
    """The parts of a backtest's `data` that on_bar reads, from live bars and
    the relay's positions: close, open, high, low, volume, notional and ts
    (straight off it with one ticker, or through data['AAPL']), position(),
    position_state(), exogenous(ticker), ts and tickers.

    exogenous: {ticker: sidecar} as rr.backtest() takes it (an .exo.bin path
    or {time: value}). A feed adds values as they arrive with
    set_exogenous(ticker, time, value)."""

    def __init__(self, tickers, lookback, relay, exogenous=None):
        self.tickers = list(tickers)
        self._w = {t: TickerWindow(lookback) for t in self.tickers}
        self._relay = relay
        self.ts = 0
        self._exo = ExoStore(self.tickers)
        for t, sidecar in (exogenous or {}).items():
            self._exo.load(t, sidecar)

    def exogenous(self, ticker):
        """The ticker's most recent sidecar value at or before this bar, as
        bytes, or None: what data.exogenous(ticker) gives in a backtest."""
        return self._exo.at(ticker, self.ts)

    def set_exogenous(self, ticker, t, value):
        """A value that arrived at time t (epoch seconds, datetime or date):
        visible from the first bar at or after t."""
        self._exo.set(ticker, t, value)

    def push(self, ticker, bar):
        self.push_step([(ticker, bar)])

    def push_step(self, step):
        """One step's bars, [(ticker, bar), ...] that closed together (see
        live_steps.py): those tickers are fresh, the others carried forward."""
        fresh = {}
        for ticker, bar in step:
            fresh[ticker] = bar
        for t, w in self._w.items():
            if t in fresh:
                w.push(fresh[t])
            else:
                w.carry()
        self.ts = max(int(b['ts']) for b in fresh.values()) if fresh else self.ts

    def __getitem__(self, ticker):
        return self._w[ticker]

    def __getattr__(self, name):
        if len(self.tickers) != 1:
            raise AttributeError(f'{name}: name the ticker, data[ticker].{name}')
        return getattr(self._w[self.tickers[0]], name)

    def position_state(self, ticker=None):
        return self._relay.positions()[ticker or self.tickers[0]]

    def position(self, ticker=None):
        return self.position_state(ticker)['qty']


def replay(path):
    """Closed bars from a CSV, one at a time, as a feed would deliver them."""
    for bar in rr.load_csv(path):
        yield bar


def alpaca(symbol, warmup):
    """One ticker's Alpaca 1-minute bars as (bar, live): crypto (BTC/USD) with
    no key, stocks from the free IEX feed with one. live_steps.py has several."""
    sys.path.insert(0, str(HERE.parent))
    feed = ls.poll_steps(ls.alpaca_closed([symbol]), [symbol], warmup, 60,
                         history_minutes=None if '/' in symbol else 4 * 1440)
    return ((bar, live) for step, live in feed for _, bar in step)


def ccxt_bars(ex, symbol, warmup):
    """The exchange's own closed 1-minute bars, as alpaca() gives them."""
    feed = ls.poll_steps(ls.ccxt_closed(ex, [symbol]), [symbol], warmup, 60)
    return ((bar, live) for step, live in feed for _, bar in step)


def parse_limits(text):
    """'max_notional=5000,max_position=20,symbols=SPY;QQQ,max_position@SPY=50'
    or a JSON file ({"per_symbol": {"SPY": {"max_position": 50}}, ...})."""
    if not text:
        return None
    if pathlib.Path(text).is_file():
        return json.loads(pathlib.Path(text).read_text())
    out = {}
    for part in text.split(','):
        key, _, value = part.partition('=')
        key, at, sym = key.strip().partition('@')
        if at:
            out.setdefault('per_symbol', {}).setdefault(sym.strip(), {})[key] = value.strip()
        else:
            out[key] = value.strip().replace(';', ',')
    return out


def make_broker(venue, live, limits):
    """The venue's broker; with live, after the typed account id."""
    confirm = None
    if live:
        confirm = input('Real money. Type the account id to trade with: ').strip()
    mode = 'live' if live else ('sandbox' if venue.startswith('ccxt:') else 'paper')
    kw = {'mode': mode, 'confirm_live': confirm, 'limits': limits}
    if venue == 'alpaca':
        from alpaca_broker import AlpacaBroker
        broker = AlpacaBroker(**kw)
        about = f'cash {broker.account.get("cash", "?")}, equity {broker.account.get("equity", "?")}'
    elif venue.startswith('ccxt:'):
        from ccxt_broker import CcxtBroker
        broker = CcxtBroker(venue.split(':', 1)[1], **kw)
        about = ''
    elif venue == 'ibkr':
        from ibkr_broker import IbkrBroker
        broker = IbkrBroker(**kw)
        about = ''
    else:
        raise ValueError(f'unknown venue {venue}: alpaca, ccxt:<exchange id> or ibkr')
    acct = broker.account
    if isinstance(acct, dict):
        acct = acct.get('account_number', '')
    print(f'{broker.core.venue} account {acct}' + (f', {about}' if about else ''))
    if live:
        shown = {k: v for k, v in broker.limits.items() if v is not None}
        print(f'limits {shown}')
        if input('Start real-money trading? Type yes: ').strip() != 'yes':
            broker.close()
            sys.exit('not started')
    return broker


def load_strategy(path):
    """A file's on_bar: a module-level function, else its one object or class
    with on_bar (a class is made once)."""
    import inspect
    import runpy
    module = runpy.run_path(str(path), run_name='__strategy__')
    if callable(module.get('on_bar')):
        return module['on_bar'], module.get('lookback')
    found = [v for k, v in module.items() if not k.startswith('_') and hasattr(v, 'on_bar')
             and not (inspect.isclass(v) and v.__module__ != '__strategy__')]
    if len(found) != 1:
        sys.exit(f'{path}: one on_bar function, or one class or object with on_bar')
    obj = found[0]() if inspect.isclass(found[0]) else found[0]
    return obj.on_bar, getattr(obj, 'lookback', None)


def split(text):
    return [s.strip() for s in (text or '').split(',') if s.strip()]


def sidecars(values, tickers, ap):
    """--exogenous PATH (one ticker) or TICKER=PATH, as many as wanted."""
    out = {}
    for v in values or []:
        t, _, path = v.rpartition('=')
        t = t or (tickers[0] if len(tickers) == 1 else '')
        if t not in tickers:
            ap.error(f'--exogenous {v}: name the ticker, TICKER=PATH, one of {", ".join(tickers)}')
        if not pathlib.Path(path).is_file():
            ap.error(f'no sidecar at {path}')
        out[t] = path
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('csv', nargs='*', help='bar files to replay, merged on one clock '
                    '(default sample_data/SAMPLE_5min.csv)')
    ap.add_argument('--alpaca', metavar='SYMBOLS', help="Alpaca's bars: BTC/USD, or SPY with a key; "
                    'several as SPY,QQQ')
    ap.add_argument('--symbol', metavar='SYMBOLS', help="with --venue ccxt:<id> or ibkr, the "
                    "venue's own bars; several as BTC/USDT,ETH/USDT")
    ap.add_argument('--interval', type=int, default=1, metavar='MIN', help='live bar minutes (1)')
    ap.add_argument('--strategy', metavar='PATH', help='a strategy file in place of the quickstart '
                    "(needed for several tickers)")
    ap.add_argument('--venue', metavar='VENUE', help='alpaca, ccxt:<exchange id> or ibkr')
    ap.add_argument('--alpaca-paper', action='store_true', help='the same as --venue alpaca')
    ap.add_argument('--live', action='store_true', help='real money, after a typed confirmation')
    ap.add_argument('--limits', metavar='K=V,...', help='max_notional=,max_position=,... or a '
                    'JSON file (also REAMER_LIVE_* variables)')
    ap.add_argument('--exogenous', metavar='[TICKER=]PATH', action='append', help='an .exo.bin '
                    'sidecar, read as data.exogenous(ticker) as in a backtest; once per ticker')
    args = ap.parse_args()
    venue = 'alpaca' if args.alpaca_paper else args.venue
    if venue and not (args.alpaca or (args.symbol and venue.split(':')[0] in ('ccxt', 'ibkr'))):
        ap.error('a venue trades live bars: --alpaca SYMBOLS, or --symbol SYMBOLS with ccxt or ibkr')
    if args.symbol and not venue:
        ap.error('--symbol takes its bars from the venue: add --venue ccxt:<id> or ibkr')
    if args.live and not venue:
        ap.error('--live needs --venue')
    files = args.csv or [HERE.parent / 'sample_data' / 'SAMPLE_5min.csv']
    tickers = split(args.alpaca or args.symbol) or (
        ['SAMPLE'] if len(files) == 1 else [pathlib.Path(f).stem for f in files])
    if len(set(tickers)) != len(tickers):
        ap.error('each ticker once')
    exo = sidecars(args.exogenous, tickers, ap)
    strategy, lookback = load_strategy(args.strategy) if args.strategy else (on_bar, LOOKBACK)
    lookback = int(lookback or LOOKBACK)
    if len(tickers) > 1 and not args.strategy:
        ap.error("the quickstart trades one ticker: give --strategy for several")

    if venue:
        try:
            broker = make_broker(venue, args.live, parse_limits(args.limits))
        except Exception as e:      # no keys, no TWS, a refused account: say why
            sys.exit(str(e))
    else:
        broker = PaperBroker()
    stop = broker if venue else contextlib.nullcontext()
    with stop, Receiver(default_address('reamer-live-paper'), broker) as receiver, \
            rr.Relay(receiver.address, tickers) as relay:
        data = LiveData(tickers, lookback, relay, exogenous=exo or None)
        every = 60 * args.interval
        if args.alpaca:
            sys.path.insert(0, str(HERE.parent))
            stocks = any('/' not in t for t in tickers)
            feed = ls.poll_steps(ls.alpaca_closed(tickers, every), tickers, lookback, every,
                                 history_minutes=4 * 1440 if stocks else None)
        elif args.symbol and venue == 'ibkr':
            feed = ls.poll_steps(ls.ibkr_closed(broker, tickers, every), tickers, lookback, every,
                                 history_minutes=4 * 1440)
        elif args.symbol:
            feed = ls.poll_steps(ls.ccxt_closed(broker.ex, tickers, every), tickers, lookback, every)
        else:
            feed = ls.replay_steps(dict(zip(tickers, files)))
        shown = {}
        try:
            for step, live in feed:
                for t, bar in step:
                    broker.mark(t, bar)           # fill what rests from earlier bars
                relay.poll(0)                     # and read those fills back
                data.push_step(step)
                stamp = time.strftime('%Y-%m-%d %H:%M', time.gmtime(data.ts))
                for t in exo:
                    if data.exogenous(t) != shown.get(t):
                        shown[t] = v = data.exogenous(t)   # what on_bar reads, as it changes
                        print(stamp, t, 'exogenous',
                              v.decode('utf-8', 'replace') if v is not None else '(none)')
                if (args.alpaca or args.symbol) and live:
                    print(stamp, ', '.join(f'{t} {b["close"]:g}' for t, b in step))
                orders = strategy(data) if live else None
                if orders is not None and not (isinstance(orders, (list, tuple)) and not orders):
                    ids = relay.send(orders)
                    broker.wait_for(relay.messages)  # resting before the next bar
                    held = ', '.join(f'{t} {data.position(t):g}' for t in tickers)
                    print(stamp, f'sent order {ids}, position {held}')
        except KeyboardInterrupt:
            pass
        relay.poll(100)
        print(f'{len(broker.fills)} fills, {relay.sent} orders sent')
        for t in tickers:
            state = relay.positions()[t]
            print(f'{t} position {state["qty"]:g} at {state["avg_entry_price"]:g}')


if __name__ == '__main__':
    try:
        main()
    except rr.EvaluationLimit:
        sys.exit(1)   # the engine has printed why: the relay needs a licence
