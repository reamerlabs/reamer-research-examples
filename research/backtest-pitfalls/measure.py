"""Measurements behind seven Reamer Labs FAQ pages, each a Reamer Research backtest.
Daily bars from Yahoo Finance (run fetch_daily.py first), 3 Jan 2005 to 14 Dec 2026; trading
from 3 Jan 2006, so every indicator has its history first. Costs and fills: common.COSTS.
Writes results/daily.json. The full runs need a Reamer Research licence."""
import json, itertools
import numpy as np, pandas as pd, reamer_research as rr
from common import COSTS, load, ts, marked_equity, stats, sharpe, Rsi, AllIn

START = ts('2006-01-03')
OUT = {}
spy = load('SPY')
closes = {'SPY': spy.close}


def run(strategy, bars=None, initial=10_000, leverage=1.1, **kw):
    bars = bars if bars is not None else {'SPY': spy}
    r = rr.backtest(strategy, bars, initial_capital=initial, leverage=leverage, **COSTS, **kw)
    return r, marked_equity(r, {t: b.close for t, b in bars.items()}, initial)['2006-01-03':]


# ---------- Look-ahead: the 200-day rule, decided on the close and filled on the next bar
class Trend(AllIn):
    lookback, delay = 202, 0          # delay=1 decides from the bar before the latest
    def want(self, d):
        c = d.close[:len(d.close) - self.delay]
        if c[0] == 0: return None
        return c[-1] > c[-200:].mean()

class Trend2(Trend):
    delay = 1

class Peek(AllIn):
    """The leak: handed tomorrow's close, it trades today on whether tomorrow closes above
    tomorrow's 200-day average. The table is the bug, built with a backwards shift."""
    def __init__(self, tomorrow, **kw):
        super().__init__(**kw); self.tomorrow = tomorrow
    def want(self, d):
        return self.tomorrow.get(int(d.ts))

class BuyHold(AllIn):
    def want(self, d): return True

above = spy.close > spy.close.rolling(200).mean()
tomorrow = {int(t.timestamp()): bool(v) for t, v in above.shift(-1).dropna().items()}
r_tr, eq_tr = run(Trend(from_ts=START))
_, eq_peek = run(Peek(tomorrow, from_ts=START))
_, eq_tr2 = run(Trend2(from_ts=START))
_, eq_bh = run(BuyHold(from_ts=START))
OUT['lookahead'] = {
    'rule': 'SPY long when the close is above its 200-day average, else flat; decided on the close, filled from the next bar; 2006-01-03 to 2026-12-14',
    'peek_tomorrow': stats(eq_peek), 'next_bar': stats(eq_tr), 'one_bar_late': stats(eq_tr2), 'buy_hold': stats(eq_bh),
    'next_bar_trades': r_tr.summary['closed_trades_count'],
}

# ---------- In-sample / out-of-sample and walk-forward: a 24-setting moving-average crossover grid
class Cross(AllIn):
    def __init__(self, fast, slow, **kw):
        super().__init__(**kw); self.fast, self.slow, self.lookback = fast, slow, slow
    def want(self, d):
        c = d.close
        if c[0] == 0: return None
        return c[-self.fast:].mean() > c.mean()

grid = [(f, s) for f, s in itertools.product([5, 10, 20, 30, 50], [50, 100, 150, 200, 250]) if f < s]
EQ = {g: run(Cross(*g, from_ts=START))[1] for g in grid}
IS, OS = slice('2006-01-01', '2020-12-31'), slice('2021-01-01', '2026-12-14')
is_sh = {g: sharpe(EQ[g][IS]) for g in grid}
os_sh = {g: sharpe(EQ[g][OS]) for g in grid}
best = max(is_sh, key=is_sh.get)
rank_os = pd.Series(os_sh).rank(ascending=False)
OUT['split'] = {
    'grid_size': len(grid), 'in_sample': '2006-2020', 'out_of_sample': '2021-01-04 to 2026-12-14',
    'best_is': list(best), 'best_is_sharpe_is': round(is_sh[best], 2), 'best_is_sharpe_os': round(os_sh[best], 2),
    'best_is_rank_os': int(rank_os[best]),
    'best_os': list(max(os_sh, key=os_sh.get)), 'best_os_sharpe': round(max(os_sh.values()), 2),
    'median_is': round(float(np.median(list(is_sh.values()))), 2), 'median_os': round(float(np.median(list(os_sh.values()))), 2),
    'spearman_is_os': round(float(pd.Series(is_sh).rank().corr(pd.Series(os_sh).rank())), 2),
    'buyhold_sharpe_is': round(sharpe(eq_bh[IS]), 2), 'buyhold_sharpe_os': round(sharpe(eq_bh[OS]), 2),
    'best_is_stats_os': stats(EQ[best][OS]), 'buyhold_stats_os': stats(eq_bh[OS]),
}

