"""Historical bars from a MetaTrader 5 terminal, ready for run_backtest().

Needs Windows, the MetaTrader5 package (pip install MetaTrader5, or
pip install "reamer-py[mt5]") and a MetaTrader 5 terminal that is running
and logged in to a broker account, demo or real. The bars are the broker's:
forex, metals, energies, indices and anything else its Market Watch lists,
under the broker's own symbol names (EURUSD, XAUUSD, often with a suffix
such as EURUSD.m). No key is stored anywhere: the terminal holds the login.

    from fetchers.mt5_bars import fetch_mt5
    bars = fetch_mt5(['EURUSD', 'XAUUSD'], 'M1', '2024-01-02', '2024-02-01')

Prices are the chart prices of the symbol, which for forex and CFDs are bid
prices. volume is the real volume where the broker reports one, and the
tick volume otherwise; tick_count is the tick volume.

Bar times. MetaTrader 5 stamps bars in the broker's server time, not UTC.
tz= says how to convert:

- 'auto' (default): read the offset from the last tick when the market is
  open; an offset of UTC+2 or UTC+3 that matches the New York close rule
  is taken as that rule, so history across a daylight-saving change is
  right. When the market is closed the New York close rule is assumed and
  a line says so.
- 'ny-close': server time is UTC+2, UTC+3 while New York is on summer time
  (most forex brokers: their daily bar starts at 17:00 New York).
- 'utc' or a number of hours, e.g. 2 or -5: a fixed offset.

The terminal serves only the history its 'Max. bars in chart' setting
allows (Tools > Options > Charts); fetch_mt5() asks a month at a time and
says when a symbol's bars start later than asked.
"""

import calendar
import datetime
import sys
import time

import numpy as np

from fetchers import BAR_DTYPE

TIMEFRAMES = {'M1': 'TIMEFRAME_M1', 'M5': 'TIMEFRAME_M5', 'M15': 'TIMEFRAME_M15',
              'M30': 'TIMEFRAME_M30', 'H1': 'TIMEFRAME_H1', 'H4': 'TIMEFRAME_H4',
              'D1': 'TIMEFRAME_D1'}
SECONDS = {'M1': 60, 'M5': 300, 'M15': 900, 'M30': 1800, 'H1': 3600, 'H4': 14400, 'D1': 86400}
CHUNK_S = 31 * 86400
NY_CLOSE = 'ny-close'


def load_mt5():
    """The MetaTrader5 module, with a clear error where it cannot run."""
    if sys.platform != 'win32':
        raise ImportError('MetaTrader 5 runs on Windows: its MetaTrader5 package talks to the '
                          'terminal on the same Windows machine')
    try:
        import MetaTrader5
    except ImportError:
        raise ImportError('MetaTrader5 is not installed: pip install "reamer-py[mt5]"') from None
    return MetaTrader5


def connect(mt5):
    """initialize() the terminal connection, or raise with the terminal's reason."""
    if not mt5.initialize():
        code, text = (mt5.last_error() or (0, ''))[:2]
        raise ConnectionError(f'MetaTrader 5 terminal not reachable ({code} {text}): start it '
                              'and log in to your broker account')
    info = mt5.terminal_info()
    if info is None or not info.connected:
        raise ConnectionError('the MetaTrader 5 terminal is not connected to its broker server')


# ---- server time ---------------------------------------------------------------
def _nth_sunday(year, month, n):
    first = datetime.date(year, month, 1)
    return first + datetime.timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def us_summer(ts):
    """True when New York is on summer time at UTC second ts (2007 rule)."""
    t = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    start = _nth_sunday(t.year, 3, 2)      # 2:00 local = 7:00 UTC
    end = _nth_sunday(t.year, 11, 1)       # 2:00 local = 6:00 UTC
    lo = calendar.timegm(start.timetuple()) + 7 * 3600
    hi = calendar.timegm(end.timetuple()) + 6 * 3600
    return lo <= ts < hi


def server_offset(rule, ts):
    """Seconds the server clock is ahead of UTC at UTC second ts."""
    if rule == NY_CLOSE:
        return 3 * 3600 if us_summer(ts) else 2 * 3600
    return int(round(float(rule) * 3600))


def to_utc(rule, server_ts):
    """A server-time second as a UTC second. In the hour the New York close
    clock repeats in autumn (Sunday morning, markets shut) the summer reading
    wins; in the hour it skips in spring the winter offset is used."""
    offsets = (3 * 3600, 2 * 3600) if rule == NY_CLOSE else (server_offset(rule, 0),)
    for off in offsets:
        if to_server(rule, server_ts - off) == server_ts:
            return server_ts - off
    return server_ts - offsets[-1]


def to_server(rule, utc_ts):
    return utc_ts + server_offset(rule, utc_ts)


