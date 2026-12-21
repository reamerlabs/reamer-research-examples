"""One UTC day of trades from Alpaca's Market Data API, for rr.ActivityBars.

Standard library and numpy only. Stock trades need an Alpaca API key pair (a
free paper account has one), passed as arguments or set in ALPACA_API_KEY_ID
and ALPACA_API_SECRET_KEY. Crypto trades need no key.

    from fetchers.alpaca_trades import fetch_alpaca_crypto_trades, first_crypto_day
    first_crypto_day('BTC/USD')                  # '2021-01-01'
    day = fetch_alpaca_crypto_trades('BTC/USD', '2026-12-14')
    bars, flow = rr.ActivityBars('volume', 5).push(day['ts'], day['price'],
                                                   day['size'], day['side'])

Returns the arrays described in fetchers/trades.py. How far back:
- crypto: from 2021-01-01 for the oldest pairs; first_crypto_day() asks
  Alpaca for a pair's first trade, and a day before it raises OutOfRange.
- stocks: from 2016 at the earliest, by Alpaca's own account; first_stock_day()
  asks for a symbol's first trade on a feed.

Sides: crypto trades carry the taker's side (tks B or S). Stock trades carry
none, so side is 0 and ActivityBars estimates it (side_source 'estimated').
Stock trades Alpaca marks canceled or incorrect (field u) are left out.
The free plan's stock feed is 'iex' (one exchange); 'sip' is the whole
consolidated tape and needs a paid plan. A stock trade id is unique only on
its exchange, so it is kept as '<exchange>:<id>'.

Rate limits (HTTP 429) are waited out, using Alpaca's Retry-After or
X-RateLimit-Reset header, and asked again.
"""

import calendar
import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from fetchers.trades import (NS, Day, OutOfRange, Span, Stopped, TradesError, iso,
                             wait_seconds)

STOCK_TRADES_URL = 'https://data.alpaca.markets/v2/stocks/trades'
CRYPTO_TRADES_URL = 'https://data.alpaca.markets/v1beta3/crypto/{loc}/trades'
FEEDS = ('iex', 'sip')
LOCS = ('us', 'us-1', 'eu-1')
PAGE = 10_000            # Alpaca's largest page
RETRIES = 8
_SIDES = {'B': 1, 'S': -1}
_DROPPED = ('canceled', 'incorrect')


def _keys(api_key_id, api_secret_key, required):
    key_id = api_key_id or os.environ.get('ALPACA_API_KEY_ID')
    secret = api_secret_key or os.environ.get('ALPACA_API_SECRET_KEY')
    if key_id and secret:
        return {'APCA-API-KEY-ID': key_id, 'APCA-API-SECRET-KEY': secret}
    if required:
        raise TradesError('Stock trades need an Alpaca API key pair: pass api_key_id= and '
                          'api_secret_key=, or set ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY')
    return {}


