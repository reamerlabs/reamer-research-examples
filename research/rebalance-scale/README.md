# Rebalancing at scale, measured

How long Reamer Research takes to backtest large portfolio rebalances, run the
same way in Python and in C++ on the same bars. Since 4.21.2, `on_bar` can
send up to 32,768 orders and 32,768 order actions in one bar, so a rebalance of
a 32,768-name book happens in a single bar.

```bash
pip install reamer-py numpy
python3 gen_bars.py                       # data/universe.bars and data/book.bars
KIT=/path/to/research-kit-4.21.2-linux_x86_64 python3 run.py --repeat 3
```

`run.py` builds `universe.cpp` and `book.cpp` against the
[Reamer Research kit](https://reamerlabs.com/download), which holds the C++
header and library. Then it runs each case in Python and in C++, each run in a
fresh process, alternating between the two languages. Each script also runs on
its own (`python3 universe.py`, `./universe`). These runs go past Evaluation
Mode (one ticker, at most 1,000 bars), so they need a
[Reamer Research licence](https://reamerlabs.com/pricing).

## The two cases

- **`universe`**: 3,000 stocks over 5,040 daily bars (20 years), 15.1 million
  bars. Every 21 bars, the portfolio is rebalanced to equal money in every
  name: one market order for each name whose share count has drifted, all in
  the same bar. Costs: $0.005 a share and a 1-cent spread.
- **`book`**: the worst case the per-bar limits allow. There are 4,096
  tickers over 2,100 bars. Every 21st bar sends 32,768 new resting limit
  orders and 32,768 `modify_order` actions that reprice the previous
  rebalance's orders so they fill. Over the run that is 100 rebalances,
  3.3 million orders and 3.2 million fills.

The prices are seeded random walks (`gen_bars.py`). Run time depends on the
number of tickers, bars, orders and fills, not on what the prices are, and
the seed gives every run the same bars.

## Results

Published runs: 15 December 2026, Reamer Research 4.21.2 (reamer-py and the
kit), on a 2017 laptop: Intel Core i5-8250U (4 cores, 1.6 GHz base), 15.5 GB
RAM, Debian Linux, Python 3.14, GCC 15.3 at `-O2`. A web browser playing video
ran in the background the whole time; the one-minute load average was 2.4 to
4.3 when the runs started. The engine runs a backtest on one thread.

Medians of three runs each:

| Case | Language | Run time | Strategy code | Bars per second | Peak memory |
|---|---|---|---|---|---|
| universe | C++ | 32.6 s | 0.1 s | 464,000 | 1.2 GB |
| universe | Python | 66.6 s | 4.0 s | 227,000 | 1.6 GB |
| book | C++ | 121.1 s | 0.5 s | 71,000 | 0.71 GB |
| book | Python | 175.8 s | 19.1 s | 49,000 | 0.77 GB |

Both languages produced the same counts in every run:

| Case | Orders | Filled | Most orders in one bar | Most actions in one bar |
|---|---|---|---|---|
| universe | 715,995 | 715,995 | 3,000 | 0 |
| book | 3,280,896 | 3,215,360 | 32,768 | 32,768 |

- **Run time** is the backtest call alone, not reading the bars.
- **Strategy code** is the time spent inside `on_bar` building the orders.
  The rest of the Python run time is the Python package handing each bar to
  `on_bar` and passing the orders back to the engine.
- **Peak memory** is the whole process, including the bars themselves:
  0.97 GB for `universe` and 0.55 GB for `book`. The order log and the fills
  are written to a temporary file as the run goes, so they don't add to
  memory.
- **Book fills:** the last rebalance's 32,768 limit orders and 32,768
  repriced orders are still resting when the run ends, which is why
  `filled_orders` is below `total_orders`. The 4,096 trades are each
  ticker's one position, built up over the run and closed at the end.

Every run is in `results/universe.json` and `results/book.json`, with the
machine record.
