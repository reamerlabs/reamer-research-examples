"""The capacity curve: how long one bar takes with 8 to 262,144 orders in it, one point at every
power of two. 262,144 orders and 262,144 order actions in one bar is Reamer Research's limit; the
number of tickers has none. Here each order goes to its own ticker, so on_bar rebalances that
many tickers.

Each point is its own backtest, run in a fresh process. Its bars are generated in memory for that
run, a seeded random walk per ticker, and never written to disk, so the largest point needs no
multi-gigabyte data file. Every 4th bar, on_bar reprices the previous rebalance's resting limit
orders so they fill (one modify_order per ticker) and sends one new resting limit order per
ticker: N orders and N actions in one bar.

    python curve.py                 # every point, 2^3 to 2^18, then results/ and curve.png
    python curve.py --to 12         # stop at 4,096 tickers
    python curve.py --plot-only     # redraw curve.png from results/curve.json

Before each point the script estimates its peak memory from the points already run. If a point
would use more than 75% of the memory available now, it stops there with a warning; pass
--allow-high-memory to run it anyway. Close other programs first for the largest points.

Every point but the first needs more than Evaluation Mode (one ticker, at most 500 bars), so
the curve needs the 14-day trial (start it in the app) or a licence: https://reamerlabs.com/pricing

Measured per point:
- rebalance_bar_s: wall time of one rebalance bar, median over the run: on_bar building the
  orders and actions, plus the time until the next on_bar call beyond a quiet bar's (the engine
  taking the orders and actions, and the next bar's fills).
- engine_us_per_name: that engine share divided by the tickers, so one new order plus one
  modify_order and its fill.
- run_s: the whole backtest call; peak_rss_mb: the process's peak memory, bars included."""
import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = HERE / 'results' / 'curve.json'
PLOT = HERE / 'curve.png'
EVERY, REBALANCES = 4, 12
BARS = EVERY * REBALANCES + 1          # the last rebalance's fills land on the last bar
LIMIT_SHARE = 0.75
FIRST_GUESS_MB = (100, 0.0095)         # base MB, MB per ticker (measured): until two points have run


# ---------------------------------------------------------------- memory, on each platform

def available_mb():
    """Memory the system can give a new process now, in MB (None if unknown)."""
    try:
        if sys.platform.startswith('linux'):
            for line in open('/proc/meminfo'):
                if line.startswith('MemAvailable:'):
                    return int(line.split()[1]) // 1024
        if sys.platform == 'darwin':
            out = subprocess.run(['vm_stat'], capture_output=True, text=True).stdout
            page = int(out.split('page size of ')[1].split()[0])
            pages = {k.strip(): int(v.strip().rstrip('.')) for k, v in
                     (l.split(':', 1) for l in out.splitlines()[1:] if ':' in l)}
            free = sum(pages.get(k, 0) for k in ('Pages free', 'Pages inactive',
                                                  'Pages speculative', 'Pages purgeable'))
            return free * page // 2**20
        if sys.platform == 'win32':
            import ctypes

            class Status(ctypes.Structure):
                _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                            ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                            ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                            ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
                            ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]
            s = Status()
            s.dwLength = ctypes.sizeof(Status)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s))
            return s.ullAvailPhys // 2**20
    except Exception:
        pass
    return None


def peak_rss_mb():
    """This process's peak memory, in MB."""
    if sys.platform == 'win32':
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD),
                        ('PeakWorkingSetSize', ctypes.c_size_t), ('WorkingSetSize', ctypes.c_size_t),
                        ('QuotaPeakPagedPoolUsage', ctypes.c_size_t), ('QuotaPagedPoolUsage', ctypes.c_size_t),
                        ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
                        ('QuotaNonPagedPoolUsage', ctypes.c_size_t), ('PagefileUsage', ctypes.c_size_t),
                        ('PeakPagefileUsage', ctypes.c_size_t)]
        c = Counters()
        c.cb = ctypes.sizeof(Counters)
        ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.windll.kernel32.GetCurrentProcess(),
                                                 ctypes.byref(c), c.cb)
        return round(c.PeakWorkingSetSize / 2**20)
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / 2**20) if sys.platform == 'darwin' else round(peak / 1024)