def get_json(url, params, headers, sleep=time.sleep, opener=urllib.request.urlopen,
             retries=RETRIES):
    """GET one page. Waits out rate limits (429), server errors and dropped
    connections, up to retries attempts."""
    full = url + '?' + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(full, headers=dict(headers, Accept='application/json'))
        try:
            with opener(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code == 403:
                raise TradesError('Alpaca refused this (HTTP 403): the data plan of this key '
                                  "does not include it, such as the 'sip' feed on the free "
                                  "plan. Use feed 'iex'.") from None
            if e.code == 401:
                raise TradesError('Alpaca did not accept the API key (HTTP 401)') from None
            if e.code != 429 and e.code < 500:
                body = e.read().decode('utf-8', 'replace')[:300]
                raise TradesError(f'Alpaca returned HTTP {e.code}: {body}') from None
            last = f'HTTP {e.code}'
            wait = wait_seconds(attempt, e.headers.get('Retry-After'),
                                e.headers.get('X-RateLimit-Reset'))
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            last = f'{type(e).__name__}: {e}'
            wait = wait_seconds(attempt)
        if attempt + 1 < retries:
            sleep(wait)
    raise TradesError(f'Alpaca did not answer after {retries} attempts ({last})')


_day_starts = {}


def epoch_ns(stamp):
    """RFC 3339 in UTC ('2026-12-14T00:01:40.256927505Z') -> epoch ns."""
    if len(stamp) < 20 or stamp[-1] != 'Z' or stamp[10] != 'T':
        raise TradesError(f'unexpected time from Alpaca: {stamp!r}')
    date = stamp[:10]
    base = _day_starts.get(date)
    if base is None:
        base = _day_starts[date] = calendar.timegm(time.strptime(date, '%Y-%m-%d'))
    seconds = base + int(stamp[11:13]) * 3600 + int(stamp[14:16]) * 60 + int(stamp[17:19])
    frac = stamp[20:-1] if stamp[19] == '.' else ''
    return seconds * NS + int((frac + '000000000')[:9])


def _pages(url, symbol, params, headers, stop, sleep, opener):
    params = dict(params, symbols=symbol, limit=PAGE, sort='asc')
    while True:
        if stop():
            raise Stopped(f'stopped while downloading {symbol}')
        data = get_json(url, params, headers, sleep, opener)
        yield (data.get('trades') or {}).get(symbol) or []
        token = data.get('next_page_token')
        if not token:
            return
        params['page_token'] = token


def _first_day(url, symbol, params, headers, sleep, opener):
    data = get_json(url, dict(params, symbols=symbol, start='2015-01-01T00:00:00Z', limit=1,
                              sort='asc'), headers, sleep, opener)
    rows = (data.get('trades') or {}).get(symbol) or []
    return rows[0]['t'][:10] if rows else None


def _fetch(url, symbol, got, params, headers, crypto, stop, progress, sleep, opener):
    params = dict(params, start=iso(got.start), end=iso(got.end + NS - 1))
    for rows in _pages(url, symbol, params, headers, stop, sleep, opener):
        for r in rows:
            if crypto:
                got.add(epoch_ns(r['t']), float(r['p']), float(r['s']),
                        _SIDES.get(r.get('tks'), 0), r.get('i'))
            elif r.get('u') not in _DROPPED:
                tid = r.get('i')
                got.add(epoch_ns(r['t']), float(r['p']), float(r['s']), 0,
                        None if tid is None else f'{r.get("x", "")}:{tid}')
        progress(len(got))
    out = got.arrays()
    out['duplicates'] = got.duplicates
    return out


def first_crypto_day(symbol, loc='us', sleep=time.sleep, opener=urllib.request.urlopen):
    """The day of the first trade Alpaca keeps for a pair, or None."""
    return _first_day(CRYPTO_TRADES_URL.format(loc=_loc(loc)), symbol, {}, {}, sleep, opener)


def first_stock_day(symbol, feed='iex', api_key_id=None, api_secret_key=None,
                    sleep=time.sleep, opener=urllib.request.urlopen):
    """The day of the first trade Alpaca keeps for a symbol on a feed, or None."""
    return _first_day(STOCK_TRADES_URL, symbol, {'feed': _feed(feed)},
                      _keys(api_key_id, api_secret_key, True), sleep, opener)


def _loc(loc):
    if loc not in LOCS:
        raise TradesError(f'loc must be one of {", ".join(LOCS)}')
    return loc


def _feed(feed):
    if feed not in FEEDS:
        raise TradesError(f'feed must be one of {", ".join(FEEDS)}')
    return feed


def fetch_alpaca_crypto_trades(symbol, day, loc='us', api_key_id=None, api_secret_key=None,
                               stop=lambda: False, progress=lambda trades: None,
                               first_day=None, sleep=time.sleep,
                               opener=urllib.request.urlopen):
    """One UTC day of a crypto pair's trades, e.g. symbol 'BTC/USD'. No key is
    needed; a key pair, if given, raises Alpaca's rate limit.

    first_day: the pair's first day if already known (first_crypto_day());
    a day before it raises OutOfRange. progress gets the trades so far.
    """
    _check(symbol, day, first_day, 'Alpaca crypto')
    return _fetch(CRYPTO_TRADES_URL.format(loc=_loc(loc)), symbol, Day(day), {},
                  _keys(api_key_id, api_secret_key, False), True, stop, progress, sleep, opener)


def fetch_alpaca_stock_trades(symbol, day, feed='iex', api_key_id=None, api_secret_key=None,
                              stop=lambda: False, progress=lambda trades: None,
                              first_day=None, sleep=time.sleep,
                              opener=urllib.request.urlopen):
    """One UTC day of a stock's trades. feed 'iex' (free plan) or 'sip'."""
    _check(symbol, day, first_day, f'Alpaca ({feed} feed)')
    return _fetch(STOCK_TRADES_URL, symbol, Day(day), {'feed': _feed(feed)},
                  _keys(api_key_id, api_secret_key, True), False, stop, progress, sleep, opener)


def fetch_alpaca_crypto_range(symbol, start_ns, end_ns, loc='us', api_key_id=None,
                              api_secret_key=None, stop=lambda: False, sleep=time.sleep,
                              opener=urllib.request.urlopen):
    """A pair's trades from start_ns to end_ns (epoch ns, end excluded), as the
    live feed polls them. No range check: the caller knows the pair trades."""
    return _fetch(CRYPTO_TRADES_URL.format(loc=_loc(loc)), symbol, Span(start_ns, end_ns), {},
                  _keys(api_key_id, api_secret_key, False), True, stop, lambda n: None,
                  sleep, opener)


def fetch_alpaca_stock_range(symbol, start_ns, end_ns, feed='iex', api_key_id=None,
                             api_secret_key=None, stop=lambda: False, sleep=time.sleep,
                             opener=urllib.request.urlopen):
    """A stock's trades from start_ns to end_ns, as fetch_alpaca_crypto_range."""
    return _fetch(STOCK_TRADES_URL, symbol, Span(start_ns, end_ns), {'feed': _feed(feed)},
                  _keys(api_key_id, api_secret_key, True), False, stop, lambda n: None,
                  sleep, opener)


def _check(symbol, day, first_day, venue):
    if first_day is not None and day < first_day:
        raise OutOfRange(f'{venue} keeps {symbol} trades from {first_day}; {day} is earlier')
