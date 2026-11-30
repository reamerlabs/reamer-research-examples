"""Interactive Brokers names: instruments to contracts, relay orders to IB
orders, IB order states to live_core updates.

m is the ib_async module (or a test stub with the same names): Stock, Forex,
Future, Crypto, MarketOrder, LimitOrder, StopOrder.

Instruments:
    AAPL              a stock, SMART routed, in USD (AAPL:EUR for another currency)
    EUR.USD           a currency pair (IDEALPRO)
    ES:202612:CME     a future: symbol, contract month, exchange
    BTC/USD           crypto at PAXOS
"""
import datetime

from relay_codec import BUY, LIMIT, STOP

TIF = {1: 'GTC', 2: 'IOC', 3: 'GTD'}
# PendingSubmit, ApiPending and PendingCancel change nothing: an order is
# 'unknown' until IB has it, and rejected if IB never does.
STATUS = {'PreSubmitted': 'new', 'Submitted': 'new', 'Filled': 'filled',
          'Cancelled': 'cancelled', 'ApiCancelled': 'cancelled', 'Inactive': 'rejected'}
LINK_LOST = (1100, 2110)          # TWS lost IB's servers
LINK_BACK = (1101, 1102)          # ... and has them again
INFO = (165, 202, 399, 2100, 2103, 2104, 2105, 2106, 2107, 2108, 2119, 2157, 2158, 10167, 10197)


def contract(m, instrument):
    """The unqualified ib_async contract for an instrument string."""
    s = instrument.strip()
    if '/' in s:
        base, quote = s.split('/', 1)
        return m.Crypto(base, 'PAXOS', quote)
    if s.count(':') == 2:
        sym, month, exchange = s.split(':')
        return m.Future(sym, month, exchange)
    if '.' in s and len(s) == 7:
        return m.Forex(s.replace('.', ''))
    if ':' in s:
        sym, cur = s.split(':', 1)
        return m.Stock(sym, 'SMART', cur)
    return m.Stock(s, 'SMART', 'USD')


def gtd(expire_time):
    """The relay's ISO UTC time as IB's goodTillDate."""
    t = datetime.datetime.fromisoformat(expire_time.replace('Z', '+00:00'))
    if t.tzinfo is None:
        t = t.replace(tzinfo=datetime.timezone.utc)
    return t.astimezone(datetime.timezone.utc).strftime('%Y%m%d-%H:%M:%S')


def action(side):
    return 'BUY' if side == BUY else 'SELL'


def make_order(m, side, order_type, qty, limit=0.0, stop=0.0, tif=1, expire_time=''):
    if order_type == LIMIT:
        o = m.LimitOrder(action(side), qty, limit)
    elif order_type == STOP:
        o = m.StopOrder(action(side), qty, stop)
    else:
        o = m.MarketOrder(action(side), qty)
    o.tif = TIF.get(tif, 'GTC')
    if o.tif == 'GTD':
        o.goodTillDate = gtd(expire_time)
    return o


def exit_order(m, side, level, qty, price):
    """A take profit (limit) or stop loss (stop), good till cancelled."""
    o = m.LimitOrder(action(side), qty, price) if level == 'tp' else m.StopOrder(action(side), qty,
                                                                                 price)
    o.tif = 'GTC'
    return o


def to_update(trade, reason=''):
    """An ib_async Trade as an update of the record its orderRef names."""
    st = trade.orderStatus
    status = STATUS.get(st.status)
    filled = float(st.filled or 0)
    if status == 'new' and filled > 0:
        status = 'partial'
    u = {'cid': trade.order.orderRef, 'cum': filled,
         'avg': float(st.avgFillPrice or 0) if filled > 0 else 0.0,
         'last_px': float(getattr(st, 'lastFillPrice', 0) or 0)}
    if status:
        u['status'] = status
    if trade.order.orderId:
        u['venue_id'] = str(trade.order.orderId)
    if status in ('rejected', 'cancelled') and reason:
        u['reason'] = reason
    return u


def exec_update(cid, execs):
    """execs {execId: (shares, price)} of one order as its cumulative fill."""
    cum = sum(q for q, _ in execs.values())
    avg = sum(q * p for q, p in execs.values()) / cum if cum else 0.0
    return {'cid': cid, 'cum': cum, 'avg': avg}