rows, chosen, test_r = [], [], []
for y in range(2009, 2027):
    tr, te = slice(f'{y-3}-01-01', f'{y-1}-12-31'), slice(f'{y}-01-01', f'{y}-12-31')
    s_tr = {g: sharpe(EQ[g][tr]) for g in grid}
    b = max(s_tr, key=s_tr.get)
    e = EQ[b][f'{y-1}-12-01':f'{y}-12-31']
    e = e[e.index >= e[:f'{y-1}-12-31'].index[-1]]           # from the last close before the test year
    chosen.append(b); test_r.append(e.pct_change().dropna())
    rows.append(dict(year=y, params=list(b), train_sharpe=round(s_tr[b], 2), test_sharpe=round(sharpe(e), 2),
                     test_return=round((e.iloc[-1] / e.iloc[0] - 1) * 100, 1)))
wf = (1 + pd.concat(test_r)).cumprod()
OUT['walkforward'] = {
    'scheme': '3-year rolling train, 1-year test, 2009 to 2026 (2026 to 14 Dec), the 24-setting grid, best train Sharpe chosen',
    'oos': stats(pd.concat([pd.Series([1.0]), wf]).reset_index(drop=True).set_axis([wf.index[0] - pd.Timedelta(days=1)] + list(wf.index))),
    'avg_train_sharpe': round(np.mean([r['train_sharpe'] for r in rows]), 2),
    'distinct_params': len(set(chosen)), 'changes': sum(chosen[i] != chosen[i-1] for i in range(1, len(chosen))),
    'profitable_years': sum(r['test_return'] > 0 for r in rows), 'years': len(rows),
    'buy_hold_same_span': stats(eq_bh['2008-12-31':]), 'fixed_best_is_same_span': stats(EQ[best]['2008-12-31':]),
    'rows': rows,
}

# ---------- RSI(2) trades: Monte Carlo, how much data, position sizing
class Rsi2(AllIn):
    """Buy when the 2-day RSI is under 10 with the close above its 200-day average;
    sell when the close is back above its 5-day average."""
    lookback = 200
    def __init__(self, **kw):
        super().__init__(**kw); self.rsi = Rsi(2)
    def want(self, d):
        c = d.close; r = self.rsi.update(c[-1])
        if c[0] == 0 or r is None: return None
        if d.position(): return not c[-1] > c[-5:].mean()
        return r < 10 and c[-1] > c.mean()

r_rsi, _ = run(Rsi2(from_ts=START))
T = pd.DataFrame(r_rsi.closed_trades)
rets = T.net_pnl.values / (T.entry_price * T.qty).values          # each trade's return on its own entry
mc = r_rsi.monte_carlo(simulations=10_000, seed=1)
s = r_rsi.summary
OUT['montecarlo'] = {
    'rule': Rsi2.__doc__.strip(), 'trades': len(T), 'win_rate': round(s['win_rate'] * (100 if s['win_rate'] <= 1 else 1), 1),
    'actual_final': round(10_000 + s['net_pnl']), 'actual_maxdd': round(s['equity_drawdown_relative'], 4),
    'mc': {k: (round(v, 4) if isinstance(v, float) else v) for k, v in mc.items()},
}
n20_end = pd.Timestamp(T.close_timestamp.iloc[19], tz='UTC')
r20 = rr.backtest(Rsi2(from_ts=START), {'SPY': spy.loc[:n20_end]}, initial_capital=10_000, leverage=1.1, **COSTS)
mc20 = r20.monte_carlo(simulations=10_000, seed=1)
OUT['montecarlo']['first20'] = dict(trades=r20.summary['closed_trades_count'],
                                    maxdd_p5_50_95=[round(mc20[k], 4) for k in ('max_drawdown_p5', 'max_drawdown_p50', 'max_drawdown_p95')])

def tstat(x): return x.mean() / (x.std(ddof=1) / np.sqrt(len(x)))
OUT['howmuch'] = {
    'tstat_first30': round(tstat(rets[:30]), 2), 'tstat_first100': round(tstat(rets[:100]), 2), 'tstat_all': round(tstat(rets), 2),
    'mean_trade_pct': round(rets.mean() * 100, 3), 'sd_trade_pct': round(rets.std(ddof=1) * 100, 3),
    'first30_span': [T.open_timestamp.iloc[0][:10], T.close_timestamp.iloc[29][:10]],
    'first100_span': [T.open_timestamp.iloc[0][:10], T.close_timestamp.iloc[99][:10]],
    'by_year': {y: int(n) for y, n in T.open_timestamp.str[:4].value_counts().sort_index().items()},
    'trend_2y_sharpes': {y: round(sharpe(eq_tr[f'{y}-01-01':f'{y+1}-12-31']), 2) for y in range(2006, 2025)},
}

