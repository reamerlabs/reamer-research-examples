"""Writes the synthetic bars both rebalance benchmarks run on, so the Python and C++ runs read
the same bytes. Each ticker is a seeded random walk of daily bars (1% daily volatility, high and
low 0.5% beyond the open and close). Prices are synthetic on purpose: the run time depends on
the number of tickers, bars, orders and fills, not on what the prices are.

    python gen_bars.py universe   # 3,000 tickers x 5,040 daily bars (20 years), 968 MB
    python gen_bars.py book       # 4,096 tickers x 2,100 daily bars, 551 MB
    python gen_bars.py names      # 32,768 tickers x 2,100 daily bars, 4.4 GB

File layout: int64 tickers, int64 bars, then tickers x bars records in the engine's bar layout
(ReamerOhlcvBar, 64 bytes), ticker by ticker. Ticker i is named T00000 + i."""
import sys
from pathlib import Path
import numpy as np
import reamer_research as rr

SIZES = {'universe': (3000, 5040), 'book': (4096, 2100), 'names': (32768, 2100)}


def write(case):
    n, b = SIZES[case]
    out = Path('data') / f'{case}.bars'
    out.parent.mkdir(exist_ok=True)
    rng = np.random.default_rng(2026)
    ts = 1_104_537_600 + np.arange(b, dtype=np.int64) * 86400   # daily from 2005-01-01 UTC
    with open(out, 'wb') as f:
        np.array([n, b], dtype=np.int64).tofile(f)
        for _ in range(n):
            c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, b)))
            o = np.r_[c[0], c[:-1]]
            a = np.zeros(b, rr.BAR_DTYPE)
            a['ts'], a['open'], a['close'] = ts, o, c
            a['high'] = np.maximum(o, c) * 1.005
            a['low'] = np.minimum(o, c) * 0.995
            a['volume'], a['tick_count'] = 1e6, -1
            a.tofile(f)
    print(f'{out}: {n:,} tickers x {b:,} bars')


def read(case):
    """The bars as {name: array}, each a view into one array read from the file."""
    path = Path('data') / f'{case}.bars'
    n, b = np.fromfile(path, dtype=np.int64, count=2)
    bars = np.fromfile(path, dtype=rr.BAR_DTYPE, offset=16).reshape(n, b)
    return {f'T{i:05d}': bars[i] for i in range(n)}


if __name__ == '__main__':
    for case in sys.argv[1:] or SIZES:
        write(case)
