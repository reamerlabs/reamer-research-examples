"""First-party measurements for the textbook FAQ pages (2026-12-15).
Daily bars from Yahoo Finance via yfinance 1.8.0, 3 Jan 2005 to 14 Dec 2026 (run fetch_daily.py first).
Signals use a bar's close; positions take effect from the next bar unless a test says otherwise.
Costs: 1 basis point per side on every position change."""
import json, itertools
import numpy as np, pandas as pd

COST = 0.0001
OUT = {}

def load(t):
    d = pd.read_csv(f'data/{t}_1d.csv', index_col=0, parse_dates=True)
    f = d['Adj Close'] / d['Close']
    d['aopen'] = d['Open'] * f
    d['aclose'] = d['Adj Close']
    return d

def stats(r):
    r = r.dropna()
    eq = (1 + r).cumprod()
    yrs = len(r) / 252
    cagr = eq.iloc[-1] ** (1 / yrs) - 1
    sharpe = r.mean() / r.std() * np.sqrt(252) if r.std() > 0 else 0.0
    dd = (1 - eq / eq.cummax()).max()
    return dict(cagr=round(cagr * 100, 2), sharpe=round(sharpe, 2), maxdd=round(dd * 100, 1),
                total=round((eq.iloc[-1] - 1) * 100, 1))

def pos_returns(close, pos, lag=1):
    ret = close.pct_change()
    p = pos.shift(lag).fillna(0)
    cost = p.diff().abs().fillna(0) * COST
    return p * ret - cost

spy = load('SPY')
c = spy['aclose']

# ---------- A. Look-ahead: 200-day trend rule with and without the shift
pos = (c > c.rolling(200).mean()).astype(float)
pos[c.rolling(200).mean().isna()] = 0
rng = slice('2006-01-01', None)
OUT['lookahead'] = {
    'rule': 'SPY long when adjusted close > 200-day SMA, else cash; 2006-01-03 to 2026-12-14',
    'no_shift': stats(pos_returns(c, pos, 0)[rng]),
    'shift1': stats(pos_returns(c, pos, 1)[rng]),
    'shift2': stats(pos_returns(c, pos, 2)[rng]),
    'buy_hold': stats(c.pct_change()[rng]),
}
# full-sample z-score leak: long when z of 20d return < -1 using full-sample mean/std vs rolling 252d
r20 = c.pct_change(20)
z_full = (r20 - r20.mean()) / r20.std()
z_roll = (r20 - r20.rolling(252).mean()) / r20.rolling(252).std()
OUT['lookahead']['zscore_full'] = stats(pos_returns(c, (z_full < -1).astype(float))[rng])
OUT['lookahead']['zscore_rolling'] = stats(pos_returns(c, (z_roll < -1).astype(float))[rng])

# ---------- C/D. SMA crossover grid: in-sample/out-of-sample and walk-forward
fasts, slows = [5, 10, 20, 30, 50], [50, 100, 150, 200, 250]
grid = [(f, s) for f, s in itertools.product(fasts, slows) if f < s]
def xover(f, s):
    p = (c.rolling(f).mean() > c.rolling(s).mean()).astype(float)
    p[c.rolling(s).mean().isna()] = 0
    return pos_returns(c, p)
R = {g: xover(*g) for g in grid}
def sh(r):
    r = r.dropna(); return r.mean() / r.std() * np.sqrt(252) if r.std() > 0 else 0.0
IS, OS = slice('2006-01-01', '2020-12-31'), slice('2021-01-01', '2026-12-14')
is_sh = {g: sh(R[g][IS]) for g in grid}
os_sh = {g: sh(R[g][OS]) for g in grid}
best = max(is_sh, key=is_sh.get)
rank_is = pd.Series(is_sh).rank(ascending=False)
rank_os = pd.Series(os_sh).rank(ascending=False)
OUT['split'] = {
    'grid_size': len(grid), 'in_sample': '2006-2020', 'out_of_sample': '2021-01-04 to 2026-12-14',
    'best_is': list(best), 'best_is_sharpe_is': round(is_sh[best], 2), 'best_is_sharpe_os': round(os_sh[best], 2),
    'best_is_rank_os': int(rank_os[best]),
    'best_os': list(max(os_sh, key=os_sh.get)), 'best_os_sharpe': round(max(os_sh.values()), 2),
    'median_is': round(float(np.median(list(is_sh.values()))), 2),
    'median_os': round(float(np.median(list(os_sh.values()))), 2),
    'spearman_is_os': round(float(rank_is.corr(rank_os)), 2),
    'buyhold_sharpe_is': round(sh(c.pct_change()[IS]), 2), 'buyhold_sharpe_os': round(sh(c.pct_change()[OS]), 2),
    'best_is_stats_os': stats(R[best][OS]),
}