class Rsi2Fixed(Rsi2):
    """The same rule with a fixed size per trade: shares, or dollars at the signal close."""
    def __init__(self, shares=None, dollars=None, **kw):
        super().__init__(**kw); self.shares, self.dollars = shares, dollars
    def on_bar(self, d):
        w = self.want(d)
        if w is None or d.ts < self.from_ts: return None
        if w and not d.position():
            return rr.buy_market(self.shares or self.dollars / d.close[-1])
        if not w and d.position():
            return rr.close_position()

raw = {'SPY': load('SPY', adjusted=False)}
sz = {}
for name, strat in [('fixed_100_shares', Rsi2Fixed(shares=100, from_ts=START)), ('fixed_10000_dollars', Rsi2Fixed(dollars=10_000, from_ts=START))]:
    t = pd.DataFrame(rr.backtest(strat, raw, initial_capital=100_000, leverage=1.1, **COSTS).closed_trades)
    y = t.open_timestamp.str[:4].astype(int); early, late = t[y <= 2010], t[y >= 2021]
    sz[name] = dict(trades=len(t), total=round(t.net_pnl.sum()), share_from_2021_on=round(late.net_pnl.sum() / t.net_pnl.sum() * 100, 1),
                    avg_abs_2006_2010=round(early.net_pnl.abs().mean(), 2), avg_abs_2021_on=round(late.net_pnl.abs().mean(), 2),
                    trades_2006_2010=len(early), trades_2021_on=len(late),
                    first_entry=round(t.entry_price.iloc[0], 2), last_entry=round(t.entry_price.iloc[-1], 2))
OUT['sizing'] = sz

class TrendVol(Trend):
    """The 200-day rule sized at entry to a 10% yearly volatility from the last 60 days, at most 2x."""
    lookback = 202
    def on_bar(self, d):
        c = d.close
        if c[0] != 0:
            vol = np.diff(np.log(c[-61:])).std() * np.sqrt(252)
            self.fraction = 0.995 * min(0.10 / vol, 2.0)
        return super().on_bar(d)

vt = {}
for t in ['SPY', 'QQQ', 'TLT', 'GLD']:
    b = {t: load(t)}
    _, e1 = run(Trend(from_ts=START), b)
    _, e2 = run(TrendVol(from_ts=START), b, leverage=2.2)
    v = lambda e: round(e.pct_change().std() * np.sqrt(252) * 100, 1)
    vt[t] = dict(full_account_vol=v(e1), vol_target_vol=v(e2), full_account=stats(e1), vol_target=stats(e2))
OUT['sizing']['trend_vol_by_asset'] = vt

# ---------- Adjusted vs unadjusted
_, eq_raw = run(BuyHold(from_ts=START), raw)
d = pd.read_csv('data/SPY_1d.csv', index_col=0, parse_dates=True)
OUT['adjusted'] = {'spy_buy_hold_traded_prices': stats(eq_raw), 'spy_buy_hold_adjusted': stats(eq_bh),
                   'spy_dividends_2006_on_per_share': round(d['Dividends']['2006-01-01':].sum(), 2)}

class HoldWithStop:
    """Buy on the first bar with a stop 25% under the close, and hold."""
    lookback = 1
    def __init__(self): self.done = False
    def on_bar(self, d):
        if not self.done:
            self.done = True
            return rr.buy_market(10, stop_loss=d.close[-1] * 0.75)

for t, a, z in [('AAPL', '2020-08-03', '2020-09-30'), ('NVDA', '2024-05-01', '2024-07-31')]:
    o = {}
    for kind in (False, True):
        bars = load(t, adjusted=kind, start=a, end=z)
        r = rr.backtest(HoldWithStop(), {t: bars}, initial_capital=100_000, **COSTS)
        ct = [c for c in r.closed_trades if c['close_timestamp'][:10] < z]   # the run closes what is still open at its end
        o['adjusted' if kind else 'traded_prices'] = (
            dict(stopped=True, exit_date=ct[0]['close_timestamp'][:10], entry=round(ct[0]['entry_price'], 2),
                 exit=round(ct[0]['exit_price'], 2), return_pct=round((ct[0]['exit_price'] / ct[0]['entry_price'] - 1) * 100, 1))
            if ct else dict(stopped=False, entry=round(r.closed_trades[0]['entry_price'], 2),
                                held_return_pct=round((r.closed_trades[0]['exit_price'] / r.closed_trades[0]['entry_price'] - 1) * 100, 1)))
    OUT['adjusted'][t] = o

json.dump(OUT, open('results/daily.json', 'w'), indent=1, default=float)
print(json.dumps({k: v for k, v in OUT.items()}, indent=1, default=float))
