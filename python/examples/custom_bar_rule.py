#!/usr/bin/env python3
"""Bars by your own rule: an imbalance bar whose threshold adapts.

    python3 examples/custom_bar_rule.py

rr.ActivityBars(rule=...) builds bars from trades the way the built-in kinds
do, but a rule of your own says when a bar is full. The builder keeps the
timestamps, prices, volume and order flow, so the bars run in backtest() like
any others, and data.flow() reads each bar's buy and sell volume.

This rule closes a bar when buying minus selling reaches a threshold, and moves
the threshold towards the imbalance the last bars reached, so bars keep a
similar size as activity changes. The trades are synthetic (the same ones as
examples/order_flow_bars.py): the result shows how the pieces fit together,
not how the strategy would do on a market.
"""
import tempfile
from pathlib import Path

import numpy as np

import reamer_research as rr
from order_flow_bars import on_bar, synthetic_trades


class AdaptiveImbalance:
    """Full when |buy volume - sell volume| reaches a threshold that follows
    the recent bars' peak imbalance."""

    def __init__(self, start=300.0, weight=0.1, low=100.0, high=3000.0):
        self.threshold, self.weight = start, weight
        self.low, self.high = low, high
        self.peak = None

    def start(self):                         # a new bar opens
        if self.peak is not None:            # learn from the bar that just closed
            self.threshold += self.weight * (self.peak - self.threshold)
            self.threshold = min(max(self.threshold, self.low), self.high)
        self.total, self.peak = 0.0, 0.0

    def trade(self, ts, price, size, side):  # True when the bar is full
        self.total += side * size
        self.peak = max(self.peak, abs(self.total))
        return abs(self.total) >= self.threshold


if __name__ == '__main__':
    rule = AdaptiveImbalance()
    builder = rr.ActivityBars(rule=rule)
    parts = [builder.push(*chunk) for chunk in synthetic_trades()]
    bars = np.concatenate([b for b, _ in parts])
    flow = np.concatenate([f for _, f in parts])
    print(f'{len(bars)} bars from {builder.stats["trades"]} trades; '
          f'threshold now {rule.threshold:.0f} shares')

    with tempfile.TemporaryDirectory() as d:
        sidecar = rr.write_flow(Path(d) / 'DEMO.flow.exo.bin', bars, flow)
        result = rr.backtest(on_bar, {'DEMO': bars}, exogenous={'DEMO': sidecar}, spread=0.01)
    print(result)
