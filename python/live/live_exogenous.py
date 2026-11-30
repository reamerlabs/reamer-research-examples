"""Exogenous sidecar values for a live run, read the way a backtest reads them.

In a backtest, data.exogenous(ticker) is the ticker's most recent sidecar
value at or before the current bar, as bytes, or None (EXOGENOUS_FORMAT.md,
section 7). A live run gets the same from an ExoStore:

    store = ExoStore(['SPY'])
    store.load('SPY', 'spy.exo.bin')        # the backtest's sidecar, or {time: value}
    store.set('SPY', time.time(), {'vix': 21.9})   # a value as it arrives
    store.at('SPY', bar_ts)                 # what data.exogenous('SPY') returns

A value set live is stamped when it arrived, so it becomes visible on the
first bar at or after that time, never earlier. set() may be called from a
feed thread while on_bar reads.
"""
import bisect
import json
import struct
import tempfile
import threading
from datetime import date, datetime, timezone
from pathlib import Path

import reamer_research as rr

MAGIC = b'RMREXOG1'
HEAD = struct.Struct('<8sIIQ')       # magic, entry_count, pad, blob_size
ENTRY = struct.Struct('<qQII')       # ts, offset, length, pad


def read_sidecar(path):
    """[(ts, bytes)] from an .exo.bin, checked as the engine checks it."""
    b = Path(path).read_bytes()
    if len(b) < HEAD.size:
        raise ValueError(f'{path}: too short for an exogenous sidecar')
    magic, n, _, blob_size = HEAD.unpack_from(b, 0)
    if magic != MAGIC:
        raise ValueError(f'{path}: not an exogenous sidecar (magic {magic!r})')
    base = HEAD.size + n * ENTRY.size
    if len(b) < base + blob_size:
        raise ValueError(f'{path}: truncated')
    out, last = [], None
    for i in range(n):
        ts, off, length, _ = ENTRY.unpack_from(b, HEAD.size + i * ENTRY.size)
        if last is not None and ts <= last:
            raise ValueError(f'{path}: entries not strictly ascending at {ts}')
        if off + length > blob_size:
            raise ValueError(f'{path}: entry {i} lies outside the blob')
        out.append((ts, b[base + off:base + off + length]))
        last = ts
    return out


def to_records(records):
    """{time: value} or [(time, value)] as [(ts, bytes)], normalised exactly as
    rr.write_exogenous() normalises them for a backtest."""
    with tempfile.TemporaryDirectory() as d:
        return read_sidecar(rr.write_exogenous(Path(d) / 'x.exo.bin', records))


def to_bytes(value):
    if isinstance(value, str):
        return value.encode('utf-8')
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    return json.dumps(value, separators=(',', ':')).encode('utf-8')


def to_ts(t):
    """Epoch seconds from a number or a datetime/date (naive means UTC)."""
    if isinstance(t, datetime):
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return int(t.timestamp())
    if isinstance(t, date):
        return int(datetime(t.year, t.month, t.day, tzinfo=timezone.utc).timestamp())
    return int(t)


class ExoStore:
    def __init__(self, tickers):
        self.tickers = set(tickers)
        self._ts, self._v = {}, {}
        self._lock = threading.Lock()

    def _check(self, ticker):
        if ticker not in self.tickers:
            raise KeyError(f'exogenous names a ticker not in this run: {ticker!r}')

    def load(self, ticker, sidecar):
        """The ticker's values from an .exo.bin path or {time: value}; replaces
        what it had."""
        self._check(ticker)
        if isinstance(sidecar, (str, Path)):
            entries = read_sidecar(sidecar)
        else:
            entries = to_records(sidecar)
        with self._lock:
            self._ts[ticker] = [t for t, _ in entries]
            self._v[ticker] = [v for _, v in entries]

    def set(self, ticker, t, value):
        """One value at time t (epoch seconds, datetime or date); a value at a
        time already held replaces it, as a repeated time does in a sidecar."""
        self._check(ticker)
        ts, v = to_ts(t), to_bytes(value)
        with self._lock:
            times = self._ts.setdefault(ticker, [])
            values = self._v.setdefault(ticker, [])
            i = bisect.bisect_left(times, ts)
            if i < len(times) and times[i] == ts:
                values[i] = v
            else:
                times.insert(i, ts)
                values.insert(i, v)

    def at(self, ticker, ts):
        """The most recent value at or before ts, as bytes, or None."""
        with self._lock:
            times = self._ts.get(ticker)
            if not times:
                return None
            i = bisect.bisect_right(times, int(ts)) - 1
            return self._v[ticker][i] if i >= 0 else None
