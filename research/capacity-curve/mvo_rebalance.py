"""262,144 stocks, 10 years of daily bars, a mean-variance portfolio rebalanced every month.

One backtest: 120 monthly rebalances of the whole book. Every 21st trading day (a month),
on_bar re-optimises all 262,144 assets and trades them to the new targets:

1. Risk model: the monthly returns of the last 24 months for every asset (a 262,144 x 24
   numpy matrix the strategy keeps) give a 10-factor statistical model by SVD:
   covariance = B B' + D, with B the factor loadings and D each asset's own variance.
2. Expected returns: each asset's mean monthly return over the same 24 months.
3. Weights: the mean-variance optimum w = inverse(covariance) x expected returns, solved in
   closed form with the Woodbury identity, so no 262,144 x 262,144 matrix is ever formed (it
   would be 550 GB). Scaled to a gross exposure (long plus short) of half the capital.
4. Orders: target shares minus the positions the engine reports, sent as two batches of market
   orders, the sells first so the margin they free is there for the buys.

The strategy reads and trades the whole book as numpy arrays: data.last('close') and
data.positions() are one array each for every asset, and rr.market_orders() is one order per
asset. No Python loop runs over the 262,144 assets.

A full covariance matrix at this size cannot be held by any computer, so large universes are
optimised through a factor model like this one; the optimisation itself is exact for that model.

The bars are synthetic daily bars on weekdays: a 10-factor return model plus each asset's own
noise. Two years of history fill the risk model, then ten years are traded: 12 years, 3,025
bars per asset, 51 GB in all, run memory-mapped so the data can be larger than the computer's
memory. They are written as one time-major file (every asset's bar for day 0, then day 1, ...),
the best practice for a multi-asset run larger than memory: each step of the run reads one
contiguous slice of the file. --layout ticker writes one .bin file per ticker instead, the
best practice for single-asset and small runs. A file already there is reused. Release 4.26.0
or later. It needs a Reamer Research licence: https://reamerlabs.com/pricing

    python mvo_rebalance.py --dir /a/disk/with/55GB/free
    python mvo_rebalance.py --tickers 4096 --rebalances 12 --dir /tmp/small   # a quick try

Measured: the whole run; per rebalance day, the strategy's share (reading prices and positions,
the optimisation, building the orders) and the engine's (taking the orders and filling the
previous ones); orders per second and per minute; peak memory, and on Linux the peak heap
(memory not backed by the data file)."""
import argparse
import json
import statistics
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import curve  # noqa: E402  machine(), peak_rss_mb()

RESULTS = HERE / 'results' / 'mvo.json'
EVERY, WINDOW, FACTORS = 21, 24, 10       # trading days a month, months of history, factors
GROSS = 0.5                              # long plus short, as a share of capital
START = 1_104_710_400                    # Monday 3 January 2005


