"""What the trade fetchers (alpaca_trades.py, ccxt_trades.py) share.

Each fetcher downloads one UTC day of one symbol's trades, page by page, and
returns it as arrays ready for rr.ActivityBars.push(); the *_range functions
take any span, as the live feed (live/live_activity.py) asks for them:

    ts        int64    nanoseconds since the epoch, UTC
    price     float64
    size      float64
    side      int8     +1 buy, -1 sell (the taker's side), 0 unknown
    trade_id  int64 where every id the venue gave is a whole number, else str

Pages can overlap where they meet, and many trades can share one millisecond
across that meeting point, so a trade is kept once by its venue's trade id.
The trades are sorted by time, with trades at the same time left in the
order the venue sent them.
"""

import datetime
import time

import numpy as np

NS = 1_000_000_000
DAY_NS = 86_400 * NS
MAX_WAIT = 120          # seconds, for one rate-limit wait


class TradesError(RuntimeError):
    pass


class OutOfRange(TradesError):
    """The venue does not keep trades from the day asked for."""


class Stopped(TradesError):
    """stop() said to stop. Nothing of the day was returned."""


def day_ns(day):
    """(start, end) of a 'YYYY-MM-DD' UTC day in nanoseconds; end excluded."""
    try:
        d = datetime.date.fromisoformat(day)
    except (TypeError, ValueError):
        raise TradesError(f'{day!r} is not a YYYY-MM-DD day') from None
    start = int(datetime.datetime(d.year, d.month, d.day,
                                  tzinfo=datetime.timezone.utc).timestamp()) * NS
    return start, start + DAY_NS


def iso(ns):
    return datetime.datetime.fromtimestamp(ns // NS, datetime.timezone.utc).strftime(
        '%Y-%m-%dT%H:%M:%SZ')


def wait_seconds(attempt, retry_after=None, reset_at=None, now=time.time):
    """How long to wait before asking again: the venue's Retry-After, else
    until its rate-limit window resets (epoch seconds), else 1, 2, 4... s."""
    for value, base in ((retry_after, 0.0), (reset_at, None)):
        try:
            seconds = float(value) - (now() if base is None else base)
        except (TypeError, ValueError):
            continue
        return min(max(seconds, 1.0), MAX_WAIT)
    return float(min(2 ** attempt, 60))


class Span:
    """Trades from start to end (nanoseconds, end excluded) as the pages
    arrive. add() drops a trade outside the span or one already seen, and says
    whether it was kept."""

    def __init__(self, start, end):
        self.start, self.end = int(start), int(end)
        self.duplicates = 0
        self._seen = set()
        self._rows = ([], [], [], [], [])

    def __len__(self):
        return len(self._rows[0])

    def add(self, ts, price, size, side, trade_id):
        if not self.start <= ts < self.end:
            return False
        key = trade_id if trade_id is not None else (ts, price, size, side)
        if key in self._seen:
            self.duplicates += 1
            return False
        self._seen.add(key)
        for column, value in zip(self._rows, (ts, price, size, side,
                                              '' if trade_id is None else trade_id)):
            column.append(value)
        return True

    def arrays(self):
        ts = np.array(self._rows[0], np.int64)
        order = np.argsort(ts, kind='stable')
        out = {'ts': ts, 'price': np.array(self._rows[1], np.float64),
               'size': np.array(self._rows[2], np.float64),
               'side': np.array(self._rows[3], np.int8), 'trade_id': _ids(self._rows[4])}
        return {k: v[order] for k, v in out.items()}


class Day(Span):
    """One UTC day's trades, 'YYYY-MM-DD'."""

    def __init__(self, day):
        self.day = day
        super().__init__(*day_ns(day))


def _ids(ids):
    if all(isinstance(i, int) and not isinstance(i, bool) and -2 ** 63 <= i < 2 ** 63
           for i in ids):
        return np.array(ids, np.int64)
    whole = []
    for i in ids:
        text = str(i)
        if not text.lstrip('-').isdigit() or not -2 ** 63 <= int(text) < 2 ** 63:
            return np.array([str(i) for i in ids], dtype=str)
        whole.append(int(text))
    return np.array(whole, np.int64)
