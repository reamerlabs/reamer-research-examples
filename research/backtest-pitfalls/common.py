"""Shared pieces for the backtest-pitfalls measurements: bars, costs, strategies' building blocks,
and daily statistics marked from the fills Reamer Research reports."""
import numpy as np, pandas as pd, reamer_research as rr

# Costs on every run: $0.005 a share commission on each fill, a 1-cent spread around the bar
# prices (bars read as midpoints). Fills are the engine's: an order returned from on_bar
# fills from the next bar's first tick.
COSTS = dict(commission_per_unit=0.005, commission_mode='round_trip', spread=0.01, ohlcv_type='midpoint')
DATA = 'data'


def load(t, adjusted=True, start=None, end=None):
    """Daily bars from data/{t}_1d.csv. adjusted=True scales open/high/low by the close's
    dividend-and-split factor, so the bars are total-return prices; False gives the prices
    that traded (splits undone as well)."""
    d = pd.read_csv(f'{DATA}/{t}_1d.csv', index_col=0, parse_dates=True)
    if adjusted:
        f = d['Adj Close'] / d['Close']
    else:   # Yahoo's Close is split-adjusted; undo the splits to get the traded price
        f = pd.Series(1.0, index=d.index)
        for dt, k in d['Stock Splits'][d['Stock Splits'] > 0].items():
            f[d.index < dt] *= k
    b = pd.DataFrame({'open': d.Open * f, 'high': d.High * f, 'low': d.Low * f,
                      'close': d.Close * f if not adjusted else d['Adj Close'], 'volume': d.Volume})
    b.index = b.index.tz_localize('UTC')
    return b.loc[start:end]


def ts(s):
    return int(pd.Timestamp(s, tz='UTC').timestamp())


def marked_equity(result, closes, initial):
    """Daily equity from the run's own fills (result.json()['trade_log']), marked at each
    day's close. closes is {ticker: Series of closes}. Bracket exits are not in trade_log,
    so this is for runs that exit with orders."""
    j = result.json()
    days = sorted(set().union(*[c.index for c in closes.values()]))
    idx = pd.DatetimeIndex(days)
    cash = pd.Series(0.0, index=idx)
    pos = {t: pd.Series(0.0, index=idx) for t in closes}
    for f in j['trade_log']:
        at = pd.Timestamp(f['timestamp'], tz='UTC')
        q = f['qty'] if f['side'] == 'long' else -f['qty']
        cash[at] -= q * f['price'] + f['fees']
        pos[f['ticker']][at] += q
    eq = initial + cash.cumsum()
    for t, c in closes.items():
        eq += pos[t].cumsum() * c.reindex(idx).ffill().fillna(0)
    return eq


def stats(eq):
    """CAGR, Sharpe (daily, 252), max drawdown and total return of a daily equity series."""
    r = eq.pct_change().dropna()
    yrs = len(r) / 252
    sharpe = r.mean() / r.std() * np.sqrt(252) if r.std() > 0 else 0.0
    return dict(cagr=round(((eq.iloc[-1] / eq.iloc[0]) ** (1 / yrs) - 1) * 100, 2), sharpe=round(sharpe, 2),
                maxdd=round((1 - eq / eq.cummax()).max() * 100, 1), total=round((eq.iloc[-1] / eq.iloc[0] - 1) * 100, 1))


def sharpe(eq):
    r = eq.pct_change().dropna()
    return r.mean() / r.std() * np.sqrt(252) if r.std() > 0 else 0.0


class Rsi:
    """Wilder's RSI, updated one close at a time."""
    def __init__(self, n):
        self.n, self.prev, self.up, self.dn, self.count = n, None, 0.0, 0.0, 0

    def update(self, close):
        if self.prev is not None:
            d = close - self.prev
            a = 1 / self.n
            if self.count == 0:
                self.up, self.dn = max(d, 0), max(-d, 0)
            else:
                self.up += a * (max(d, 0) - self.up)
                self.dn += a * (max(-d, 0) - self.dn)
            self.count += 1
        self.prev = close
        if self.count < self.n:
            return None
        return 100.0 if self.dn == 0 else 100 - 100 / (1 + self.up / self.dn)


class AllIn:
    """Long-or-flat with the whole account. Subclasses define want(d) -> True/False/None
    (None: no decision yet). The strategy keeps its own cash figure for sizing, from the
    entry price and fees the engine reports and the exit bar's open; the engine keeps the
    real accounting. from_ts gates the first entry."""
    lookback = 1
    fraction = 0.995

    def __init__(self, initial=10_000, from_ts=0):
        self.cash, self.from_ts, self.qty, self.entry = initial, from_ts, 0.0, 0.0

    def on_bar(self, d):
        held = d.position()
        if held and not self.qty:                      # entry filled on this bar
            self.qty, self.entry = held, d.position_state()['avg_entry_price']
            self.cash -= self.qty * self.entry + COSTS['commission_per_unit'] * self.qty
        elif self.qty and not held:                    # exit filled on this bar, near its open
            self.cash += self.qty * d.open[-1] - COSTS['commission_per_unit'] * self.qty
            self.qty = 0.0
        w = self.want(d)
        if w is None or d.ts < self.from_ts:
            return None
        if w and not held:
            return rr.buy_market(self.cash * self.fraction / d.close[-1])
        if not w and held:
            return rr.close_position()

    def want(self, d):
        raise NotImplementedError
