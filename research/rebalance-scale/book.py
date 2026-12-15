"""The worst case the per-bar limits allow: 4,096 tickers, and every 21st bar sends 32,768 new
resting limit orders (8 per ticker, at half the price, so they rest) and 32,768 modify_order
actions that reprice the previous rebalance's resting orders above the market, so they fill.
Over 2,100 bars that is 100 rebalances. book.cpp is the same strategy in C++.

    python gen_bars.py book && python book.py

The `names` case runs the same strategy on 32,768 tickers, so each rebalance is one order per
ticker and the book is 32,768 names:

    python gen_bars.py names && python book.py names

Times the backtest call alone (not reading the bars) and the strategy's own share of it, and
appends the run to results/<case>.json. Needs a licence: the run has thousands of tickers."""
import sys, time
import reamer_research as rr
from common import machine, peak_rss_mb, save, summary_counts
from gen_bars import read

EVERY, ORDERS = 21, 32768


class FullBook:
    lookback = 1

    def __init__(self, names):
        self.names, self.k, self.t_strategy = names, 0, 0.0
        self.per = ORDERS // len(names)
        self.max_orders = self.max_actions = 0

    def on_bar(self, data):
        self.k += 1
        if self.k % EVERY:
            return None
        t0 = time.perf_counter()
        out = [rr.modify_order(o['order_id'], price=float(data[o['ticker']].close[-1]) * 1.02)
               for o in data.open_orders()]
        self.max_actions = max(self.max_actions, len(out))
        n = 0
        for name in self.names:
            px = float(data[name].close[-1]) * 0.5
            for j in range(self.per):
                out.append(rr.buy_limit(px * (1 - j * 0.001), 1, ticker=name))
                n += 1
        self.max_orders = max(self.max_orders, n)
        self.t_strategy += time.perf_counter() - t0
        return out


if __name__ == '__main__':
    case = sys.argv[1] if len(sys.argv) > 1 else 'book'
    m = machine()
    bars = read(case)
    s = FullBook(list(bars))
    t0 = time.perf_counter()
    r = rr.backtest(s, bars, initial_capital=1e12, spread=0.01)
    run_s = time.perf_counter() - t0
    n_bars = sum(len(b) for b in bars.values())
    save(case, 'python', dict(
        release=rr.__version__, tickers=len(bars), bars=n_bars, run_s=round(run_s, 1),
        strategy_s=round(s.t_strategy, 1), bars_per_s=round(n_bars / run_s),
        max_orders_in_one_bar=s.max_orders, max_actions_in_one_bar=s.max_actions,
        peak_rss_mb=peak_rss_mb(), **summary_counts(r.summary), machine=m))
