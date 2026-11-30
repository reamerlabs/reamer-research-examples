"""Alpaca's trade_updates websocket: the fast return path of alpaca_broker.

Every order event Alpaca sends (new, fill, partial_fill, canceled, expired,
rejected, replaced, done_for_day, ...) carries the whole order record, which
the broker turns into one live_core update. The stream is the primary return path; the
broker's REST reconcile catches anything it missed, and runs every second
while the stream is down.

Alpaca sends nothing while no order changes, so the link is probed with a
websocket ping after 1.2 heartbeats of silence and dropped after 2.2.
"""
import json

from live_link import AUTHENTICATING, LinkFatal, new_link, set_state, silence, start_link, touch
from live_ws import ws_close, ws_connect, ws_ping, ws_recv, ws_send

HEARTBEAT_S = 15.0


class Stream:
    """Passive: where the stream connects and what it does with an event."""

    def __init__(self):
        self.url = ''
        self.key_id = ''
        self.secret = ''
        self.on_update = None    # on_update(order_record, event_name)
        self.link = None
        self.events = 0


def stream_url(base_url):
    if base_url.startswith('https://'):
        return 'wss://' + base_url[len('https://'):] + '/stream'
    return 'ws://' + base_url[len('http://'):] + '/stream'


def _messages(kind, data):
    if kind not in ('text', 'binary'):
        return []
    try:
        msg = json.loads(data)
    except ValueError:
        return []
    return msg if isinstance(msg, list) else [msg]


def _expect(link, ws, stream_name, timeout=10.0):
    """Wait for the reply on stream_name; its data dict."""
    for _ in range(int(timeout * 4)):
        kind, data = ws_recv(ws, 0.25)
        for m in _messages(kind, data):
            if m.get('stream') == stream_name:
                return m.get('data') or {}
        if link.stop.is_set():
            break
    raise ConnectionError(f'Alpaca stream: no {stream_name} reply')


def _connect(st):
    def connect(link):
        ws = ws_connect(st.url, timeout=10.0)
        try:
            set_state(link, AUTHENTICATING)
            ws_send(ws, json.dumps({'action': 'auth', 'key': st.key_id, 'secret': st.secret}))
            auth = _expect(link, ws, 'authorization')
            if auth.get('status') != 'authorized':
                raise LinkFatal(f'Alpaca stream refused the keys ({auth.get("status")})')
            ws_send(ws, json.dumps({'action': 'listen', 'data': {'streams': ['trade_updates']}}))
            heard = _expect(link, ws, 'listening')
            if 'trade_updates' not in (heard.get('streams') or []):
                raise ConnectionError('Alpaca stream: trade_updates not granted')
        except BaseException:
            ws_close(ws)
            raise
        return ws
    return connect


def _serve(st):
    def serve(link, ws):
        probed = False
        while not link.stop.is_set():
            kind, data = ws_recv(ws, 1.0)
            if kind is not None:
                touch(link)
                probed = False
            for m in _messages(kind, data):
                if m.get('stream') == 'trade_updates' and isinstance(m.get('data'), dict):
                    event = m['data']
                    if isinstance(event.get('order'), dict):
                        st.events += 1
                        st.on_update(event['order'], event.get('event', ''))
            quiet = silence(link)
            if quiet == 'drop':
                raise ConnectionError(f'Alpaca stream silent for {link.heartbeat * 2.2:.0f} s')
            if quiet == 'probe' and not probed:
                ws_ping(ws)
                probed = True
    return serve


def start_stream(base_url, key_id, secret, on_update, on_state, heartbeat=HEARTBEAT_S):
    st = Stream()
    st.url, st.key_id, st.secret, st.on_update = stream_url(base_url), key_id, secret, on_update
    st.link = new_link('alpaca stream', heartbeat=heartbeat, on_state=on_state)
    start_link(st.link, _connect(st), _serve(st), close_session=ws_close)
    return st
