"""Survivorship: equal-weight today's S&P 500 members over the last ten years, against RSP,
the Invesco S&P 500 Equal Weight ETF, which held each year's actual members.
Members: Wikipedia 'List of S&P 500 companies' fetched 2026-12-15. Prices: Yahoo Finance adjusted closes.
Rebalanced to equal weight on the first trading day of each quarter (RSP's index rebalances quarterly).
Only members with prices from the start of the window are included; RSP's 0.20% fee is left in its returns."""
import re, json, urllib.request, pandas as pd, numpy as np, yfinance as yf
req = urllib.request.Request('https://en.wikipedia.org/wiki/List_of_S%26P_500_companies', headers={'User-Agent': 'research-script/1.0'})
html = urllib.request.urlopen(req, timeout=30).read().decode()
table = html[html.index('id="constituents"'):]; table = table[:table.index('</table>')]
tick = sorted({t.replace('.', '-') for t in re.findall(r'<tr[^>]*>\s*<td[^>]*>(?:<a[^>]*>)?([A-Z.]+)(?:</a>)?\s*</td>', table)})
print('members', len(tick))
START, END = '2016-12-14', '2026-12-15'
px = yf.download(tick + ['RSP', 'SPY'], start=START, end=END, auto_adjust=True, progress=False, threads=True)['Close']
first = px.index[0]
have = [t for t in tick if t in px and pd.notna(px[t].iloc[0]) and px[t].notna().sum() > 0.95 * len(px)]
rets = px[have].pct_change().iloc[1:]
q = rets.index.to_series().dt.to_period('Q')
eq = 1.0; curve = []
for _, block in rets.groupby(q):
    w = np.ones(len(have)) / len(have)
    growth = (1 + block.fillna(0)).cumprod()
    v = eq * (growth.values @ w)
    curve.extend(v); eq = v[-1]
cur = pd.Series(curve, index=rets.index)
yrs = len(cur) / 252
def cagr(x): return round((x.iloc[-1] / x.iloc[0]) ** (252 / (len(x) - 1)) - 1, 4) * 100
rsp = px['RSP'].dropna(); spy = px['SPY'].dropna()
R = dict(members_listed=len(tick), members_with_full_history=len(have), window=[str(px.index[0].date()), str(px.index[-1].date())],
         survivors_total_pct=round((cur.iloc[-1] - 1) * 100, 1), survivors_cagr_pct=round((cur.iloc[-1]) ** (1 / yrs) * 100 - 100, 2),
         rsp_total_pct=round((rsp.iloc[-1] / rsp.iloc[0] - 1) * 100, 1), rsp_cagr_pct=cagr(rsp),
         spy_total_pct=round((spy.iloc[-1] / spy.iloc[0] - 1) * 100, 1), spy_cagr_pct=cagr(spy),
         missing=[t for t in tick if t not in have])
json.dump(R, open('results/survivors.json', 'w'), indent=1); print({k: v for k, v in R.items() if k != 'missing'}, len(R['missing']))
