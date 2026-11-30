"""Pre-trade limits, and the rule that real money needs them.

Reamer Research has no risk gate in front of the venue the way Reamer Server
has, so a live broker checks each new order here before any venue call:

  symbols          allowed instruments (a set, or "AAPL,MSFT")
  max_qty          largest order quantity
  max_notional     largest quantity x price of one order
  max_open_orders  most entry orders working at once (default 50)
  max_position     largest absolute position per instrument after the order
  per_symbol       {symbol: {limit: value}}: max_qty, max_notional and
                   max_position for that symbol in place of the ones above,
                   and max_open_orders as its own cap besides the account's

From a dict, or REAMER_LIVE_SYMBOLS, REAMER_LIVE_MAX_QTY and so on; the dict
wins. per_symbol comes from the dict only. A limit of 0 blocks every entry it
covers; an unset one does not apply. Exits and closes are never blocked, since
they only reduce.

require_live() is the real-money switch: a venue's live mode needs
confirm_live equal to the account id the venue reports, and max_notional and
max_position set. No variable or file turns live on by itself.
"""
import os

from live_core import live_orders, position
from relay_codec import BUY, is_exit

LIMIT_ENV = {'symbols': 'REAMER_LIVE_SYMBOLS', 'max_qty': 'REAMER_LIVE_MAX_QTY',
             'max_notional': 'REAMER_LIVE_MAX_NOTIONAL',
             'max_open_orders': 'REAMER_LIVE_MAX_OPEN_ORDERS',
             'max_position': 'REAMER_LIVE_MAX_POSITION'}
DEFAULT_LIMITS = {'symbols': None, 'max_qty': None, 'max_notional': None,
                  'max_open_orders': 50, 'max_position': None, 'per_symbol': None}
SYMBOL_KEYS = ('max_qty', 'max_notional', 'max_open_orders', 'max_position')


def _number(v, name='limit'):
    if v in (None, ''):
        return None
    n = float(v)
    if not n >= 0:
        raise ValueError(f'{name} must be 0 or more, got {v!r}')
    return n


def _per_symbol(cfg, allowed):
    """{symbol: {limit: number}}, refusing a key or symbol that would be ignored."""
    out = {}
    for sym, lims in (cfg or {}).items():
        if not isinstance(lims, dict):
            raise ValueError(f'per_symbol {sym} needs a dict of limits')
        unknown = set(lims) - set(SYMBOL_KEYS)
        if unknown:
            raise ValueError(f'per_symbol {sym}: unknown limit {", ".join(sorted(unknown))}; '
                             f'use {", ".join(SYMBOL_KEYS)}')
        if allowed and sym not in allowed:
            raise ValueError(f'per_symbol {sym} is not in the allowed symbols')
        got = {k: _number(v, f'{sym} {k}') for k, v in lims.items()}
        out[str(sym)] = {k: v for k, v in got.items() if v is not None}
    return {s: v for s, v in out.items() if v} or None


def for_symbol(lim, sym):
    """The max_qty, max_notional and max_position that apply to sym, and
    its own max_open_orders (None when it has none)."""
    own = (lim.get('per_symbol') or {}).get(sym, {})
    out = {k: own.get(k, lim.get(k)) for k in ('max_qty', 'max_notional', 'max_position')}
    out['max_open_orders'] = own.get('max_open_orders')
    return out


def make_limits(cfg=None, env=None):
    """DEFAULT_LIMITS, then REAMER_LIVE_* variables, then cfg's keys."""
    env = os.environ if env is None else env
    out = dict(DEFAULT_LIMITS)
    for key, name in LIMIT_ENV.items():
        if env.get(name):
            out[key] = env[name]
    out.update({k: v for k, v in (cfg or {}).items() if k in DEFAULT_LIMITS})
    sym = out['symbols']
    out['symbols'] = set(sym.split(',') if isinstance(sym, str) else sym) if sym else None
    for key in SYMBOL_KEYS:
        out[key] = _number(out[key], key)
    out['per_symbol'] = _per_symbol(out['per_symbol'], out['symbols'])
    return out


def check_limits(core, o):
    """'' when the order may go, or why not. Exits and closes only reduce."""
    lim, sym, qty = core.limits, o['instrument'], float(o['quantity'])
    if lim['symbols'] and sym not in lim['symbols']:
        return f'{sym} is not in the allowed symbols'
    if o.get('is_close') or is_exit(o['intent_id']):
        return ''
    ref = o.get('limit_price') or o.get('stop_price') or core.last_px.get(sym)
    entries = [r for r in live_orders(core) if not is_exit(r['intent'])]
    after = position(core, sym) + (qty if o['side'] == BUY else -qty)
    return breach(lim, sym, qty, ref, len(entries),
                  sum(1 for r in entries if r['instrument'] == sym), after)


def breach(lim, sym, qty, ref, open_all, open_sym, after):
    """Why an entry of qty at price ref breaks a limit ('' if none), given
    the entries working now (all, and sym's) and sym's position after it."""
    own = for_symbol(lim, sym)
    tag = f' for {sym}' if sym in (lim.get('per_symbol') or {}) else ''
    if own['max_qty'] is not None and qty > own['max_qty']:
        return f'quantity {qty:g} is over max_qty{tag} {own["max_qty"]:g}'
    if own['max_notional'] is not None:
        if not ref:
            return f'no price for {sym} yet for the max_notional check: mark a bar first'
        if qty * ref > own['max_notional']:
            return f'notional {qty * ref:g} is over max_notional{tag} {own["max_notional"]:g}'
    if lim['max_open_orders'] is not None and open_all >= lim['max_open_orders']:
        return f'{open_all} orders open, max_open_orders {lim["max_open_orders"]:g}'
    if own['max_open_orders'] is not None and open_sym >= own['max_open_orders']:
        return f'{open_sym} {sym} orders open, max_open_orders for {sym} {own["max_open_orders"]:g}'
    if own['max_position'] is not None and abs(after) > own['max_position']:
        return f'position {after:g} would be over max_position{tag} {own["max_position"]:g}'
    return ''


def require_live(mode, confirm_live, account_id, limits, paper_modes=('paper',)):
    """Raise unless mode is a paper mode, or 'live' with confirm_live equal
    to the venue's account id and max_notional and max_position set."""
    if mode in paper_modes:
        return False
    if mode != 'live':
        raise ValueError(f'mode must be one of {", ".join(paper_modes + ("live",))}')
    if not confirm_live or str(confirm_live) != str(account_id):
        raise ValueError(f'Real-money trading needs confirm_live= set to the account id the '
                         f'venue reports ({account_id})')
    if not limits.get('max_notional') or not limits.get('max_position'):
        raise ValueError('Real-money trading needs max_notional and max_position limits')
    return True
