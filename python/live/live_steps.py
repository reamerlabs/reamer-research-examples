"""Bars from several tickers as portfolio steps, the way a backtest runs them.

A backtest runs every ticker on one wall clock: each moment rows close is
one step, on_bar runs once for it, and a ticker with no row closing then
carries its last bar forward (EXECUTION_SPEC.md section 14). These feeds give
live bars the same shape: each item is (step, live), where step is a list of
(ticker, bar) that closed together, oldest step first. A replay closes each
row at its ticker's next row, as the backtest does; a live feed closes a bar
when the venue says it has closed.

    replay_steps({'AUDUSD': 'AUDUSD.csv', 'NZDUSD': 'NZDUSD.csv'})
    poll_steps(closed_since, tickers, warmup, interval)

poll_steps works with any source that can say which bars have closed:
alpaca_closed, ccxt_closed and ibkr_closed below. A step waits for every
ticker's bar at that time, or for one more poll when a ticker is slow or had
no trades; a bar that arrives after its step ran is a step of its own.
"""
import heapq
import time

import reamer_research as rr


def by_time(items, key=lambda bar: int(bar['ts'])):
    """(ticker, bar) items sorted by key(bar), as steps: one list per key."""
    step, at = [], None
    for ticker, bar in items:
        k = key(bar)
        if step and k != at:
            yield step
            step = []
        step.append((ticker, bar))
        at = k
    if step:
        yield step


def read_bars(path):
    path = str(path)
    return rr.read_bin(path) if path.lower().endswith('.bin') else rr.load_csv(path)


def closes(bars):
    """When each row closes on the backtest's clock: at its ticker's next
    distinct ts, the last row after the ticker's first gap."""
    ts = [int(b['ts']) for b in bars]
    later = sorted(set(ts))
    gap = later[1] - later[0] if len(later) > 1 else 0
    nxt = {a: b for a, b in zip(later, later[1:])}
    return [nxt.get(t, t + gap) for t in ts]


def replay_steps(paths):
    """Each file's bars ({ticker: .csv or .bin path}, or bar arrays) merged
    into the steps a backtest of the same files runs, in the same order: cut
    to the range every ticker covers, each row closing at its ticker's next."""
    order = {t: i for i, t in enumerate(paths)}

    def tagged(ticker, bars):
        for close, bar in zip(closes(bars), bars):
            yield close, order[ticker], ticker, bar
    loaded = {t: read_bars(p) if isinstance(p, (str, bytes)) or hasattr(p, '__fspath__') else p
              for t, p in paths.items()}
    have = [b for b in loaded.values() if len(b)]
    if len(have) > 1:             # every ticker over the same range, as a backtest cuts it
        lo, hi = max(int(b['ts'][0]) for b in have), min(int(b['ts'][-1]) for b in have)
        loaded = {t: b[(b['ts'] >= lo) & (b['ts'] <= hi)] if len(b) else b
                  for t, b in loaded.items()}
    merged = heapq.merge(*(tagged(t, b) for t, b in loaded.items()), key=lambda x: x[:2])
    for step in by_time(((t, (c, b)) for c, _, t, b in merged), key=lambda cb: cb[0]):
        yield [(t, b) for t, (_, b) in step], True