def machine():
    cpu = platform.processor() or platform.machine()
    if sys.platform.startswith('linux'):
        cpu = next((l.split(':', 1)[1].strip() for l in open('/proc/cpuinfo')
                    if l.startswith('model name')), cpu)
    elif sys.platform == 'darwin':
        cpu = subprocess.run(['sysctl', '-n', 'machdep.cpu.brand_string'], capture_output=True,
                             text=True).stdout.strip() or cpu
    total = None
    try:
        if sys.platform.startswith('linux'):
            total = next(int(l.split()[1]) // 1024 for l in open('/proc/meminfo')
                         if l.startswith('MemTotal'))
        elif sys.platform == 'darwin':
            total = int(subprocess.run(['sysctl', '-n', 'hw.memsize'], capture_output=True,
                                       text=True).stdout) // 2**20
    except Exception:
        pass
    return dict(cpu=cpu, logical_cpus=os.cpu_count(), ram_gb=round(total / 1024, 1) if total else None,
                os=platform.platform(), python=platform.python_version())


# ---------------------------------------------------------------- one point, in a child process

def bars_for(n):
    """n tickers x BARS bars, generated in memory: {name: array in the engine's bar layout}."""
    import numpy as np
    import reamer_research as rr
    rng = np.random.default_rng(2026)
    ts = 1_104_537_600 + np.arange(BARS, dtype=np.int64) * 86400
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, (n, BARS)), axis=1))
    o = np.concatenate([c[:, :1], c[:, :-1]], axis=1)
    a = np.zeros((n, BARS), rr.BAR_DTYPE)
    a['ts'], a['open'], a['close'] = ts, o, c
    a['high'] = np.maximum(o, c) * 1.005
    a['low'] = np.minimum(o, c) * 0.995
    a['volume'], a['tick_count'] = 1e6, -1
    width = len(str(n - 1))
    return {f'T{i:0{width}d}': a[i] for i in range(n)}


class Rebalance:
    """Every EVERY-th bar: reprice last time's resting orders so they fill, and rest one new
    limit order per ticker. Times each bar from the end of one on_bar call to the start of the
    next, which is the engine's share of that bar."""
    lookback = 1

    def __init__(self, names):
        import reamer_research as rr
        self.rr, self.names = rr, names
        self.k, self.t_out, self.was_rebalance = 0, None, False
        self.quiet_gaps, self.rebalance_gaps, self.strategy_s = [], [], []
        self.max_orders = self.max_actions = 0

    def on_bar(self, data):
        t_in = time.perf_counter()
        if self.t_out is not None:
            (self.rebalance_gaps if self.was_rebalance else self.quiet_gaps).append(t_in - self.t_out)
        self.k += 1
        self.was_rebalance = self.k % EVERY == 0
        out = None
        if self.was_rebalance:
            rr = self.rr
            out = [rr.modify_order(o['order_id'], price=float(data[o['ticker']].close[-1]) * 1.02)
                   for o in data.open_orders()]
            self.max_actions = max(self.max_actions, len(out))
            out += [rr.buy_limit(float(data[name].close[-1]) * 0.5, 1, ticker=name)
                    for name in self.names]
            self.max_orders = max(self.max_orders, len(out) - self.max_actions)
        self.t_out = time.perf_counter()
        if self.was_rebalance:
            self.strategy_s.append(self.t_out - t_in)
        return out


