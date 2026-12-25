# The capacity curve

How long one bar takes with 8 to 262,144 orders in it: one point at every
power of two. 262,144 orders and 262,144 order actions in one bar is the
most Reamer Research takes, about five times the 49,000 or so companies
listed on the world's stock exchanges; the number of tickers has no limit.
Here each order goes to its own ticker, so `on_bar` rebalances that many
tickers in one bar.

```bash
python curve.py               # every point, then results/curve.json and curve.png
python curve.py --to 12       # stop at 4,096 tickers
python curve.py --plot-only   # redraw curve.png from the last run
```

In the Reamer Research app, the **Benchmark Reamer Research** button in a
new chat has your agent download this script into `benchmarks/` and run it
in the Analysis tab, asking you first.

Every point past the first runs more than Evaluation Mode (one ticker, at
most 500 bars), so the curve needs the 14-day trial or a
[Reamer Research licence](https://reamerlabs.com/pricing). Without one, the
script stops at the first point and says so.

## What each point runs

- **Bars generated in memory.** Each point is its own backtest in a fresh
  process. Its bars are made for that run, a seeded random walk of 49 daily
  bars per ticker, and never written to disk, so the largest point needs no
  multi-gigabyte data file. Run time depends on the number of tickers, bars,
  orders and fills, not on what the prices are.
- **A rebalance every 4th bar.** `on_bar` sends one `modify_order` per
  ticker, which reprices the previous rebalance's resting limit order so it
  fills on the next bar, and one new resting limit order per ticker: N orders
  and N actions in one bar, 12 rebalances per point.

## What it measures

- **Rebalance bar**: the wall time of one rebalance bar, the median over the
  run. It is `on_bar` building the orders and actions in Python, plus the
  engine's share: the time until the next `on_bar` call, beyond what a bar
  without orders takes. That share covers the Python package handing the
  orders to the engine, the engine taking them, and the fills on the next
  bar.
- **Engine time per ticker**: that engine share divided by the tickers, so
  one new order, one `modify_order` and one fill.
- **Run time** and **peak memory** of the whole point, bars included.

Timings under a millisecond, at the smallest points, move with whatever
else the computer is doing.

## Memory

Before each point, the script estimates its peak memory from the two
largest points already run. If a point would use more than 75% of the
memory available at that moment, it stops before it with a warning. Close
other programs and run it again, or pass `--allow-high-memory` to run the
point anyway (`--from K` skips the points already run).

The order and action buffers are allocated once per run and never grown;
the system fills in their pages only as a strategy writes to them, so a
small run does not pay for 262,144 slots.

## A whole portfolio: `mvo_rebalance.py`

One backtest of a mean-variance portfolio over a universe larger than
memory: 262,144 synthetic stocks by default, two years of daily history,
then ten years traded with a monthly rebalance of every holding. Each
rebalance fits a 10-factor risk model, solves for the optimal weights over
all the assets at once and trades the book to them. The strategy reads and
trades the book as numpy arrays (`data.last('close')`, `data.positions()`,
`rr.market_orders()`), with no Python loop over assets. The bars go in one
time-major file, so the run reads it front to back.

```bash
python mvo_rebalance.py --dir /a/disk/with/55GB/free
python mvo_rebalance.py --tickers 50000 --rebalances 240 --dir /a/disk   # 50,000 stocks, 20 years
python mvo_rebalance.py --rebalances 240 --dir /a/disk/with/100GB/free     # 262,144 stocks, 20 years
python mvo_rebalance.py --tickers 4096 --rebalances 12 --dir /tmp/small  # a quick try
```

It needs reamer-py 4.26.0 or later and a
[Reamer Research licence](https://reamerlabs.com/pricing). Each run adds
its numbers, with the release and machine, to `results/mvo.json`.

## Results

Recorded on a 2017 laptop (Intel Core i5-8250U, 15.5 GB of memory), with
Reamer Research installed from PyPI. `results/curve.json` and
`results/mvo.json` hold every recorded run with its release and machine;
`curve.png` is the latest curve. Write-up:
[reamerlabs.com/trade-the-world](https://reamerlabs.com/trade-the-world.html).

| Run | Result |
|---|---|
| `mvo_rebalance.py --tickers 50000 --rebalances 240 --layout wide` | 4.26.0: 50,000 stocks, 20 traded years, 11,999,706 orders: 283.9 s for the whole run, 0.172 s per rebalance |
| `mvo_rebalance.py --tickers 262144 --rebalances 240 --layout wide` | 4.26.1: 262,144 stocks, 20 traded years, 93 GB of bars, 63,168,500 orders, all filled: 1,837.7 s (30.6 min) for the whole run, 1.12 s per rebalance of about 262,100 orders |
| `curve.py`, 262,144 orders in one bar | 4.26.0: 4.84 s for that bar; engine 7–9 µs per ticker from 512 tickers up |

Each run you make adds itself to `results/curve.json` (or
`results/mvo.json`) with your machine's record.