def poll_steps(closed_since, tickers, warmup, interval, history_minutes=None,
               sleep=time.sleep, clock=time.time):
    """Live steps from closed_since(minutes) -> {ticker: [closed bars]},
    polled 5 s after each interval (seconds) closes. The last `warmup`
    closed bars per ticker within history_minutes (default four times the
    warm-up) come first as history, with live False."""
    tickers = list(tickers)
    history = closed_since(history_minutes or max(10, warmup * interval * 4 // 60))
    last, items = {}, []
    for t in tickers:
        bars = list(history.get(t, []))[-warmup:] if warmup else []
        items += [(t, b) for b in bars]
        last[t] = int(bars[-1]['ts']) if bars else 0
    items.sort(key=lambda x: (int(x[1]['ts']), tickers.index(x[0])))
    for step in by_time(items):
        yield step, False
    pending, waited, late = {}, set(), []
    newest = max(last.values() or [0])
    while True:
        sleep(max(0.0, interval - clock() % interval + 5))
        for t, bars in closed_since(max(10, 3 * interval // 60)).items():
            for bar in bars:
                ts = int(bar['ts'])
                if t in last and ts > last[t]:
                    last[t] = ts
                    if ts <= newest:
                        late.append((t, bar))      # its step already ran
                    else:
                        pending.setdefault(ts, {})[t] = bar
        late.sort(key=lambda x: (int(x[1]['ts']), tickers.index(x[0])))
        for step in by_time(late):           # a bar after its step ran: its own step
            yield step, True
        late = []
        ready = [ts for ts, got in pending.items() if len(got) == len(tickers) or ts in waited]
        cut = max(ready) if ready else None
        for ts in sorted(pending):
            if cut is None or ts > cut:
                break
            got = pending.pop(ts)
            newest = ts
            yield [(t, got[t]) for t in tickers if t in got], True
        waited = set(pending)


def minutes_label(interval, unit_min, unit_hour):
    m = interval // 60
    return f'{m // 60}{unit_hour}' if m >= 60 and m % 60 == 0 else f'{m}{unit_min}'


def alpaca_closed(symbols, interval=60):
    """closed_since for Alpaca's bars: crypto (BTC/USD) with no key, stocks
    from the free IEX feed with one (ALPACA_API_KEY_ID, ALPACA_API_SECRET_KEY)."""
    from fetchers.alpaca_bars import fetch_alpaca_crypto, fetch_alpaca_stocks
    frame = minutes_label(interval, 'Min', 'Hour')

    def closed_since(minutes):
        now = clock_now()
        start = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now - 60 * minutes))
        end = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))
        out = {}
        for fetch, group in ((fetch_alpaca_crypto, [s for s in symbols if '/' in s]),
                             (fetch_alpaca_stocks, [s for s in symbols if '/' not in s])):
            for s in group:              # one at a time: a symbol with no bars yet is fine
                try:
                    bars = fetch([s], frame, start, end)[s]
                except RuntimeError:
                    bars = []
                out[s] = [b for b in bars if b['ts'] + interval <= now]
        return out
    return closed_since


def ccxt_closed(ex, symbols, interval=60):
    """closed_since for an exchange's own bars, through ccxt."""
    frame = minutes_label(interval, 'm', 'h')

    def closed_since(minutes):
        now = clock_now()
        out = {}
        for s in symbols:
            rows = ex.fetch_ohlcv(s, frame, int((now - 60 * minutes) * 1000))
            out[s] = [{'ts': int(r[0] // 1000), 'open': r[1], 'high': r[2], 'low': r[3],
                       'close': r[4], 'volume': r[5], 'notional': r[4] * r[5]}
                      for r in rows if r[0] / 1000 + interval <= now]
        return out
    return closed_since


def ibkr_closed(broker, symbols, interval=60):
    """closed_since for IB's historical bars, through the IbkrBroker's own
    TWS or IB Gateway session: midpoints for forex, trades otherwise."""
    from ibkr_sync import ib_call
    m = interval // 60
    size = minutes_label(interval, ' mins', ' hours').replace('1 hours', '1 hour')
    if m == 1:
        size = '1 min'

    def closed_since(minutes):
        now = clock_now()
        out = {}
        for s in symbols:
            c = broker.contract_of(s)
            show = {'CASH': 'MIDPOINT', 'CRYPTO': 'AGGTRADES'}.get(c.secType, 'TRADES')
            secs = 60 * minutes
            dur = f'{secs} S' if secs <= 86400 else f'{-(-secs // 86400)} D'
            rows = ib_call(broker, broker.ib.reqHistoricalDataAsync, c, '', dur, size,
                           show, False, 2) or []
            bars = []
            for r in rows:
                ts = int(r.date.timestamp())
                vol = max(float(r.volume), 0.0)
                if ts + interval <= now:
                    bars.append({'ts': ts, 'open': r.open, 'high': r.high, 'low': r.low,
                                 'close': r.close, 'volume': vol, 'notional': r.close * vol})
            out[s] = bars
        return out
    return closed_since


def clock_now():
    return time.time()