def point(k):
    import reamer_research as rr
    n = 2 ** k
    t0 = time.perf_counter()
    bars = bars_for(n)
    gen_s = time.perf_counter() - t0
    s = Rebalance(list(bars))
    t0 = time.perf_counter()
    try:
        r = rr.backtest(s, bars, initial_capital=1e15, spread=0.01)
    except rr.EvaluationLimit as e:
        return dict(k=k, tickers=n, evaluation_limit=str(e))
    except RuntimeError as e:
        if 'on_bar returned more than' not in str(e):
            raise
        return dict(k=k, tickers=n, order_limit=str(e))    # an engine before 262,144 per bar
    run_s = time.perf_counter() - t0
    # The first rebalance has nothing to reprice; time the ones that do both.
    strat = s.strategy_s[1:len(s.rebalance_gaps)]
    gaps = s.rebalance_gaps[1:]
    quiet = statistics.median(s.quiet_gaps)
    engine = max(statistics.median(gaps) - quiet, 0.0)
    keys = ('total_orders', 'filled_orders', 'cancelled_orders', 'rejected_orders', 'trades')
    return dict(
        k=k, tickers=n, bars=n * BARS, orders_in_one_bar=s.max_orders,
        actions_in_one_bar=s.max_actions,
        rebalance_bar_s=round(statistics.median(strat) + engine, 4),
        strategy_s_per_rebalance=round(statistics.median(strat), 4),
        engine_s_per_rebalance=round(engine, 4),
        engine_us_per_name=round(engine / n * 1e6, 2),
        quiet_bar_s=round(quiet, 4), run_s=round(run_s, 2), generate_s=round(gen_s, 2),
        peak_rss_mb=peak_rss_mb(), **{key: int(r.summary[key]) for key in keys})


# ---------------------------------------------------------------- the curve

def estimate_mb(done, n):
    """Peak memory of a point with n tickers, from the two largest points run so far."""
    pts = sorted((p['tickers'], p['peak_rss_mb']) for p in done)
    if len(pts) < 2:
        base, per = FIRST_GUESS_MB
        return base + per * n
    (n1, m1), (n2, m2) = pts[-2], pts[-1]
    per = max((m2 - m1) / (n2 - n1), 0)
    return m2 + per * (n - n2)


