"""Survivorship in Reamer Research: today's S&P 500 members held at equal weight over the last ten
years, against RSP (Invesco S&P 500 Equal Weight ETF, which held each year's actual members) and SPY.
Run fetch_sp500.py first. Only members with bars from the window's first day are included.
Rebalanced to equal weight at the start of each quarter (RSP's index rebalances quarterly):
on_bar takes at most 64 orders a call, so the orders go out 64 a bar over the quarter's first 8 bars,
each sized from the first bar's closes. Costs and fills: common.COSTS. Writes results/survivors.json. Needs a licence: the
run has hundreds of tickers."""
import json
from pathlib import Path
import numpy as np, pandas as pd, reamer_research as rr
from common import COSTS, AllIn, marked_equity, stats

SRC = Path('data/sp500')
members = json.loads((SRC / 'members.json').read_text())

FIXED = {}
def bars(t):
    """Yahoo's adjusted bars now and then put an open or close a rounding error outside the
    high-low range, and the engine refuses such a bar: widen the range to include them."""
    d = pd.read_csv(SRC / f'{t}.csv', index_col=0, parse_dates=True)
    d.index = d.index.tz_localize('UTC') if d.index.tz is None else d.index
    hi, lo = d[['open', 'high', 'close']].max(axis=1), d[['open', 'low', 'close']].min(axis=1)
    n = int(((hi > d.high) | (lo < d.low)).sum())
    if n:
        FIXED[t] = n
    return d.assign(high=hi, low=lo)

spy = bars('SPY'); first, days = spy.index[0], len(spy)
book = {}
for t in members:
    if (SRC / f'{t}.csv').exists():
        b = bars(t)
        if b.index[0] == first and len(b) > 0.95 * days:
            book[t] = b
print(len(book), 'of', len(members), 'members have bars from', first.date())


class EqualWeight:
    """Equal weight across every ticker, rebalanced on the first bar of each quarter. Keeps a
    cash figure for sizing from the fills it sees (at the fill bar's open); the engine keeps the
    real accounting."""
    lookback = 1

    def __init__(self, initial):
        self.cash, self.quarter, self.held, self.queue = initial, None, {}, []

    def on_bar(self, d):
        for t in d.tickers:                                   # book fills from the last rebalance
            q = d.position(t)
            dq = q - self.held.get(t, 0.0)
            if dq:
                self.cash -= dq * d[t].open[-1] + abs(dq) * COSTS['commission_per_unit']
                self.held[t] = q
        quarter = pd.Timestamp(int(d.ts), unit='s').to_period('Q')
        if quarter == self.quarter:
            out, self.queue = self.queue[:64], self.queue[64:]
            return out or None
        self.quarter = quarter
        px = {t: d[t].close[-1] for t in d.tickers}
        equity = self.cash + sum(self.held.get(t, 0.0) * px[t] for t in d.tickers)
        target = equity * 0.99 / len(d.tickers)
        out = []
        for t in d.tickers:
            dq = target / px[t] - self.held.get(t, 0.0)
            if abs(dq) * px[t] < 1:
                continue
            out.append(rr.buy_market(dq, ticker=t) if dq > 0 else rr.close_position(-dq, ticker=t))
        out.sort(key=lambda o: o.get('side') == 'buy')   # reductions go out first
        out, self.queue = out[:64], out[64:]
        return out


class BuyHold(AllIn):
    def want(self, d): return True


INITIAL = 1_000_000
r = rr.backtest(EqualWeight(INITIAL), book, initial_capital=INITIAL, leverage=1.1, **COSTS)
eq = marked_equity(r, {t: b.close for t, b in book.items()}, INITIAL)
R = dict(members_listed=len(members), members_with_full_history=len(book),
         window=[str(eq.index[0].date()), str(eq.index[-1].date())], rejected_orders=r.summary['rejected_orders'],
         bars_widened=sum(FIXED.get(t, 0) for t in book), bars_total=sum(len(b) for b in book.values()),
         survivors=stats(eq), missing=sorted(set(members) - set(book)))
for t in ['RSP', 'SPY']:
    b = {t: bars(t)}
    rb = rr.backtest(BuyHold(INITIAL), b, initial_capital=INITIAL, leverage=1.1, **COSTS)
    R[t] = stats(marked_equity(rb, {t: b[t].close}, INITIAL))
json.dump(R, open('results/survivors.json', 'w'), indent=1)
print({k: v for k, v in R.items() if k != 'missing'}, len(R['missing']))
