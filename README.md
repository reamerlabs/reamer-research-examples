# Reamer Research examples

Example strategies, strategy templates, data ingestion scripts and
market-data fetchers for
[Reamer Research](https://reamerlabs.com/products/reamer-research).
Reamer Research is an AI-driven research, backtesting, and live trading
workstation built to trade a quarter of a million assets at once. Describe a strategy in
plain English, and your AI agent writes it, backtests it and shows you
every trade.

**[Install free](https://reamerlabs.com/download)**: one pasted line for
your system installs the app and opens it.

![One request: the agent writes a moving-average strategy, backtests it and opens its trades](https://media.reamerlabs.com/research-5/hero.gif?v=20261216)

This repository is for traders who write their own code: it runs on the same C++ core as a
Python package and a one-header C++ wrapper. The app's agent writes its
strategies with the same strategy API: `on_bar` as a function, a class or
an object. The code here is MIT licensed.
Reamer Research is commercial software with a free 14-day trial, started
in the app: every example here runs on it at full size.

## Speed

Built to trade a quarter of a million assets at once: one bar takes up to
262,144 orders, and the number of tickers has no limit. On a 2017 laptop,
Reamer Research 5.14.0 (engine 4.26.0) backtested 50,000 stocks over 20
years of daily bars, mean-variance rebalanced every month, in 4.7 minutes,
and ran one bar of 262,144 orders in 4.84 s. Pushed to the limit, the same
laptop ran 262,144 stocks over 20 years, about 262,000 orders every month,
in 30.6 minutes on Reamer Research 5.14.0 (engine 4.26.1): 93 GB of bars,
63 million orders, every one filled
([how it was measured](https://reamerlabs.com/trade-the-world),
[scripts and results](https://github.com/reamerlabs/reamer-research-examples/tree/main/research/capacity-curve)).

In [What a Backtest Costs](https://reamerlabs.com/papers/what-a-backtest-costs.pdf),
on one AMD EPYC 9575F with Reamer Research 4.6.0, 500,000 bars of the
paper's realistic strategy ran at 148,000 bars per second through the
Python path and 1.39 million through the C++ path. Backtrader,
NautilusTrader and QuantConnect LEAN ran the same strategy on the same data
at 6,500 to 37,000. Versions are pinned and the raw results are public.

## Get the core

The C++ core is on PyPI as the Python package
[reamer-py](https://pypi.org/project/reamer-py/), free and with
no key. The app, [reamer-research](https://pypi.org/project/reamer-research/),
installs it too. With Python 3.9 or later, on Linux x86_64, macOS on Apple silicon
or Windows x64 (`python` in place of `python3` there):

```bash
pip install reamer-py
git clone https://github.com/reamerlabs/reamer-research-examples
cd reamer-research-examples/python
python3 examples/quickstart.py
```

Everything in `python/` runs on that package. The C++ examples need the
Reamer Research kit, which holds the C++ header and library and the
`reamer-license` tool that activates a licence, free from
**[reamerlabs.com/download](https://reamerlabs.com/download)**.
Documentation: [reamerlabs.com/docs](https://reamerlabs.com/docs).

`quickstart.py` runs an ATR band reversion with a bracket on every entry
over `sample_data/SAMPLE_5min.csv`, prints the summary and opens the run in
the visual trade diagnostics tool. Run it twice: the output is identical.

## Three ways to write a strategy

`rr.backtest` takes the strategy as a function, a class or an object:

```python
rr.backtest(on_bar, 'AAPL.csv', lookback=20)     # a function on_bar(data)
rr.backtest(AtrBands, 'AAPL.csv')                # a class with on_bar, instantiated once
rr.backtest(AtrBands(k=2.5), 'AAPL.csv')         # an object with on_bar, configured by you
```

```python
class AtrBands:
    lookback = 20                      # bars per window, read off the class or object

    def __init__(self, k=2.0, qty=10):
        self.k, self.qty = k, qty      # settings
        self.entries = 0               # state kept across bars

    def on_bar(self, d):
        c, h, l = d.close, d.high[1:], d.low[1:]
        if c[0] == 0: return
        atr = (np.maximum(h, c[:-1]) - np.minimum(l, c[:-1])).mean()
        mid, px, band = c.mean(), c[-1], self.k * atr
        if d.position() == 0 and px < mid - band:
            self.entries += 1
            return rr.buy_market(self.qty, take_profit=mid, stop_loss=px - band)
        if d.position() == 0 and px > mid + band:
            self.entries += 1
            return rr.sell_market(self.qty, take_profit=mid, stop_loss=px + band)
```

The same rule gives the same result in every form. A function suits a rule
that keeps no state; a class or object keeps settings and state across bars
on `self`, and an object can be read after the run (`strategy.entries`).
`quickstart.py` has the strategy in all three:

```bash
python3 examples/quickstart.py            # the function
python3 examples/quickstart.py --class    # the class
python3 examples/quickstart.py --object   # an object, read after the run
```

Most strategies in `examples/` and `templates/` are classes. In C++ a
strategy is a lambda, a function or an object with `on_bar(rr::Data&)`.

## Getting data in

One short script per source. Each one runs a strategy on what it loads.

| Script | Source | What it shows |
|---|---|---|
| [`data_csv.py`](python/examples/data_csv.py) | CSV | Pass the path to `rr.backtest`, or `rr.load_csv` it first. Date and Time columns or one timestamp column (epoch s/ms or a date string), any header case, MetaTrader headers, comma, semicolon or tab. |
| [`data_bin.py`](python/examples/data_bin.py) | `.bin` | `rr.write_bin` once; every later run memory-maps the file, with `start=`/`end=` picking a range inside it. |
| [`data_parquet.py`](python/examples/data_parquet.py) | Parquet, pandas | `pd.read_parquet` and pass the DataFrame. A DatetimeIndex or a time column, timezone-aware or UTC. Anything pandas reads works the same way. |
| [`data_alpaca.py`](python/examples/data_alpaca.py) | Alpaca | Crypto with no key, US stocks with free paper keys; trade counts and VWAP notional filled from Alpaca. |
| [`data_databento.py`](python/examples/data_databento.py) | Databento | A DBN file you already have, or a download priced first and refused above $1.00. |
| [`order_flow_bars.py`](python/examples/order_flow_bars.py) | Trades | `rr.ActivityBars` builds volume bars from synthetic trades, `rr.write_flow` stores the buying and selling inside each, and the rule reads it with `data.flow()`. Tick, dollar and imbalance bars work the same way. Needs reamer-py 4.23.0. |
| [`custom_bar_rule.py`](python/examples/custom_bar_rule.py) | Trades | `rr.ActivityBars(rule=...)` builds bars by a rule of your own: here an imbalance bar whose threshold adapts. Needs reamer-py 4.24.0. |

The CSV, `.bin` and Parquet scripts load the same sample bars and print the
same result, bar for bar.

The short version:

```python
import reamer_research as rr
from fetchers.alpaca_bars import fetch_alpaca_crypto   # python/fetchers/

rr.backtest(on_bar, 'AAPL.csv')                   # CSV path, ticker 'AAPL'
rr.backtest(on_bar, 'AAPL.bin')                   # memory-mapped
rr.backtest(on_bar, {'AAPL': df})                 # pandas DataFrame
rr.backtest(on_bar, {'AAPL': numpy_bars})         # numpy array
rr.backtest(on_bar, fetch_alpaca_crypto(['BTC/USD'], '1Hour', '2025-01-01', '2025-01-29'))
```

## The trial and the licence

The free 14-day trial lifts every backtest limit on your computer, for the
app, this package and the C++ library: any number of tickers and bars, no
card. Start it in the app ([install it here](https://reamerlabs.com/download))
with your email and the code we send.

A [Reamer Research licence](https://reamerlabs.com/pricing) is $20 a month,
keeps every limit off and adds live trading. The same code runs unchanged.

Without either, Evaluation Mode limits each backtest to:

| Limit | Value |
|---|---|
| Tickers per run | 1 |
| Bars per run | 500 |

A run past a limit stops with an error that
names the limit; nothing is silently cut. Monte Carlo and the visual trade
diagnostics tool work within the limits. Live and paper trading through
`rr.Relay` need a licence.

## Going live

Reamer Research trades live: your strategy's orders go
through `rr.Relay` to a receiver that places them with Alpaca, a crypto
exchange through ccxt or a MetaTrader 5 broker on Windows, and sends the fills back. The
live loop, the receiver and the broker adapters ship in the
[Reamer Research kit](https://reamerlabs.com/download) and in
`pip install reamer-py`, under the Reamer Research licence, and run with a
[Reamer Research licence](https://reamerlabs.com/pricing). Linux, macOS and
Windows. The steps, the wire format and what the relay sends are in
[Live trading with Reamer Research](https://reamerlabs.com/docs/research-live).

Live trading places real orders with real money. Use it with caution and
read [Risk](https://reamerlabs.com/risk) first; any losses are the user's
responsibility.

## Strategies and templates

| Path | What it is |
|---|---|
| `python/examples/quickstart.py` | The smallest complete run, opened in the visual trade diagnostics tool. |
| `python/examples/quickstart_run.py` | A costed run with `templates/engine_config.json`, which also measures entry cost against the bar. |
| `python/examples/fetch_and_run.py` | A command-line downloader for Alpaca, Databento or a MetaTrader 5 terminal (Windows) that runs a moving-average cross on the bars. |
| `python/examples/*_strategy.py`, `atr_*_bracket.py` | Single-ticker strategies: market, limit and stop entries, brackets, GTD and IOC expiry, risk sizing, console logging. |
| `python/examples/execution_test_suite.py`, `position_stress_test.py` | Strategies that exercise every order kind, time in force, bracket, partial close and reversal, to check fills against the [execution spec](https://reamerlabs.com/docs/execution-spec). |
| `python/examples/multi_asset_*.py` | Multi-ticker strategies. They need a licence. |
| `python/templates/` | Starting points to copy: buy and hold, mean reversion, ATR limit and stop brackets, and two multi-ticker templates (`multi_asset.py`, `replay_verify.py`) that need a licence. `engine_config.json` holds illustrative costs. |
| `python/fetchers/` | Alpaca, Databento and MetaTrader 5 (Windows) bar fetchers that return arrays `rr.backtest` takes directly, and trade fetchers for Alpaca (stocks and crypto) and crypto exchanges through ccxt that feed `rr.ActivityBars`. |
| `python/sample_data/` | Synthetic bars; see its README. |
| `cpp/examples/` | The same ideas in C++ with the one-header wrapper, in all three strategy forms (a lambda, a function, an object with `on_bar`), plus `data_csv.cpp` and `data_bin.cpp` for getting bars in. Each runs on the sample bars, built against the header and library in the kit: `c++ -std=c++20 -O2 cpp/examples/quickstart.cpp -I$KIT/include -L$KIT/lib -lreamer_research -Wl,-rpath,$KIT/lib -o quickstart && ./quickstart`. |

Strategy classes run with `rr.backtest(StrategyClass, 'bars.csv', open_viewer=True)`, or as an object with `rr.backtest(StrategyClass(), 'bars.csv')`.

## Backtest pitfalls, measured

[`research/backtest-pitfalls/`](research/backtest-pitfalls) holds the
Reamer Research backtests behind the measurements on nine FAQ pages:
look-ahead bias, survivorship bias, in-sample and out-of-sample splits,
walk-forward testing, Monte Carlo, how much data, adjusted prices, market
and limit orders, and position sizing. They run on free Yahoo Finance data.

## Rebalancing at scale, measured

[`research/rebalance-scale/`](research/rebalance-scale) times large portfolio
rebalances in Python and C++ on a 2017 laptop: 3,000 stocks over 20 years of
daily bars rebalanced monthly, and 100 rebalances of 32,768 orders each,
across 4,096 and across 32,768 tickers.

## The capacity curve

[`research/capacity-curve/`](research/capacity-curve) holds
`mvo_rebalance.py`, the 50,000-stock, 20-year mean-variance run, and
`curve.py`, which times one rebalance
bar at every power of two from 8 to 262,144 orders, one per ticker:
262,144 orders and 262,144 order actions in one bar is Reamer Research's
limit, and the number of tickers has none. Its bars are generated in
memory for each run, so it needs no data file. It stops before any point
estimated to use more than 75% of the memory available.

## Coming from TradingView or another charting platform

- [Pine Script alternatives](https://reamerlabs.com/faq/pine-script-alternative): Python, MQL5, NinjaScript and plain English compared
- [TradingView alternatives for strategy backtesting](https://reamerlabs.com/vs/tradingview)
- [How do I port a Pine Script strategy to Python?](https://reamerlabs.com/faq/port-pine-script-strategy-to-python)
- [Is TradingView backtesting accurate? How to test a strategy properly](https://reamerlabs.com/faq/test-tradingview-strategy-properly)
- [When a stop and a target fall in the same bar](https://reamerlabs.com/faq/stop-and-target-in-same-bar)

## Documentation

- [The Reamer Research app](https://reamerlabs.com/docs/research-app): the agents, the six tabs, data, live trading
- [Python package](https://reamerlabs.com/docs/python-package)
- [C++ wrapper](https://reamerlabs.com/docs/cpp-wrapper)
- [Execution spec](https://reamerlabs.com/docs/execution-spec): fills, slippage, spread, commission and margin
- [Visual trade diagnostics](https://reamerlabs.com/docs/trade-viewer)
- [Live trading](https://reamerlabs.com/docs/research-live): the relay, a receiver and its wire format
- [Licensing and Evaluation Mode](https://reamerlabs.com/docs/licensing)
- [What a Backtest Costs](https://reamerlabs.com/papers/what-a-backtest-costs.pdf): throughput, memory, scaling and reproducibility of four engines

Questions: support@reamerlabs.com.

## Licence

The code in this repository is under the MIT License (`LICENSE`).

Reamer Research (the reamer-research and reamer-py packages and the kit) is not: it is under
the Reamer Labs Software License Agreement (`LICENSE.txt` in the kit, and in
the wheel's `.dist-info/licenses/`), whose Section 2B grants Evaluation Mode
without payment or a key.