def plot(runs, release, mach):
    try:
        import matplotlib
        if 'matplotlib.pyplot' not in sys.modules:
            matplotlib.use('Agg')    # no window when run as a script
        import matplotlib.pyplot as plt
    except ImportError:
        print('matplotlib is not installed, so no curve.png; the numbers are in', RESULTS)
        return None
    runs = sorted(runs, key=lambda p: p['tickers'])
    x = [p['tickers'] for p in runs]
    ink, muted, accent = '#1f2328', '#6e7781', '#2f6fde'
    fig, (a, b) = plt.subplots(1, 2, figsize=(11, 4.4), constrained_layout=True)
    for ax in (a, b):
        ax.set_xscale('log', base=2)
        ax.set_xticks(x)
        ax.set_xticklabels([f'{v:,}' if v >= 1024 else str(v) for v in x], rotation=45,
                           ha='right', fontsize=8, color=muted)
        ax.tick_params(axis='y', labelsize=8, colors=muted)
        ax.grid(True, which='major', color='#d0d7de', linewidth=0.6)
        for side in ('top', 'right'):
            ax.spines[side].set_visible(False)
        for side in ('left', 'bottom'):
            ax.spines[side].set_color('#d0d7de')
        ax.set_xlabel('Orders in one bar (one per ticker, plus as many modify_order actions)',
                      fontsize=9, color=ink)
    y = [p['rebalance_bar_s'] for p in runs]
    a.set_yscale('log')
    a.plot(x, y, color=accent, linewidth=2, marker='o', markersize=4)
    a.set_title('Seconds for one rebalance bar', loc='left', fontsize=11, color=ink)
    a.annotate(f'{y[-1]:.2f} s', (x[-1], y[-1]), textcoords='offset points', xytext=(-6, 8),
               ha='right', fontsize=9, color=ink)
    u = [p['engine_us_per_name'] for p in runs]
    b.plot(x, u, color=accent, linewidth=2, marker='o', markersize=4)
    b.set_ylim(bottom=0)
    b.set_title('Engine microseconds per ticker rebalanced', loc='left', fontsize=11, color=ink)
    fig.suptitle(f'Reamer Research {release}, Python strategy, {mach["cpu"]}', x=0.01,
                 ha='left', fontsize=10, color=muted)
    fig.savefig(PLOT, dpi=150)
    print('curve:', PLOT)
    return fig


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--from', dest='lo', type=int, default=3, help='first power of two (default 3)')
    ap.add_argument('--to', dest='hi', type=int, default=18, help='last power of two (default 18)')
    ap.add_argument('--allow-high-memory', action='store_true',
                    help='run points estimated above 75%% of available memory')
    ap.add_argument('--plot-only', action='store_true')
    ap.add_argument('--point', type=int, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.point is not None:
        print(json.dumps(point(args.point)), flush=True)
        return 0
    import reamer_research as rr
    release, mach = rr.__version__, machine()
    if args.plot_only:
        runs = json.loads(RESULTS.read_text())[-1]
        plot(runs['points'], runs['release'], runs['machine'])
        return 0
    if not 3 <= args.lo <= args.hi <= 18:
        ap.error('points run from 3 to 18 (8 to 262,144 orders in one bar)')
    print(f'Reamer Research {release} on {mach["cpu"]}, {mach["ram_gb"]} GB RAM, Python {mach["python"]}')
    print(f'{"tickers":>8} {"orders/bar":>11} {"rebalance bar":>14} {"engine/ticker":>14} '
          f'{"run":>8} {"peak memory":>12}', flush=True)
    done, stopped = [], None
    for k in range(args.lo, args.hi + 1):
        n = 2 ** k
        need, avail = estimate_mb(done, n), available_mb()
        if avail is not None and need > LIMIT_SHARE * avail and not args.allow_high_memory:
            stopped = (f'WARNING: {n:,} tickers would use about {need / 1024:.1f} GB, more than 75% '
                       f'of the {avail / 1024:.1f} GB available now. Stopped before it. Close other '
                       'programs and run again, or pass --allow-high-memory to run it anyway '
                       f'(add --from {k} to skip the points already run).')
            break
        p = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--point', str(k)],
                           capture_output=True, text=True)
        line = next((l for l in reversed(p.stdout.splitlines()) if l.startswith('{')), None)
        if p.returncode or line is None:
            print(p.stdout[-2000:] + p.stderr[-4000:], file=sys.stderr)
            stopped = f'The {n:,}-ticker point failed (exit code {p.returncode}); see above.'
            break
        r = json.loads(line)
        if 'evaluation_limit' in r:
            stopped = ('Evaluation Mode runs one ticker and at most 500 bars, and this curve '
                       'puts up to 262,144 orders on as many tickers in one bar, so it needs the '
                       '14-day trial (start it in the app) or a Reamer Research licence ($20 a month: https://reamerlabs.com/pricing, or Get Licence in '
                       f'the app). The engine said: {r["evaluation_limit"]}')
            break
        if 'order_limit' in r:
            stopped = (f'Reamer Research {release} takes fewer orders in one bar than {n:,} ('
                       f'{r["order_limit"]}). Releases since the limit was raised take 262,144; '
                       'update Reamer Research (uv tool upgrade reamer-research) to run the rest.')
            break
        done.append(r)
        print(f'{n:>8,} {r["orders_in_one_bar"]:>11,} {r["rebalance_bar_s"]:>12.3f} s '
              f'{r["engine_us_per_name"]:>11.2f} us {r["run_s"]:>6.1f} s '
              f'{r["peak_rss_mb"]:>9,} MB', flush=True)
    if done:
        RESULTS.parent.mkdir(exist_ok=True)
        runs = json.loads(RESULTS.read_text()) if RESULTS.exists() else []
        runs.append(dict(release=release, run_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                         machine=mach, bars_per_ticker=BARS, rebalance_every=EVERY, points=done))
        RESULTS.write_text(json.dumps(runs, indent=1) + '\n')
        print('numbers:', RESULTS)
        if len(done) > 1:
            plot(done, release, mach)
    if stopped:
        print(stopped)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