def weekdays(i):
    """Timestamps of trading days i (an int64 array), Monday to Friday."""
    return START + (i // 5 * 7 + i % 5) * 86400


def write_bars(d, names, bars, rr):
    """One .bin file per ticker: returns from FACTORS common factors plus the asset's own noise."""
    rng = np.random.default_rng(2026)
    f = rng.normal(0, 0.006, (bars, FACTORS))                 # the factor returns, shared
    ts = weekdays(np.arange(bars, dtype=np.int64))
    chunk = max(1, 2**22 // bars)
    for s0 in range(0, len(names), chunk):
        m = min(chunk, len(names) - s0)
        beta = rng.normal(0, 1, (m, FACTORS)) / np.sqrt(FACTORS)
        eps = rng.normal(0, 0.01, (m, bars))
        drift = rng.normal(0.0002, 0.0002, (m, 1))
        if all((d / f'{names[s0 + j]}.bin').exists() for j in (0, m - 1)):
            continue                                           # same draws, so later chunks match
        r = beta @ f.T + eps + drift
        c = 50 * np.exp(np.cumsum(r, axis=1))
        o = np.concatenate([c[:, :1], c[:, :-1]], axis=1)
        a = np.zeros((m, bars), rr.BAR_DTYPE)
        a['ts'], a['open'], a['close'] = ts, o, c
        a['high'] = np.maximum(o, c) * 1.005
        a['low'] = np.minimum(o, c) * 0.995
        a['volume'], a['tick_count'] = 1e6, -1
        for j in range(m):
            rr.write_bin(d / f'{names[s0 + j]}.bin', a[j])


def write_wide(path, names, bars, rr):
    """One time-major file, written a block of rows at a time: the same model as write_bars(),
    drawn row by row, so memory stays bounded whatever the number of assets."""
    rng = np.random.default_rng(2026)
    n = len(names)
    f = rng.normal(0, 0.006, (bars, FACTORS))
    beta = rng.normal(0, 1, (n, FACTORS)) / np.sqrt(FACTORS)
    drift = rng.normal(0.0002, 0.0002, n)
    logc = np.full(n, np.log(50.0))
    prev = None
    block = max(1, 2**22 // n)
    with rr.WideWriter(path, names, bars) as w:
        for t0 in range(0, bars, block):
            k = min(block, bars - t0)
            r = f[t0:t0 + k] @ beta.T + rng.normal(0, 0.01, (k, n)) + drift
            lc = logc + np.cumsum(r, axis=0)
            c = np.exp(lc)
            o = np.concatenate([(c[:1] if prev is None else prev[None]), c[:-1]], axis=0)
            a = np.zeros((k, n), rr.BAR_DTYPE)
            a['ts'] = weekdays(np.arange(t0, t0 + k, dtype=np.int64))[:, None]
            a['open'], a['close'] = o, c
            a['high'] = np.maximum(o, c) * 1.005
            a['low'] = np.minimum(o, c) * 0.995
            a['volume'], a['tick_count'] = 1e6, -1
            w.write(a)
            logc, prev = lc[-1], c[-1]


def heap_mb():
    """This process's memory not backed by a file (Linux: RssAnon), in MB; None elsewhere."""
    try:
        with open('/proc/self/status') as f:
            return next(int(l.split()[1]) // 1024 for l in f if l.startswith('RssAnon'))
    except (OSError, StopIteration):
        return None


def mean_variance(R, gross):
    """R: assets x WINDOW returns. Dollar weights of the mean-variance optimum under a
    FACTORS-factor model, scaled to `gross` total long plus short."""
    mu = R.mean(axis=1)
    X = R - mu[:, None]
    # Factor model by SVD through the small WINDOW x WINDOW Gram matrix.
    vals, vecs = np.linalg.eigh(X.T @ X)
    top = np.argsort(vals)[::-1][:FACTORS]
    B = X @ vecs[:, top] / np.sqrt(R.shape[1])                 # loadings, assets x FACTORS
    var = X.var(axis=1)
    D = np.maximum(var - (B * B).sum(axis=1), 0.1 * var) + 1e-12
    # Woodbury: inverse(B B' + D) mu = D^-1 mu - D^-1 B (I + B' D^-1 B)^-1 B' D^-1 mu
    Dm = mu / D
    DB = B / D[:, None]
    w = Dm - DB @ np.linalg.solve(np.eye(FACTORS) + B.T @ DB, B.T @ Dm)
    return w * (gross / np.abs(w).sum())


class MeanVariance:
    lookback = 1

    def __init__(self, rr, names, capital, rebalances, report_every):
        self.rr, self.names, self.capital = rr, names, capital
        self.rebalances, self.report_every = rebalances, report_every
        self.R = np.zeros((len(names), WINDOW), np.float32)
        self.last = None
        self.k = self.samples = self.done = self.orders = 0
        self.t_out, self.was_rebalance = None, False
        self.quiet_gaps, self.rebalance_gaps = [], []
        self.strategy_s, self.optimise_s = [], []
        self.t_first = self.t_end = None
        self.peak_heap_mb = heap_mb()

    def on_bar(self, data):
        t_in = time.perf_counter()
        h = heap_mb()
        if h is not None and h > (self.peak_heap_mb or 0):
            self.peak_heap_mb = h
        if self.t_out is not None:
            if self.was_rebalance:
                self.rebalance_gaps.append(t_in - self.t_out)
            elif self.t_first is not None:             # quiet days once the book is held
                self.quiet_gaps.append(t_in - self.t_out)
        self.k += 1
        self.was_rebalance = False
        if self.k % EVERY or self.done >= self.rebalances:
            if self.done >= self.rebalances and self.t_end is None:
                self.t_end = t_in
            self.t_out = time.perf_counter()
            return None
        px = data.last('close')                                 # every asset, in names order
        if self.last is not None:
            self.R = np.roll(self.R, -1, axis=1)
            self.R[:, -1] = np.log(px / self.last)
            self.samples += 1
        self.last = px
        if self.samples < WINDOW:                              # still filling the window
            self.t_out = time.perf_counter()
            return None
        t_opt = time.perf_counter()
        w = mean_variance(self.R.astype(np.float64), GROSS * self.capital)
        target = np.rint(w / px)
        self.optimise_s.append(time.perf_counter() - t_opt)
        delta = target - data.positions()
        # Sells first, so the margin they free is there when the buys fill. A zero sends nothing.
        out = [self.rr.market_orders(np.minimum(delta, 0)), self.rr.market_orders(np.maximum(delta, 0))]
        sent = len(out[0]) + len(out[1])
        self.orders += sent
        self.done += 1
        if self.t_first is None:
            self.t_first = t_in
        self.was_rebalance = True
        self.t_out = time.perf_counter()
        self.strategy_s.append(self.t_out - t_in)
        if self.report_every and self.done % self.report_every == 0:
            el = self.t_out - self.t_first
            print(f'{time.strftime("%H:%M:%S")} {self.done:,} rebalances, {sent:,} orders in the '
                  f'last, {el / 60:.1f} min since the first', flush=True)
        return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--tickers', type=int, default=262_144)
    ap.add_argument('--rebalances', type=int, default=120, help='monthly rebalances (120: ten years)')
    ap.add_argument('--dir', default=str(HERE / 'bins'), help='where the .bin files go')
    ap.add_argument('--layout', choices=('wide', 'ticker'), default='wide',
                    help='wide: one time-major file (default); ticker: one .bin file per ticker')
    args = ap.parse_args(argv)
    import reamer_research as rr
    n, R, d = args.tickers, args.rebalances, Path(args.dir)
    bars = EVERY * (WINDOW + R) + 1          # two years of history, R months traded, last fills land
    d.mkdir(parents=True, exist_ok=True)
    width = len(str(n - 1))
    names = [f'T{i:0{width}d}' for i in range(n)]
    t0 = time.perf_counter()
    wide = d / f'universe-{n}x{bars}.bin'
    if args.layout == 'wide':
        if not wide.exists():
            write_wide(wide, names, bars, rr)
        data = str(wide)
        what = f'one time-major file of {n:,} assets x {bars:,} bars'
    else:
        write_bars(d, names, bars, rr)
        data = {nm: str(d / f'{nm}.bin') for nm in names}
        what = f'{n:,} files of {bars:,} bars'
    gen_s = time.perf_counter() - t0
    print(f'{what} ({n * bars * 64 / 1e9:.0f} GB) ready in {gen_s:.0f} s', flush=True)
    capital = 1e12
    s = MeanVariance(rr, names, capital, R, report_every=12)
    t0 = time.perf_counter()
    try:
        r = rr.backtest(s, data, initial_capital=capital, spread=0.01)
    except rr.EvaluationLimit as e:
        print(f'Evaluation Mode runs one ticker and at most 500 bars; this needs the 14-day trial or a Reamer Research '
              f'licence ($20 a month: https://reamerlabs.com/pricing). {e}', file=sys.stderr)
        return 2
    run_s = time.perf_counter() - t0
    h = heap_mb()
    if h is not None and h > (s.peak_heap_mb or 0):
        s.peak_heap_mb = h
    quiet = statistics.median(s.quiet_gaps)
    engine = max(statistics.median(s.rebalance_gaps) - quiet, 0.0)
    strat = statistics.median(s.strategy_s)
    span = (s.t_end or time.perf_counter()) - s.t_first
    keys = ('total_orders', 'filled_orders', 'cancelled_orders', 'rejected_orders', 'trades')
    out = dict(
        release=rr.__version__, machine=curve.machine(), run_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        layout=args.layout, tickers=n, rebalances=s.done, rebalance_every_days=EVERY, years_traded=round(R / 12, 1), years_of_data=round(bars / 252, 1), window=WINDOW, factors=FACTORS,
        bars_per_ticker=bars, bars=n * bars, data_gb=round(n * bars * 64 / 1e9, 1),
        run_s=round(run_s, 1), startup_s=round(s.t_first - t0, 1) if s.t_first else None,
        rebalancing_span_s=round(span, 1), orders_sent=s.orders,
        orders_per_s_over_span=round(s.orders / span), orders_per_min_over_span=round(60 * s.orders / span),
        rebalance_bar_s=round(strat + engine, 3), strategy_s_per_rebalance=round(strat, 3),
        optimise_s_per_rebalance=round(statistics.median(s.optimise_s), 3),
        engine_s_per_rebalance=round(engine, 3), quiet_bar_s=round(quiet, 3),
        peak_rss_mb=curve.peak_rss_mb(), peak_heap_mb=s.peak_heap_mb, file_gen_s=round(gen_s, 1),
        total_return_pct=round(float(r.summary['total_return_pct']), 2),
        **{k: int(r.summary[k]) for k in keys})
    print(json.dumps(out), flush=True)
    RESULTS.parent.mkdir(exist_ok=True)
    runs = json.loads(RESULTS.read_text()) if RESULTS.exists() else []
    runs.append(out)
    RESULTS.write_text(json.dumps(runs, indent=1) + '\n')
    print('numbers:', RESULTS)
    return 0


if __name__ == '__main__':
    sys.exit(main())
