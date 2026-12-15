"""Downloads the last four weeks of SPY 1-minute bars from Yahoo Finance into data/SPY_1m.csv.
Yahoo serves only about the last 30 days of 1-minute bars, so a later run covers a later window
than the one in results/limits.json (17 November to 11 December 2026)."""
from pathlib import Path
import pandas as pd, yfinance as yf

Path('data').mkdir(exist_ok=True)
end = pd.Timestamp.now(tz='UTC').normalize() + pd.Timedelta(days=1)
parts = []
for k in range(4):
    e = end - pd.Timedelta(days=7 * k); s = e - pd.Timedelta(days=7)
    d = yf.download('SPY', start=s.strftime('%Y-%m-%d'), end=e.strftime('%Y-%m-%d'), interval='1m',
                    auto_adjust=False, progress=False, prepost=False)
    if isinstance(d.columns, pd.MultiIndex):
        d.columns = d.columns.get_level_values(0)
    parts.append(d)
df = pd.concat(parts).sort_index()
df = df[~df.index.duplicated()][['Open', 'High', 'Low', 'Close', 'Volume']]
df.to_csv('data/SPY_1m.csv')
print(len(df), df.index.min(), df.index.max())