# walk-forward: 3-year rolling train, 1-year test, tests 2009..2026
wf, chosen, rows = [], [], []
for y in range(2009, 2027):
    tr = slice(f'{y-3}-01-01', f'{y-1}-12-31'); te = slice(f'{y}-01-01', f'{y}-12-31')
    s_tr = {g: sh(R[g][tr]) for g in grid}
    b = max(s_tr, key=s_tr.get)
    chosen.append(b); wf.append(R[b][te])
    rows.append(dict(year=y, params=list(b), train_sharpe=round(s_tr[b], 2), test_sharpe=round(sh(R[b][te]), 2),
                     test_return=round(((1 + R[b][te]).prod() - 1) * 100, 1)))
wfr = pd.concat(wf)
OUT['walkforward'] = {
    'scheme': '3-year rolling train, 1-year test, 2009 to 2026 (2026 to 14 Dec), 24-setting SMA crossover grid, pick best train Sharpe',
    'oos': stats(wfr), 'avg_train_sharpe': round(np.mean([r['train_sharpe'] for r in rows]), 2),
    'distinct_params': len(set(chosen)), 'changes': sum(chosen[i] != chosen[i-1] for i in range(1, len(chosen))),
    'profitable_years': sum(r['test_return'] > 0 for r in rows), 'years': len(rows),
    'buy_hold_same_span': stats(c.pct_change()['2009-01-01':]),
    'fixed_best_is_same_span': stats(R[best]['2009-01-01':]),
    'rows': rows,
}

# ---------- E/F/I. RSI(2) mean reversion trades (Connors-style)
def rsi(x, n):
    d = x.diff(); up = d.clip(lower=0); dn = -d.clip(upper=0)
    au = up.ewm(alpha=1/n, adjust=False).mean(); ad = dn.ewm(alpha=1/n, adjust=False).mean()
    return 100 - 100 / (1 + au / ad)
r2 = rsi(c, 2); s200 = c.rolling(200).mean(); s5 = c.rolling(5).mean()
o = spy['aopen']; raw_o = spy['Open']
trades = []; inpos = False
idx = spy.index
for i in range(200, len(idx) - 1):
    if not inpos and r2.iloc[i] < 10 and c.iloc[i] > s200.iloc[i]:
        inpos = True; ei = i + 1
    elif inpos and c.iloc[i] > s5.iloc[i]:
        xi = i + 1
        trades.append(dict(entry=str(idx[ei].date()), exit=str(idx[xi].date()),
                           ret=o.iloc[xi] / o.iloc[ei] - 1 - 2 * COST,
                           raw_entry=raw_o.iloc[ei], raw_exit=raw_o.iloc[xi]))
        inpos = False
T = pd.DataFrame(trades)
T = T[T.entry >= '2006-01-01'].reset_index(drop=True)
rets = T.ret.values

# E. Monte Carlo with the page's own function (equity fraction = trade return at full allocation)
def monte_carlo(returns, capital=10_000, sims=10_000, seed=0):
    rng_ = np.random.default_rng(seed)
    draws = rng_.choice(returns, size=(sims, len(returns)), replace=True)
    equity = capital * np.cumprod(1 + draws, axis=1)
    peaks = np.maximum.accumulate(equity, axis=1)
    max_dd = ((peaks - equity) / peaks).max(axis=1)
    return np.percentile(equity[:, -1], [5, 50, 95]), np.percentile(max_dd, [5, 50, 95]), max_dd
eq = 10_000 * np.cumprod(1 + rets); pk = np.maximum.accumulate(eq)
actual_dd = ((pk - eq) / pk).max()
fe, mdd, all_dd = monte_carlo(rets)
OUT['montecarlo'] = {
    'rule': 'SPY daily RSI(2) < 10 above 200-day SMA, exit when close > 5-day SMA, fills next open, 1 bp a side, full equity per trade, entries 2006 to 2026-12-14',
    'trades': len(rets), 'win_rate': round((rets > 0).mean() * 100, 1),
    'actual_final': round(eq[-1]), 'actual_maxdd': round(actual_dd * 100, 1),
    'mc_final_p5_50_95': [round(x) for x in fe], 'mc_maxdd_p5_50_95': [round(x * 100, 1) for x in mdd],
    'share_sims_dd_worse_than_actual': round((all_dd > actual_dd).mean() * 100, 1),
    'share_sims_dd_over_30': round((all_dd > 0.30).mean() * 100, 1),
}
# 20-trade sample: same function on the first 20 trades only
fe20, mdd20, _ = monte_carlo(rets[:20])
OUT['montecarlo']['first20_maxdd_p5_50_95'] = [round(x * 100, 1) for x in mdd20]

