"""Reconciling a live broker's records with the venue, on its own thread.

The stream (or event feed) is the fast path; this is the safety net, after
Reamer Server's reference connector, which snapshots positions every 5 s:
the broker's step(full) fetches the venue's orders and positions and push()es
what changed into live_core, every few seconds and in full on each reconnect.

A position that disagrees with the session's base plus its fills twice
running is logged as "position drift <sym> venue=<x> ledger=<y>" and kept in
core.drift until it agrees again. Nothing trades to fix it: a fill from
another app or a manual trade is the user's to decide.
"""

from live_core import RECONCILE_S, _start, expire_unknown, flush, guard, position
from live_link import READY


def link_changed(core, state):
    """A broker's link moved: READY asks for a full reconcile."""
    core.state = state
    if state == READY:
        core.resync.set()
    if core.on_link is not None:
        guard(f'{core.venue} on_link', core.on_link, state)


def start_reconcile(core, step, every=RECONCILE_S):
    """step(full) fetches the venue's state and push()es it; it runs every
    `every` seconds, and at once in full after link_changed(core, READY)."""
    _start(core, _reconcile_loop, 'reconcile', step, every)


def _reconcile_loop(core, step, every):
    while not core.stop.is_set():
        full = core.resync.wait(every)
        if core.stop.is_set():
            return
        core.resync.clear()
        guard(f'{core.venue} reconcile', step, full)
        with core.lock:
            expire_unknown(core)
        flush(core)


def set_base(core, positions):
    """The account's positions when this session starts, after the first full
    reconcile: drift is measured against them plus this session's fills."""
    with core.lock:
        core.base, core.session_pos = dict(positions), {}


def check_positions(core, venue, tol=0.0, floors=None):
    """venue {instrument: signed qty}. Two mismatches in a row set drift.
    tol is relative; floors {instrument: qty} an absolute allowance (a fee
    the venue takes in the coin bought)."""
    with core.lock:
        busy = {r['instrument'] for r in core.orders.values() if r['status'] == 'unknown'}
        for sym in set(venue) | set(core.base) | set(core.session_pos):
            if sym in busy:
                continue
            want, have = position(core, sym), float(venue.get(sym, 0.0))
            if abs(have - want) <= max(1e-9, tol * abs(want), (floors or {}).get(sym, 0.0)):
                core.drift_seen.pop(sym, None)
                if core.drift.pop(sym, None) is not None:
                    print(f'{core.venue}: position {sym} agrees again', flush=True)
                continue
            core.drift_seen[sym] = core.drift_seen.get(sym, 0) + 1
            if core.drift_seen[sym] >= 2 and core.drift.get(sym) != (have, want):
                core.drift[sym] = (have, want)
                print(f'{core.venue}: position drift {sym} venue={have:g} ledger={want:g}',
                      flush=True)
