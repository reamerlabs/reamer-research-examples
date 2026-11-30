"""What one ccxt exchange can do, and its records as live_core updates.

ccxt_broker asks this file, not the exchange, what to send: caps() reads
exchange.has and the market once per symbol into a passive Caps record.
Errors are classed by the names in their class's MRO, so this works with
any ccxt version, and with test stubs that never import ccxt.
"""
import hashlib

TRANSIENT = ('RequestTimeout', 'NetworkError', 'DDoSProtection', 'ExchangeNotAvailable',
             'RateLimitExceeded', 'OnMaintenance')
FATAL = ('AuthenticationError', 'PermissionDenied', 'AccountSuspended')
ENDED = ('closed', 'canceled', 'cancelled', 'expired', 'rejected')
STATUS = {'open': 'new', 'closed': 'filled', 'canceled': 'cancelled', 'cancelled': 'cancelled',
          'expired': 'cancelled', 'rejected': 'rejected'}


class CcxtError(Exception):
    """An order the exchange refused, or could not take; its text goes to the relay."""


class Caps:
    """Passive: one symbol on one exchange."""

    def __init__(self):
        self.symbol = ''
        self.derivative = False     # swap or future: positions, reduceOnly
        self.stop = False           # stop (trigger) orders
        self.native_exits = False   # exits rest at the venue (else mark() fires them)
        self.fetch_order = False
        self.watch = False
        self.min_amount = 0.0
        self.min_cost = 0.0
        self.base = ''
        self.contract_size = 1.0    # base units per order unit (contracts)
        self.taker = 0.0


def names(e):
    return [k.__name__ for k in type(e).__mro__]


def classify(e):
    """live_core.place()'s question, for a ccxt exception."""
    n = names(e)
    if 'DuplicateOrderId' in n:
        return 'duplicate'
    if any(x in n for x in TRANSIENT):
        return 'transient'
    if any(x in n for x in FATAL):
        return 'fatal'
    return 'reject'


def is_transient(e):
    return classify(e) == 'transient'


def caps(exchange, symbol):
    m = exchange.market(symbol)
    has = exchange.has or {}
    c = Caps()
    c.symbol = symbol
    c.derivative = bool(m.get('swap') or m.get('future') or m.get('contract'))
    c.stop = bool(has.get('createStopOrder') or has.get('createTriggerOrder')
                  or has.get('createStopMarketOrder'))
    c.native_exits = c.derivative and c.stop
    c.fetch_order = bool(has.get('fetchOrder'))
    c.watch = bool(has.get('watchOrders'))
    lim = m.get('limits') or {}
    c.min_amount = float((lim.get('amount') or {}).get('min') or 0)
    c.min_cost = float((lim.get('cost') or {}).get('min') or 0)
    c.base = m.get('base') or symbol.split('/')[0]
    c.taker = float(m.get('taker') or 0)
    if c.derivative:
        c.contract_size = float(m.get('contractSize') or 1)
    return c


def short_account(exchange_id, api_key):
    """An account id to type for live mode, without showing the key."""
    return f'{exchange_id}-{hashlib.sha1((api_key or "").encode()).hexdigest()[:8]}'


def to_update(x, cid=None):
    st = STATUS.get(x.get('status'), 'new')
    filled = float(x.get('filled') or 0)
    if st == 'new' and filled > 0:
        st = 'partial'
    avg = float(x.get('average') or 0) or float(x.get('price') or 0)
    return {'venue_id': str(x['id']), 'cid': cid or x.get('clientOrderId'), 'status': st,
            'cum': filled, 'avg': avg if filled > 0 else 0.0,
            'reason': x.get('status', '') if x.get('status') in ('expired', 'rejected') else ''}


def amount(exchange, symbol, qty):
    return float(exchange.amount_to_precision(symbol, qty))


def px(exchange, symbol, p):
    return float(exchange.price_to_precision(symbol, p))


def check_size(c, qty, ref):
    """'' or why the venue would refuse this size."""
    if qty <= 0:
        return f'{c.symbol}: quantity rounds to 0 at the venue precision'
    if c.min_amount and qty < c.min_amount:
        return f'{c.symbol}: quantity {qty:g} is under the venue minimum {c.min_amount:g}'
    if c.min_cost and ref and qty * ref * c.contract_size < c.min_cost:
        return (f'{c.symbol}: order value {qty * ref * c.contract_size:g} is under the venue '
                f'minimum {c.min_cost:g}')
    return ''


def positions(exchange, symbols, derivative):
    """{symbol: signed qty} for symbols in order units: contracts for
    derivatives, the base coin's total balance for spot."""
    out = {}
    if derivative:
        for p in exchange.fetch_positions(list(symbols)) or []:
            q = float(p.get('contracts') or 0)
            out[p['symbol']] = -q if p.get('side') == 'short' else q
        return out
    bal = exchange.fetch_balance() or {}
    total = bal.get('total') or {}
    for sym in symbols:
        out[sym] = float(total.get(sym.split('/')[0]) or 0)
    return out