def detect_rule(mt5, symbol, now=None, say=print):
    """'ny-close' or hours, from the last tick of symbol (see tz= above)."""
    now = time.time() if now is None else now
    tick = mt5.symbol_info_tick(symbol)
    if tick is not None and tick.time:
        ahead = tick.time - now
        half = round(ahead / 1800) * 1800
        if abs(ahead - half) <= 120 and abs(half) <= 14 * 3600:
            if half == server_offset(NY_CLOSE, now):
                return NY_CLOSE
            return half / 3600
    say('MetaTrader 5: market closed, assuming the broker server runs on New York close '
        "time (UTC+2, UTC+3 in US summer); pass tz= if it does not")
    return NY_CLOSE


def resolve_tz(mt5, tz, symbol, say=print):
    if tz in (None, 'auto'):
        return detect_rule(mt5, symbol, say=say)
    if tz == 'utc':
        return 0.0
    if tz == NY_CLOSE:
        return NY_CLOSE
    return float(tz)


# ---- bars ------------------------------------------------------------------------
def _day(d):
    if isinstance(d, (int, float)):
        return int(d)
    if isinstance(d, str):
        d = datetime.date.fromisoformat(d[:10])
    if isinstance(d, datetime.datetime):
        if d.tzinfo is None:
            d = d.replace(tzinfo=datetime.timezone.utc)
        return int(d.timestamp())
    return calendar.timegm(d.timetuple())


def rates_to_bars(rates, rule):
    """copy_rates_* rows (server time) as BAR_DTYPE (UTC), sorted, one per ts."""
    if rates is None or len(rates) == 0:
        return np.zeros(0, dtype=BAR_DTYPE)
    rates = np.asarray(rates)
    out = np.zeros(len(rates), dtype=BAR_DTYPE)
    out['ts'] = [to_utc(rule, int(t)) for t in rates['time']]
    for f in ('open', 'high', 'low', 'close'):
        out[f] = rates[f]
    ticks = rates['tick_volume'].astype('f8')
    real = rates['real_volume'].astype('f8') if 'real_volume' in rates.dtype.names else ticks * 0
    out['volume'] = real if np.any(real > 0) else ticks
    out['tick_count'] = rates['tick_volume'].astype('i8')
    out = np.sort(out, order='ts')
    keep = np.ones(len(out), dtype=bool)
    keep[1:] = out['ts'][1:] != out['ts'][:-1]
    return out[keep]


def fetch_symbol(mt5, symbol, timeframe, start, end, rule, say=print):
    """One symbol's bars with start <= ts < end (UTC seconds)."""
    if not mt5.symbol_select(symbol, True):
        raise ValueError(f'the broker has no symbol {symbol} (check its Market Watch name)')
    frame = getattr(mt5, TIMEFRAMES[timeframe])
    parts, at = [], start
    while at < end:
        stop = min(end, at + CHUNK_S)
        lo = datetime.datetime.fromtimestamp(to_server(rule, at) - 86400, datetime.timezone.utc)
        hi = datetime.datetime.fromtimestamp(to_server(rule, stop) + 86400, datetime.timezone.utc)
        parts.append(rates_to_bars(mt5.copy_rates_range(symbol, frame, lo, hi), rule))
        at = stop
    bars = np.concatenate(parts) if parts else np.zeros(0, dtype=BAR_DTYPE)
    bars = np.sort(bars, order='ts')
    keep = np.ones(len(bars), dtype=bool)
    keep[1:] = bars['ts'][1:] != bars['ts'][:-1]
    bars = bars[keep]
    bars = bars[(bars['ts'] >= start) & (bars['ts'] < end)]
    if len(bars) and bars['ts'][0] > start + 7 * 86400:
        first = time.strftime('%Y-%m-%d', time.gmtime(int(bars['ts'][0])))
        say(f'MetaTrader 5: {symbol} {timeframe} starts {first}; raise "Max. bars in chart" '
            'in the terminal (Tools > Options > Charts) for more history')
    return bars


def fetch_mt5(symbols, timeframe, start, end, tz='auto', mt5=None, say=print):
    """{symbol: BAR_DTYPE array} for start <= bar open < end, in UTC.

    symbols: the broker's names. timeframe: M1, M5, M15, M30, H1, H4 or D1.
    start, end: dates or ISO strings (UTC). mt5: the MetaTrader5 module, or
    a stand-in (tests)."""
    if timeframe not in TIMEFRAMES:
        raise ValueError(f'timeframe must be one of {", ".join(TIMEFRAMES)}')
    if isinstance(symbols, str):
        symbols = [symbols]
    own = mt5 is None
    mt5 = mt5 or load_mt5()
    connect(mt5)
    try:
        rule = resolve_tz(mt5, tz, symbols[0], say)
        lo, hi = _day(start), _day(end)
        if hi <= lo:
            raise ValueError('end must be after start')
        out = {}
        for s in symbols:
            out[s] = fetch_symbol(mt5, s, timeframe, lo, hi, rule, say)
            if not len(out[s]):
                raise ValueError(f'MetaTrader 5 returned no {timeframe} bars for {s} '
                                 f'from {start} to {end}')
        return out
    finally:
        if own:
            mt5.shutdown()
