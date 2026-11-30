"""Which relay connection an OrderUpdate goes to, and what waits for one.

A fill can arrive after the relay that sent the order has reconnected (the
engine's relay client retries a dropped socket) or while it is away. The
receiver therefore routes by the order's intent prefix, "<strategy_id>-
<nonce>", to the newest connection that used it, and keeps the latest
update of each intent, bounded at 4096:

- A connection claims a prefix with each message it sends.
- When a connection claims a prefix, and when a new connection arrives while
  some prefix has no live connection, the kept updates of those prefixes are
  sent to it. That is safe: the relay ignores intents it did not send, and
  filled_quantity is cumulative, so an update it already has changes nothing.
- An update with no live connection for its prefix waits in the same store.

Frames are bytes the receiver encoded; this file only decides where they go.
"""
import collections
import threading

KEEP_MAX = 4096


class Router:
    """Passive routing state, shared by every connection of one receiver."""

    def __init__(self):
        self.lock = threading.Lock()
        self.owner = {}                            # prefix -> conn
        self.latest = collections.OrderedDict()    # intent -> frame
        self.conns = {}                            # conn -> its send lock
        self.dropped = False


def prefix_of(intent_id):
    """'<sid>-<nonce>' of '<sid>-<nonce>-<n>', '...-p<k>:tp' and the like."""
    return intent_id.split(':')[0].rsplit('-', 1)[0]


def _write(router, conn, frame):
    lock = router.conns.get(conn)
    if lock is None:
        return False
    with lock:
        try:
            conn.sendall(frame)
            return True
        except OSError:
            return False


def _replay(router, conn, prefixes):
    with router.lock:
        frames = [f for i, f in router.latest.items() if prefix_of(i) in prefixes]
    for f in frames:
        if not _write(router, conn, f):
            drop_conn(router, conn)
            return


def add_conn(router, conn):
    """A relay connected. Prefixes nobody holds now are offered to it."""
    with router.lock:
        router.conns[conn] = threading.Lock()
        held = {p for p, c in router.owner.items() if c in router.conns}
        orphans = {prefix_of(i) for i in router.latest} - held
        for p in orphans:
            router.owner[p] = conn
    if orphans:
        _replay(router, conn, orphans)


def claim(router, conn, intent_id):
    """conn sent a message naming intent_id: its prefix's updates go to conn."""
    if not intent_id:
        return
    p = prefix_of(intent_id)
    with router.lock:
        if router.owner.get(p) is conn:
            return
        router.owner[p] = conn
    _replay(router, conn, {p})


def drop_conn(router, conn):
    with router.lock:
        router.conns.pop(conn, None)
        for p in [p for p, c in router.owner.items() if c is conn]:
            del router.owner[p]


def route(router, intent_id, frame):
    """Keep frame as intent_id's latest and send it to the prefix's owner."""
    with router.lock:
        router.latest[intent_id] = frame
        router.latest.move_to_end(intent_id)
        if len(router.latest) > KEEP_MAX:
            router.latest.popitem(last=False)
            if not router.dropped:
                router.dropped = True
                print(f'relay receiver: more than {KEEP_MAX} orders kept for replay; '
                      'dropping the oldest', flush=True)
        conn = router.owner.get(prefix_of(intent_id))
    if conn is not None and not _write(router, conn, frame):
        drop_conn(router, conn)
