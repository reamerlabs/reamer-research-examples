"""Market vs limit entries on SPY 5-minute bars, built from data/SPY_1m.csv (run fetch_intraday.py first).
The published run covered 17 November to 11 December 2026, regular hours, 1,366 bars.
Rule: 14-bar RSI; buy when it closes below 30, sell at the next bar's open after it closes above 50.
Market: buy at the next bar's open. Limit: buy limit $0.05 to $0.50 below the signal close, good for 1 or 3 bars.
Touch: fills if a bar's low reaches the limit. Through: needs the low at least $0.01 below it.
A bar that opens below the limit fills at its open."""
import json, pandas as pd, numpy as np
m = pd.read_csv('data/SPY_1m.csv', index_col=0)
m.index = pd.to_datetime(m.index, utc=True).tz_convert('America/New_York')
b = m.resample('5min').agg({'Open':'first','High':'max','Low':'min','Close':'last'}).dropna()
d = b.Close.diff(); up = d.clip(lower=0).ewm(alpha=1/14, adjust=False).mean(); dn = (-d.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
rsi = 100 - 100/(1+up/dn)
def run(mode, off=0.05, good=3):
    out=[]; i=14; n=len(b)
    while i < n-1:
        if rsi.iloc[i] < 30:
            sig=i; lim=b.Close.iloc[i]-off; ei=None; px=None
            if mode=='market': ei=i+1; px=b.Open.iloc[i+1]
            else:
                for j in range(i+1, min(i+1+good, n)):
                    if b.Open.iloc[j] <= lim: ei=j; px=b.Open.iloc[j]; break
                    if (mode=='touch' and b.Low.iloc[j] <= lim) or (mode=='through' and b.Low.iloc[j] <= lim-0.01): ei=j; px=lim; break
            if ei is None: out.append(dict(sig=str(b.index[sig]), filled=False)); i+=1; continue
            k=ei
            while k < n-1 and not rsi.iloc[k] > 50: k+=1
            xp=b.Open.iloc[k+1] if k < n-1 else b.Close.iloc[-1]
            out.append(dict(sig=str(b.index[sig]), filled=True, entry=round(px,2), exit=round(xp,2), pnl=round(xp-px,4)))
            i=k+1
        else: i+=1
    return out
R={'grid':[]}
mk=pd.DataFrame(run('market')).set_index('sig')
R['market']=dict(fills=int(mk.filled.sum()), pnl_per_share=round(mk.pnl.sum(),2))
for off in [0.05,0.10,0.25,0.50]:
  for good in [1,3]:
    row=dict(offset=off, good_bars=good)
    for mode in ['touch','through']:
        t=pd.DataFrame(run(mode,off,good)).set_index('sig'); f=t[t.filled]
        row[mode+'_fills']=int(len(f)); row[mode+'_pnl']=round(f.pnl.sum(),2)
    R['grid'].append(row); print(row)
R['bars']=len(b); R['span']=[str(b.index[0]),str(b.index[-1])]
json.dump(R,open('results/limits.json','w'),indent=1); print(R['market'])
