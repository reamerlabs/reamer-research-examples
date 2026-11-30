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

Exogenous data: --exogenous spy.exo.bin gives on_bar data.exogenous(ticker)
from the backtest's sidecar; LiveData.set_exogenous() adds values live.

Real money: add --live and --limits max_notional=5000,max_position=20 (plus
symbols=, max_qty=, max_open_orders= if wanted). The script asks you to type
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
        for t, w in self._w.items():
            w.valid = t == ticker     # the others are carried forward
        self._w[ticker].push(bar)
        self.ts = int(bar['ts'])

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
    """Alpaca's 1-minute bars, each once its minute has closed: crypto
    (BTC/USD) with no key, stocks from the free IEX feed with one. The first
    `warmup` closed bars fill the window without trading on them."""
    sys.path.insert(0, str(HERE.parent))
    from fetchers.alpaca_bars import fetch_alpaca_crypto, fetch_alpaca_stocks
    fetch = fetch_alpaca_crypto if '/' in symbol else fetch_alpaca_stocks

    def closed_since(minutes):
        now = time.time()
        start = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now - 60 * minutes))
        end = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))
        try:
            bars = fetch([symbol], '1Min', start, end)[symbol]
        except RuntimeError:          # no trades yet in that span
            return []
        return [b for b in bars if b['ts'] + 60 <= now]

    history = closed_since(warmup * 4 if '/' in symbol else 4 * 24 * 60)[-warmup:]
    for bar in history:
        yield bar, False
    last = int(history[-1]['ts']) if history else 0
    while True:
        time.sleep(60 - time.time() % 60 + 5)   # 5 s after each minute closes
        for bar in closed_since(10):
            if bar['ts'] > last:
                last = int(bar['ts'])
                yield bar, True


def ccxt_bars(ex, symbol, warmup):
    """The exchange's own closed 1-minute bars, as alpaca() gives them."""
    def closed_since(minutes):
        now = time.time()
        rows = ex.fetch_ohlcv(symbol, '1m', int((now - 60 * minutes) * 1000))
        return [{'ts': int(r[0] // 1000), 'open': r[1], 'high': r[2], 'low': r[3],
                 'close': r[4], 'volume': r[5], 'notional': r[4] * r[5]}
                for r in rows if r[0] / 1000 + 60 <= now]

    history = closed_since(warmup * 2)[-warmup:]
    for bar in history:
        yield bar, False
    last = history[-1]['ts'] if history else 0
    while True:
        time.sleep(60 - time.time() % 60 + 5)
        for bar in closed_since(10):
            if bar['ts'] > last:
                last = bar['ts']
                yield bar, True


def parse_limits(text):
    """'max_notional=5000,max_position=20,symbols=SPY;QQQ' or a JSON file."""
    if not text:
        return None
    if pathlib.Path(text).is_file():
        return json.loads(pathlib.Path(text).read_text())
    out = {}
    for part in text.split(','):
        key, _, value = part.partition('=')
        out[key.strip()] = value.strip().replace(';', ',')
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
        shown = {k: v for k, v in broker.limits.items() if v}
        print(f'limits {shown}')
        if input('Start real-money trading? Type yes: ').strip() != 'yes':
            broker.close()
            sys.exit('not started')
    return broker


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('csv', nargs='?', default=HERE.parent / 'sample_data' / 'SAMPLE_5min.csv')
    ap.add_argument('--alpaca', metavar='SYMBOL', help="Alpaca's bars: BTC/USD, or SPY with a key")
    ap.add_argument('--symbol', metavar='SYMBOL', help="with --venue ccxt:<id>, its own bars")
    ap.add_argument('--venue', metavar='VENUE', help='alpaca, ccxt:<exchange id> or ibkr')
    ap.add_argument('--alpaca-paper', action='store_true', help='the same as --venue alpaca')
    ap.add_argument('--live', action='store_true', help='real money, after a typed confirmation')
    ap.add_argument('--limits', metavar='K=V,...', help='max_notional=,max_position=,... or a '
                    'JSON file (also REAMER_LIVE_* variables)')
    ap.add_argument('--exogenous', metavar='PATH', help='an .exo.bin sidecar for the ticker, '
                    'read as data.exogenous(ticker) as in a backtest')
    args = ap.parse_args()
    if args.exogenous and not pathlib.Path(args.exogenous).is_file():
        ap.error(f'no sidecar at {args.exogenous}')
    venue = 'alpaca' if args.alpaca_paper else args.venue
    if venue and not (args.alpaca or (args.symbol and venue.startswith('ccxt:'))):
        ap.error('a venue trades live bars: --alpaca SYMBOL, or --symbol SYMBOL with ccxt')
    if args.live and not venue:
        ap.error('--live needs --venue')

    ticker = args.alpaca or args.symbol or 'SAMPLE'
    if venue:
        try:
            broker = make_broker(venue, args.live, parse_limits(args.limits))
        except Exception as e:      # no keys, no TWS, a refused account: say why
            sys.exit(str(e))
    else:
        broker = PaperBroker()
    stop = broker if venue else contextlib.nullcontext()
    with stop, Receiver(default_address('reamer-live-paper'), broker) as receiver, \
            rr.Relay(receiver.address, [ticker]) as relay:
        data = LiveData([ticker], LOOKBACK, relay,
                        exogenous={ticker: args.exogenous} if args.exogenous else None)
        if args.alpaca:
            feed = alpaca(ticker, LOOKBACK)
        elif args.symbol:
            feed = ccxt_bars(broker.ex, ticker, LOOKBACK)
        else:
            feed = ((b, True) for b in replay(args.csv))
        shown = None
        try:
            for bar, live in feed:
                broker.mark(ticker, bar)          # fill what rests from earlier bars
                relay.poll(0)                     # and read those fills back
                data.push(ticker, bar)
                if args.exogenous and data.exogenous(ticker) != shown:
                    shown = data.exogenous(ticker)   # what on_bar would read, as it changes
                    print(time.strftime('%Y-%m-%d %H:%M', time.gmtime(data.ts)), 'exogenous',
                          shown.decode('utf-8', 'replace') if shown is not None else '(none)')
                if (args.alpaca or args.symbol) and live:
                    print(time.strftime('%H:%M', time.gmtime(data.ts)), f'close {bar["close"]:g}')
                orders = on_bar(data) if live else None
                if orders is not None:
                    ids = relay.send(orders)
                    broker.wait_for(relay.messages)  # resting before the next bar
                    print(time.strftime('%Y-%m-%d %H:%M', time.gmtime(data.ts)),
                          f'sent order {ids}, position {data.position():g}')
        except KeyboardInterrupt:
            pass
        relay.poll(100)
        state = relay.positions()[ticker]
        print(f'{len(broker.fills)} fills, {relay.sent} orders sent, '
              f'position {state["qty"]:g} at {state["avg_entry_price"]:g}')


if __name__ == '__main__':
    try:
        main()
    except rr.EvaluationLimit:
        sys.exit(1)   # the engine has printed why: the relay needs a licence
