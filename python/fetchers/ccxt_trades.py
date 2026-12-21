"""One UTC day of trades from a crypto exchange through ccxt, for
rr.ActivityBars. Needs the ccxt package (pip install 'reamer-py[ccxt]').
Public trades need no key.

    from fetchers.ccxt_trades import exchange, fetch_ccxt_trades
    ex = exchange('kraken')
    day = fetch_ccxt_trades(ex, 'BTC/USD', '2026-12-14')

Returns the arrays described in fetchers/trades.py, with side the taker's
side as the exchange reports it.

Paging asks for trades from a time (ccxt's since) and moves that time to the
last trade of each page, so the next page starts in the same millisecond and
trade ids drop the repeats. A millisecond that fills a whole page cannot be
read past by time, so the rest of it may be missing; skipped_ms counts such
milliseconds (with 1000-trade pages, almost always 0).

How far back depends on the exchange:
- kraken: its whole history, paged by time.
- binance and its family: its whole history of aggregate trades (one per
  taker order and price), asked for one hour at a time.
- many others return only their most recent trades whatever time is asked
  for. The first page of a day is therefore checked: when its trades come
  after the day, or asking from a week earlier gives the same first trade,
  the exchange does not reach that day and OutOfRange is raised before
  anything of the day is returned (one extra request a day).

Rate limits: ccxt spaces requests by the exchange's own limit; a rate-limit
or network error is waited out and asked again.
"""

import time

from fetchers.trades import Day, OutOfRange, Span, Stopped, TradesError, iso, wait_seconds

PAGE = 1000
RETRIES = 8
HOUR_MS = 3_600_000
_SIDES = {'buy': 1, 'sell': -1}


def exchange(name, **config):
    """A ccxt exchange for public data, e.g. exchange('kraken')."""
    try:
        import ccxt
    except ImportError:
        raise TradesError("ccxt is not installed: pip install 'reamer-py[ccxt]'") from None
    if name not in ccxt.exchanges:
        raise TradesError(f'ccxt has no exchange {name!r}')
    ex = getattr(ccxt, name)(dict({'enableRateLimit': True, 'timeout': 30_000}, **config))
    if not ex.has.get('fetchTrades'):
        raise TradesError(f'{name} gives no public trades through ccxt')
    return ex


def _hourly(ex):
    """Binance and its family answer a since with that hour's trades only."""
    return str(getattr(ex, 'id', '')).startswith('binance')


def _names(e):
    """ccxt's error classes by name, as ccxt_caps reads them: no import needed."""
    return {c.__name__ for c in type(e).__mro__}


def _page(ex, symbol, since, limit, sleep, retries):
    last = None
    for attempt in range(retries):
        try:
            return ex.fetch_trades(symbol, since, limit)
        except Exception as e:
            names = _names(e)
            if 'BadSymbol' in names:
                raise TradesError(f'{ex.id} has no symbol {symbol!r}') from None
            # RateLimitExceeded (HTTP 429), DDoSProtection and RequestTimeout
            # are NetworkErrors in ccxt.
            if 'NetworkError' not in names:
                if 'BaseError' in names:
                    raise TradesError(f'{ex.id}: {type(e).__name__}: {str(e)[:300]}') from None
                raise
            last = f'{type(e).__name__}: {str(e)[:200]}'
        if attempt + 1 < retries:
            sleep(max(wait_seconds(attempt), 2.0))
    raise TradesError(f'{ex.id} did not answer after {retries} attempts ({last})')


def _reaches(ex, symbol, day, page, start, limit, sleep, retries):
    """Raise OutOfRange unless the exchange answered for the day asked for.
    An exchange that ignores since gives its latest trades: asking again from
    a week earlier then gives the same first trade."""
    when = iso(page[0]['timestamp'] * 1_000_000)
    why = (f'{ex.id} does not reach {symbol} trades on {day}: asked for that day, it '
           f'returned trades from {when}. It keeps only its recent trades, or the pair '
           'did not trade then.')
    if page[0]['timestamp'] * 1_000_000 >= start * 1_000_000 + 86_400 * 1_000_000_000:
        raise OutOfRange(why)
    if _hourly(ex):
        return
    before = [t for t in _page(ex, symbol, start - 7 * 86_400_000, limit, sleep, retries)
              if t.get('timestamp') is not None]
    if before and (before[0].get('id'), before[0]['timestamp']) == \
            (page[0].get('id'), page[0]['timestamp']):
        raise OutOfRange(why)


def fetch_ccxt_trades(ex, symbol, day, limit=PAGE, stop=lambda: False,
                      progress=lambda trades: None, sleep=time.sleep, retries=RETRIES):
    """One UTC day of trades. ex is a ccxt exchange or its name."""
    if isinstance(ex, str):
        ex = exchange(ex)
    return _fetch(ex, symbol, Day(day), limit, stop, progress, sleep, retries, check=True)


def fetch_ccxt_range(ex, symbol, start_ns, end_ns, limit=PAGE, stop=lambda: False,
                     sleep=time.sleep, retries=RETRIES):
    """Trades from start_ns to end_ns (epoch ns, end excluded), as the live
    feed polls them. No range check."""
    if isinstance(ex, str):
        ex = exchange(ex)
    return _fetch(ex, symbol, Span(start_ns, end_ns), limit, stop, lambda n: None, sleep,
                  retries, check=False)


def _fetch(ex, symbol, got, limit, stop, progress, sleep, retries, check):
    start = got.start // 1_000_000                                  # ms
    end = -(-got.end // 1_000_000)
    hourly, cursor, first, skipped = _hourly(ex), start, check, 0
    while cursor < end:
        if stop():
            raise Stopped(f'stopped while downloading {symbol}')
        page = [t for t in _page(ex, symbol, cursor, limit, sleep, retries)
                if t.get('timestamp') is not None]
        if first and page:
            _reaches(ex, symbol, got.day, page, start, limit, sleep, retries)
        first = False
        for t in page:
            got.add(t['timestamp'] * 1_000_000, float(t['price']), float(t['amount']),
                    _SIDES.get(t.get('side'), 0), t.get('id'))
        progress(len(got))
        if not page:
            if not hourly:
                break
            cursor += HOUR_MS
            continue
        last = page[-1]['timestamp']
        if last >= end:
            break
        if hourly and len(page) < limit:
            cursor += HOUR_MS          # that hour is read through
        elif last > cursor:
            cursor = last              # the next page starts in last's millisecond
        elif len(page) < limit:
            break                      # nothing after cursor yet
        else:                          # a whole page in one millisecond
            cursor += 1
            skipped += 1
    out = got.arrays()
    out['duplicates'] = got.duplicates
    out['skipped_ms'] = skipped
    return out
