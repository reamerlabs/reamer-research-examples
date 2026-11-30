"""Pre-trade limits, and the rule that real money needs them.

Reamer Research has no risk gate in front of the venue the way Reamer Server
has, so a live broker checks each new order here before any venue call:

  symbols          allowed instruments (a set, or "AAPL,MSFT")
  max_qty          largest order quantity
  max_notional     largest quantity x price of one order
  max_open_orders  most entry orders working at once (default 50)
  max_position     largest absolute position per instrument after the order

From a dict, or REAMER_LIVE_SYMBOLS, REAMER_LIVE_MAX_QTY and so on; the dict
wins. Exits and closes are never blocked, since they only reduce.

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
                  'max_open_orders': 50, 'max_position': None}


def _number(v):
    return float(v) if v not in (None, '') else None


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
    for key in ('max_qty', 'max_notional', 'max_open_orders', 'max_position'):
        out[key] = _number(out[key])
    return out


def check_limits(core, o):
    """'' when the order may go, or why not. Exits and closes only reduce."""
    lim, sym, qty = core.limits, o['instrument'], float(o['quantity'])
    if lim['symbols'] and sym not in lim['symbols']:
        return f'{sym} is not in the allowed symbols'
    if o.get('is_close') or is_exit(o['intent_id']):
        return ''
    if lim['max_qty'] and qty > lim['max_qty']:
        return f'quantity {qty:g} is over max_qty {lim["max_qty"]:g}'
    if lim['max_notional']:
        ref = o.get('limit_price') or o.get('stop_price') or core.last_px.get(sym)
        if not ref:
            return f'no price for {sym} yet for the max_notional check: mark a bar first'
        if qty * ref > lim['max_notional']:
            return f'notional {qty * ref:g} is over max_notional {lim["max_notional"]:g}'
    if lim['max_open_orders']:
        open_entries = [r for r in live_orders(core) if not is_exit(r['intent'])]
        if len(open_entries) >= lim['max_open_orders']:
            return f'{len(open_entries)} orders open, max_open_orders {lim["max_open_orders"]:g}'
    if lim['max_position']:
        after = position(core, sym) + (qty if o['side'] == BUY else -qty)
        if abs(after) > lim['max_position']:
            return f'position {after:g} would be over max_position {lim["max_position"]:g}'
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
