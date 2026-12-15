"""Downloads today's S&P 500 members (Wikipedia, 'List of S&P 500 companies') and their daily
bars from Yahoo Finance, dividend- and split-adjusted, 14 Dec 2016 to 14 Dec 2026, into
data/sp500/{ticker}.csv, with RSP and SPY. The published run fetched the list on 15 Dec 2026."""
import re, json, urllib.request
from pathlib import Path
import pandas as pd, yfinance as yf

req = urllib.request.Request('https://en.wikipedia.org/wiki/List_of_S%26P_500_companies', headers={'User-Agent': 'research-script/1.0'})
html = urllib.request.urlopen(req, timeout=30).read().decode()
table = html[html.index('id="constituents"'):]; table = table[:table.index('</table>')]
members = sorted({t.replace('.', '-') for t in re.findall(r'<tr[^>]*>\s*<td[^>]*>(?:<a[^>]*>)?([A-Z.]+)(?:</a>)?\s*</td>', table)})
out = Path('data/sp500'); out.mkdir(parents=True, exist_ok=True)
(out / 'members.json').write_text(json.dumps(members))
px = yf.download(members + ['RSP', 'SPY'], start='2016-12-14', end='2026-12-15', auto_adjust=True, progress=False, threads=True)
for t in members + ['RSP', 'SPY']:
    d = pd.DataFrame({c.lower(): px[c][t] for c in ['Open', 'High', 'Low', 'Close', 'Volume']}).dropna()
    if len(d):
        d.to_csv(out / f'{t}.csv')
print(len(members), 'members')
