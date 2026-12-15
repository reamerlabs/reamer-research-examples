"""Downloads the daily bars measure.py uses from Yahoo Finance into data/."""
from pathlib import Path
import pandas as pd, yfinance as yf

Path('data').mkdir(exist_ok=True)
for t in ['SPY', 'QQQ', 'TLT', 'GLD', 'AAPL', 'NVDA']:
    d = yf.download(t, start='2005-01-01', end='2026-12-15', auto_adjust=False, actions=True, progress=False)
    if isinstance(d.columns, pd.MultiIndex):
        d.columns = d.columns.get_level_values(0)
    d.to_csv(f'data/{t}_1d.csv')
    print(t, len(d), d.index.min().date(), d.index.max().date())
