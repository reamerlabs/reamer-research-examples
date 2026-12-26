# Backtest pitfalls, measured

The backtests behind the "What we measured" sections of nine
[Reamer Labs FAQ](https://reamerlabs.com/faq) pages. Every figure on those
pages comes from a Reamer Research backtest in these scripts, on free Yahoo
Finance data. Each strategy is an ordinary `on_bar` class, so you can
read and change it.

```bash
pip install reamer-py yfinance pandas
python3 fetch_daily.py        # daily bars for SPY, QQQ, TLT, GLD, AAPL, NVDA into data/
python3 measure.py            # results/daily.json
python3 fetch_intraday.py     # SPY 1-minute bars, last four weeks, into data/
python3 limits.py             # results/limits.json
python3 fetch_sp500.py        # today's S&P 500 members and their bars into data/sp500/
python3 survivors.py          # results/survivors.json
```

The full runs go past Evaluation Mode (one ticker, at most 500 bars), so
they need the 14-day trial or a
[Reamer Research licence](https://reamerlabs.com/pricing).
Without one, the engine stops each run with `rr.EvaluationLimit`, which
names the limit.

`results/` holds the output of the published runs. `survivors.json` was made
on 15 December 2026 with reamer-py 4.21.1 and yfinance 1.8.0. `daily.json`
and `limits.json` were made again on the same prices with reamer-py 4.29.0 on
26 December 2026, after 4.28.1 changed how stops fill and 4.29.0 made `spread`
the average spread: profits in `limits.json` rose by 8 to 12 cents a share, the
AAPL and NVDA stop exits in `adjusted` moved by up to 86 cents, and the other
daily figures moved only in their last digits. Yahoo Finance revises its
data from time to time, and serves only about the last 30 days of 1-minute
bars, so a later run of `fetch_intraday.py` and `limits.py` covers a later
window. The price files themselves are not in this repository: the fetch
scripts download them.

Every run uses the same costs and fills (`common.py`): the strategy decides
on a bar's close, the engine fills the order from the next bar's first
tick, commission is $0.005 a share and the spread is 1 cent. Daily
statistics come from the engine's own fills, marked at each day's close.

| Page | Script | What it measures |
|---|---|---|
| [Look-ahead bias](https://reamerlabs.com/faq/look-ahead-bias-backtest) | `measure.py`, `lookahead` | SPY above its 200-day average, handed tomorrow's signal, filled from the next bar, and one bar late |
| [Survivorship bias](https://reamerlabs.com/faq/survivorship-bias-backtest) | `survivors.py` | Today's S&P 500 members in equal weight over ten years, against RSP |
| [In-sample and out-of-sample](https://reamerlabs.com/faq/in-sample-out-of-sample-split) | `measure.py`, `split` | 24 moving-average crossover settings tuned on 2006–2020, tested on 2021–2026 |
| [Walk-forward testing](https://reamerlabs.com/faq/walk-forward-testing-python) | `measure.py`, `walkforward` | The same grid, three years of training and one of testing, rolled from 2009 |
| [Monte Carlo](https://reamerlabs.com/faq/monte-carlo-backtest-results) | `measure.py`, `montecarlo` | `result.monte_carlo()` on 169 RSI(2) trades on SPY, and on the first 20 |
| [How much data](https://reamerlabs.com/faq/how-much-historical-data-backtest) | `measure.py`, `howmuch` | The t-statistic after 30, 100 and 169 trades, trades by year, and two-year Sharpe ratios |
| [Adjusted prices](https://reamerlabs.com/faq/adjusted-vs-unadjusted-prices-backtest) | `measure.py`, `adjusted` | SPY buy and hold, and a 25% stop through the AAPL and NVDA splits, on traded and adjusted prices |
| [Market or limit orders](https://reamerlabs.com/faq/market-vs-limit-orders-backtest) | `limits.py` | RSI entries on SPY 5-minute bars as market orders and as limits 5 to 50 cents below |
| [Position sizing](https://reamerlabs.com/faq/position-sizing-backtest) | `measure.py`, `sizing` | Fixed shares against fixed money on the same trades, and volatility targeting across four ETFs |

Two notes on the data and the engine:

- The engine refuses a bar whose open or close lies outside its high-low
  range by more than float noise. One of the 1.17 million adjusted bars in
  the published run does (HUBB on 2021-05-05, its open 21 cents below the
  low), so `survivors.py` widens that bar's range and counts it in
  `bars_widened`.
- `survivors.py` sends each quarter's rebalance of 465 tickers 64 orders a
  bar, over the quarter's first 8 bars. The published run used Reamer
  Research 4.21.1, where `on_bar` took at most 64 orders a call. From 4.21.2
  a call takes up to 32,768; the script keeps its pacing so it reproduces
  the published figures.

These are studies of testing methods. They are not trading
recommendations, and nothing here is financial advice.
