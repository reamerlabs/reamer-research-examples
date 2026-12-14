# Sample data

Both files are synthetic. They are not market data and do not show any real
instrument's prices.

| File | Bars | What it is |
|---|---|---|
| `SAMPLE_5min.csv` | 936 five-minute bars, 2025-01-02 to 2025-01-17 | A seeded random walk. It fits inside Evaluation Mode, so it runs without a licence. |
| `AAPL.csv` | 100 daily bars over 139 days, from 2024-01-02 | A synthetic daily series named for the ticker the multi-ticker examples expect. A run on it alone fits inside Evaluation Mode; the multi-ticker examples need a licence. |

Both use the CSV layout `rr.backtest` and `rr.load_csv` read:
`Date,Time,Open,High,Low,Close,Volume`, times in UTC.

For real bars, `../examples/fetch_and_run.py` downloads them from Alpaca or
Databento.