# F. How much data: t-stat by number of trades, and by regime
def tstat(x): return x.mean() / (x.std(ddof=1) / np.sqrt(len(x)))
OUT['howmuch'] = {
    'tstat_first30': round(tstat(rets[:30]), 2), 'tstat_first100': round(tstat(rets[:100]), 2), 'tstat_all': round(tstat(rets), 2),
    'mean_trade_pct': round(rets.mean() * 100, 3), 'sd_trade_pct': round(rets.std(ddof=1) * 100, 3),
    'first30_span': [T.entry.iloc[0], T.exit.iloc[29]], 'first100_span': [T.entry.iloc[0], T.exit.iloc[99]],
}
yr = T.assign(y=T.entry.str[:4]).groupby('y').ret
OUT['howmuch']['by_year'] = {y: dict(n=int(g.size), sum_pct=round(g.sum() * 100, 1)) for y, g in yr}
# rolling 2-year windows of the trend rule: spread of Sharpe
tr1 = pos_returns(c, pos, 1)['2006-01-01':]
win = [sh(tr1[f'{y}-01-01':f'{y+1}-12-31']) for y in range(2006, 2025)]
OUT['howmuch']['trend_2y_sharpes'] = dict(zip(range(2006, 2025), [round(w, 2) for w in win]))

# I. Position sizing: fixed 100 shares vs fixed $10,000 notional, same RSI(2) trades
T['pnl_100sh'] = 100 * (T.raw_exit - T.raw_entry)
T['pnl_notional'] = 10_000 * T.ret
T['y'] = T.entry.str[:4].astype(int)
early, late = T[T.y <= 2010], T[T.y >= 2021]
OUT['sizing'] = {
    'raw_price_2006_first': round(T.raw_entry.iloc[0], 2), 'raw_price_last': round(T.raw_entry.iloc[-1], 2),
    'fixed100_total': round(T.pnl_100sh.sum()), 'fixed100_share_from_2021_on': round(late.pnl_100sh.sum() / T.pnl_100sh.sum() * 100, 1),
    'fixed100_avg_abs_2006_2010': round(early.pnl_100sh.abs().mean(), 2), 'fixed100_avg_abs_2021_on': round(late.pnl_100sh.abs().mean(), 2),
    'notional_total': round(T.pnl_notional.sum()), 'notional_share_from_2021_on': round(late.pnl_notional.sum() / T.pnl_notional.sum() * 100, 1),
    'notional_avg_abs_2006_2010': round(early.pnl_notional.abs().mean(), 2), 'notional_avg_abs_2021_on': round(late.pnl_notional.abs().mean(), 2),
    'trades_2006_2010': len(early), 'trades_2021_on': len(late),
}
# volatility targeting on the 200-day trend rule across four ETFs: risk share by asset
vt = {}
for t in ['SPY', 'QQQ', 'TLT', 'GLD']:
    d = load(t); cc = d['aclose']; p = (cc > cc.rolling(200).mean()).astype(float); p[cc.rolling(200).mean().isna()] = 0
    rr = pos_returns(cc, p)['2006-01-01':]
    vol = cc.pct_change().rolling(60).std().shift(1) * np.sqrt(252)
    w = (0.10 / vol).clip(upper=2.0)
    rv = (p.shift(1) * w * cc.pct_change() - (p * w.shift(-1)).diff().abs().shift(1).fillna(0) * COST)['2006-01-01':]
    vt[t] = dict(equal_notional_vol=round(rr.std() * np.sqrt(252) * 100, 1), vol_target_vol=round(rv.std() * np.sqrt(252) * 100, 1))
OUT['sizing']['trend_vol_by_asset'] = vt

# ---------- G. Adjusted vs unadjusted
dv = spy['Dividends'].sum()
OUT['adjusted'] = {
    'spy_price_only': stats(spy['Close'].pct_change()['2006-01-01':]),
    'spy_total_return': stats(c.pct_change()['2006-01-01':]),
    'spy_dividends_2006_on_per_share': round(spy['Dividends']['2006-01-01':].sum(), 2),
}
for t in ['AAPL', 'NVDA']:
    d = pd.read_csv(f'data/{t}_1d.csv', index_col=0, parse_dates=True)
    sp = d['Stock Splits'][d['Stock Splits'] > 0]
    # traded (unadjusted) close = split-adjusted close x product of later split factors
    fac = pd.Series(1.0, index=d.index)
    for dt, k in sp.items():
        fac[d.index < dt] *= k
    raw = d['Close'] * fac
    jumps = []
    for dt, k in sp.items():
        i = d.index.get_loc(dt)
        jumps.append(dict(date=str(dt.date()), ratio=k, prev_close=round(raw.iloc[i-1], 2), close=round(raw.iloc[i], 2),
                          raw_change_pct=round((raw.iloc[i] / raw.iloc[i-1] - 1) * 100, 1),
                          adjusted_change_pct=round((d['Close'].iloc[i] / d['Close'].iloc[i-1] - 1) * 100, 1)))
    OUT['adjusted'][t] = jumps

json.dump(OUT, open('results/daily.json', 'w'), indent=1, default=float)
print(json.dumps({k: v for k, v in OUT.items()}, indent=1, default=float)[:9000])
