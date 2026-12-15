"""Market against limit entries in Reamer Research, on SPY 5-minute bars built from data/SPY_1m.csv
(run fetch_intraday.py first). The published run covered 17 November to 11 December 2026,
regular hours, 1,366 bars. Rule: 14-bar RSI; buy when it closes below 30, close the position on the
bar after it closes above 50. Market: a market order. Limit: a buy limit 5 to 50 cents under the
signal close, good for 1 or 3 bars (GTD). Fills are the engine's: from the next bar's first tick,
a limit when the ask on a tick reaches it. Costs: common.COSTS. Writes results/limits.json."""
import json, pandas as pd, reamer_research as rr
from common import COSTS, Rsi

m = pd.read_csv('data/SPY_1m.csv', index_col=0)
m.index = pd.to_datetime(m.index, utc=True)
b = (m.tz_convert('America/New_York').resample('5min')
     .agg({'Open': 'first', 'High': 'max', 'Low': 'min', 'Close': 'last', 'Volume': 'sum'}).dropna().tz_convert('UTC'))
b.columns = [c.lower() for c in b.columns]
times = [int(t.timestamp()) for t in b.index]
nxt = {t: times[i + 1:] for i, t in enumerate(times)}


class RsiDip:
    lookback = 1

    def __init__(self, offset=None, good=3):
        self.offset, self.good, self.rsi, self.waiting = offset, good, Rsi(14), False

    def on_bar(self, d):
        r = self.rsi.update(d.close[-1])
        if r is None:
            return None
        held = d.position()
        if held:
            self.waiting = False
            return rr.close_position() if r > 50 else None
        if self.waiting and not d.open_orders():
            self.waiting = False                      # the limit expired unfilled
        if r < 30 and not self.waiting:
            if self.offset is None:
                return rr.buy_market(1)
            later = nxt[int(d.ts)]
            if len(later) <= self.good:
                return None
            self.waiting = True
            return rr.buy_limit(round(d.close[-1] - self.offset, 2), 1, tif='GTD', expiry_timestamp=later[self.good])


def go(**kw):
    r = rr.backtest(RsiDip(**kw), {'SPY': b}, initial_capital=100_000, **COSTS)
    s = r.summary
    return dict(signals=s['total_orders'] - s['closed_trades_count'], fills=s['closed_trades_count'],
                expired=s['expired_orders'], pnl_per_share=round(s['net_pnl'], 2))


R = {'bars': len(b), 'span': [str(b.index[0]), str(b.index[-1])], 'market': go(), 'grid': []}
for off in [0.05, 0.10, 0.25, 0.50]:
    for good in [1, 3]:
        R['grid'].append(dict(offset=off, good_bars=good, **go(offset=off, good=good)))
json.dump(R, open('results/limits.json', 'w'), indent=1)
print(json.dumps(R, indent=1))
