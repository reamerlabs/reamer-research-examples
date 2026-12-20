#!/usr/bin/env python3
"""Volume bars built from trades, and a rule that reads who was buying.

    python3 examples/order_flow_bars.py

rr.ActivityBars turns trades into bars of about 500 shares each and returns
the order flow inside every bar: buy and sell volume, and delta (buy minus
sell). rr.write_flow stores the flow beside the bars, and data.flow() reads it
in on_bar once the bar has closed.

The trades are synthetic, made so that buying and selling come in waves and
push the price. The result shows how the pieces fit together, not how the
rule would do on a market. For your own trades, replace synthetic_trades():
each chunk is four arrays, in time order, of any length.
"""
import tempfile
from pathlib import Path

import numpy as np

import reamer_research as rr


def synthetic_trades(chunks=18, n=5000, seed=1):
    """Yields (ts_ns, price, size, side) arrays; side is +1 buy, -1 sell."""
    rng = np.random.default_rng(seed)
    ts, price = 1_767_364_200 * 10**9, 100.0         # 2026-01-02 14:30 UTC
    for _ in range(chunks):
        buying = 0.5 + 0.15 * np.sin(np.arange(n) / 800 + rng.uniform(0, 6))
        side = np.where(rng.random(n) < buying, 1, -1)
        times = ts + np.cumsum(rng.integers(1, 400_000_000, n))
        prices = np.round(price + np.cumsum(0.0004 * side + rng.normal(0, 0.01, n)), 2)
        yield times, prices, rng.integers(1, 10, n), side
        ts, price = times[-1], prices[-1]


def on_bar(data):
    """Long while buyers lead by 20% of the sided volume, out when sellers do."""
    f = data.flow()
    if f is None:
        return None
    lead = f['delta'] / max(f['buy'] + f['sell'], 1)
    print(f'delta={f["delta"]:.0f} lead={lead:.2f}')   # plotted under the bars in the viewer
    if lead > 0.2 and data.position() == 0:
        return rr.buy_market(100)
    if lead < -0.2 and data.position() > 0:
        return rr.close_position()
    return None


if __name__ == '__main__':
    builder = rr.ActivityBars('volume', 500)
    parts = [builder.push(*chunk) for chunk in synthetic_trades()]
    bars = np.concatenate([b for b, _ in parts])
    flow = np.concatenate([f for _, f in parts])
    print(f'{len(bars)} bars from {builder.stats["trades"]} trades')

    with tempfile.TemporaryDirectory() as d:
        sidecar = rr.write_flow(Path(d) / 'DEMO.flow.exo.bin', bars, flow)
        result = rr.backtest(on_bar, {'DEMO': bars}, exogenous={'DEMO': sidecar}, spread=0.01,
                             open_viewer=True)
    print(result)
