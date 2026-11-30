"""One venue connection's life: connect, retry, notice a silent link.

Ported from Reamer Server's reference FIX session (fixsession/session.go):
the states, the jittered backoff from 5 s doubling to 300 s, and the two
silence thresholds, a probe at 1.2 heartbeats and a drop at 2.2. A broker
runs one Link per venue stream on its own thread with run_link(), which
calls connect() until it returns a session, serve() until that session ends,
and waits out the backoff between tries.

    link = new_link('alpaca stream', heartbeat=10.0, on_state=print)
    start_link(link, connect, serve)
    ...
    stop_link(link)

connect(link) returns a session or raises. It may set_state(link,
AUTHENTICATING) once its socket is up. serve(link, session) reads until the
session ends, calling touch(link) on every message and silence(link) to
learn when to probe and when to give up. A LinkFatal from either (a refused
key) waits the longest backoff before the next try, so a bad key is not
retried in a storm.

Environment: REAMER_LIVE_BACKOFF_MIN and REAMER_LIVE_BACKOFF_MAX (seconds).
"""
import os
import random
import threading
import time
import traceback

DISCONNECTED, CONNECTING, AUTHENTICATING, READY = 'disconnected', 'connecting', 'authenticating', 'ready'
JITTER = 0.2
STABLE_S = 60.0      # READY this long resets the backoff
PROBE_AFTER = 1.2    # heartbeats of silence before a probe
DROP_AFTER = 2.2     # heartbeats of silence before a reconnect


class LinkFatal(Exception):
    """The venue refused us (bad key, no permission): retry only slowly."""


class Link:
    """Passive state of one venue connection."""

    def __init__(self):
        self.name = ''
        self.state = DISCONNECTED
        self.heartbeat = 10.0
        self.attempts = 0
        self.ready_at = 0.0
        self.last_rx = 0.0
        self.on_state = None
        self.edge_armed = False
        self.connects = 0
        self.last_error = ''
        self.stop = threading.Event()
        self.thread = None
        self.session = None
        self.close_session = None


def env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def backoff_bounds():
    low = max(0.01, env_float('REAMER_LIVE_BACKOFF_MIN', 5.0))
    return low, max(low, env_float('REAMER_LIVE_BACKOFF_MAX', 300.0))


def new_link(name, heartbeat=10.0, on_state=None):
    link = Link()
    link.name, link.heartbeat, link.on_state = name, float(heartbeat), on_state
    return link


def next_backoff(link, rng=random.random):
    """5 s doubling to 300 s by default, each try +-20 % so many clients
    that lost the venue together do not all come back on the same second."""
    low, high = backoff_bounds()
    base = min(high, low * (2 ** min(link.attempts, 30)))
    return max(0.0, base * (1.0 + JITTER * (2.0 * rng() - 1.0)))


def set_state(link, state):
    """Move to state, logging the READY -> down edge once per drop."""
    if state == link.state:
        return
    prev, link.state = link.state, state
    if state == READY:
        link.edge_armed, link.ready_at, link.connects = True, time.monotonic(), link.connects + 1
        link.last_rx = time.monotonic()
    elif prev == READY and link.edge_armed:
        link.edge_armed = False
        if not link.stop.is_set():   # a stop_link() is not a drop
            print(f'{link.name}: link down ({link.last_error or "closed"})', flush=True)
    if link.on_state is not None:
        try:
            link.on_state(state)
        except Exception:
            traceback.print_exc()


def touch(link):
    link.last_rx = time.monotonic()


def silence(link, now=None):
    """'ok', 'probe' after 1.2 heartbeats without a message, 'drop' after 2.2."""
    quiet = (time.monotonic() if now is None else now) - link.last_rx
    if quiet >= DROP_AFTER * link.heartbeat:
        return 'drop'
    if quiet >= PROBE_AFTER * link.heartbeat:
        return 'probe'
    return 'ok'


def _closed(link):
    if link.close_session is not None and link.session is not None:
        try:
            link.close_session(link.session)
        except Exception:
            pass
    link.session = None


def run_link(link, connect, serve):
    """Connect, serve and retry until stop_link(). Runs on the link's thread."""
    while not link.stop.is_set():
        set_state(link, CONNECTING)
        fatal = False
        try:
            link.session = connect(link)
            if link.stop.is_set():
                break
            set_state(link, READY)
            serve(link, link.session)
            link.last_error = 'the venue closed the connection'
        except LinkFatal as e:
            fatal, link.last_error = True, str(e)
        except Exception as e:
            link.last_error = f'{type(e).__name__}: {e}'
        _closed(link)
        was_ready = link.state == READY
        stable = was_ready and time.monotonic() - link.ready_at >= STABLE_S
        set_state(link, DISCONNECTED)
        if link.stop.is_set():
            break
        if stable:
            link.attempts = 0
        if fatal:
            link.attempts = 30
        delay = next_backoff(link)
        link.attempts += 1
        if not was_ready:
            print(f'{link.name}: {link.last_error}; retry in {delay:.1f} s', flush=True)
        link.stop.wait(delay)
    _closed(link)
    set_state(link, DISCONNECTED)


def start_link(link, connect, serve, close_session=None):
    link.close_session = close_session
    link.stop.clear()
    link.thread = threading.Thread(target=run_link, args=(link, connect, serve), daemon=True,
                                   name=link.name)
    link.thread.start()
    return link.thread


def stop_link(link, timeout=5.0):
    link.stop.set()
    _closed(link)
    if link.thread is not None and link.thread is not threading.current_thread():
        link.thread.join(timeout)


def wait_ready(link, timeout):
    end = time.monotonic() + timeout
    while link.state != READY and time.monotonic() < end:
        time.sleep(0.02)
    return link.state == READY


class Bucket:
    """Passive token bucket: rate tokens a second, up to burst."""

    def __init__(self, rate, burst):
        self.rate, self.burst = float(rate), float(burst)
        self.tokens, self.at = float(burst), time.monotonic()
        self.lock = threading.Lock()


def take(bucket, n=1.0):
    """Wait until n tokens are free, then spend them."""
    while True:
        with bucket.lock:
            now = time.monotonic()
            bucket.tokens = min(bucket.burst, bucket.tokens + (now - bucket.at) * bucket.rate)
            bucket.at = now
            if bucket.tokens >= n:
                bucket.tokens -= n
                return
            wait = (n - bucket.tokens) / bucket.rate
        time.sleep(min(wait, 1.0))
