# Backtest pitfalls, measured

The scripts behind the "What we measured" sections of nine
[Reamer Labs FAQ](https://reamerlabs.com/faq) pages. They run in plain
pandas on free data, with no Reamer Research package needed, so anyone can
check the figures.

```bash
pip install yfinance pandas numpy
python3 fetch_daily.py        # daily bars for SPY, QQQ, TLT, GLD, AAPL, NVDA into data/
python3 measure.py            # results/daily.json
python3 fetch_intraday.py     # SPY 1-minute bars, last four weeks, into data/
python3 limits.py             # results/limits.json
python3 survivors.py          # results/survivors.json (downloads about 500 tickers)
```

`results/` holds the output of the published runs, made on 15 December 2026
with yfinance 1.8.0. Yahoo Finance revises its data from time to time, and
serves only about the last 30 days of 1-minute bars, so a later run of
`fetch_intraday.py` and `limits.py` covers a later window. The price files
themselves are not in this repository: the fetch scripts download them.

Unless a script says otherwise: signals use a bar's close, positions take
effect from the next bar, and every position change costs 1 basis point.

| Page | Script | What it measures |
|---|---|---|
| [Look-ahead bias](https://reamerlabs.com/faq/look-ahead-bias-backtest) | `measure.py`, `lookahead` | SPY above its 200-day average, traded on the signal's own close, from the next bar, and one bar later |
| [Survivorship bias](https://reamerlabs.com/faq/survivorship-bias-backtest) | `survivors.py` | Today's S&P 500 members in equal weight over ten years, against RSP |
| [In-sample and out-of-sample](https://reamerlabs.com/faq/in-sample-out-of-sample-split) | `measure.py`, `split` | 24 moving-average crossover settings tuned on 2006–2020, tested on 2021–2026 |
| [Walk-forward testing](https://reamerlabs.com/faq/walk-forward-testing-python) | `measure.py`, `walkforward` | The same grid, three years of training and one of testing, rolled from 2009 |
| [Monte Carlo](https://reamerlabs.com/faq/monte-carlo-backtest-results) | `measure.py`, `montecarlo` | 170 RSI(2) trades on SPY resampled 10,000 times |
| [How much data](https://reamerlabs.com/faq/how-much-historical-data-backtest) | `measure.py`, `howmuch` | The t-statistic after 30, 100 and 170 trades, trades by year, and two-year Sharpe ratios |
| [Adjusted prices](https://reamerlabs.com/faq/adjusted-vs-unadjusted-prices-backtest) | `measure.py`, `adjusted` | SPY with and without dividends; AAPL and NVDA split days on traded prices |
| [Market or limit orders](https://reamerlabs.com/faq/market-vs-limit-orders-backtest) | `limits.py` | RSI entries on SPY 5-minute bars as market orders and as limits 5 to 50 cents below |
| [Position sizing](https://reamerlabs.com/faq/position-sizing-backtest) | `measure.py`, `sizing` | Fixed shares against fixed money on the same trades, and volatility targeting across four ETFs |

`measure.py` also records a test the pages leave out: a z-score fitted on
the whole history against a rolling one (`lookahead.zscore_full` and
`zscore_rolling`). On this data the two came out almost the same, so it
showed nothing worth publishing.

These are studies of testing methods. They are not trading
recommendations, and nothing here is financial advice.
