"""A small RFC 6455 websocket client on the standard library, for venue streams.

    ws = ws_connect('wss://paper-api.alpaca.markets/stream', timeout=10)
    ws_send(ws, '{"action": "auth", ...}')
    kind, data = ws_recv(ws, timeout=1.0)   # ('text', str) | ('binary', bytes)
                                            # | ('ping'|'pong', b'') | (None, None) on timeout
    ws_ping(ws)
    ws_close(ws)

TLS for wss:// with the system's certificate store. Pings from the venue
are answered inside ws_recv. A frame over 1 MiB, a masked frame from the
server or a bad handshake raises WsError. A closed connection raises
ConnectionError.
"""
import base64
import hashlib
import os
import socket
import ssl
import struct
import threading
import urllib.parse

MAX_FRAME = 1 << 20
GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
TEXT, BINARY, CLOSE, PING, PONG, CONT = 0x1, 0x2, 0x8, 0x9, 0xA, 0x0


class WsError(Exception):
    """The peer broke the websocket protocol."""


class Ws:
    """Passive: one websocket connection."""

    def __init__(self):
        self.sock = None
        self.buf = b''
        self.lock = threading.Lock()   # writers: the stream thread and a probe
        self.closed = False
        self.parts = []
        self.part_op = None


def ws_connect(url, timeout=10.0, headers=None):
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ('ws', 'wss'):
        raise ValueError(f'not a websocket url: {url}')
    port = u.port or (443 if u.scheme == 'wss' else 80)
    raw = socket.create_connection((u.hostname, port), timeout=timeout)
    if u.scheme == 'wss':
        raw = ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname)
    ws = Ws()
    ws.sock = raw
    key = base64.b64encode(os.urandom(16)).decode()
    path = (u.path or '/') + (f'?{u.query}' if u.query else '')
    host = u.hostname if u.port is None else f'{u.hostname}:{u.port}'
    lines = [f'GET {path} HTTP/1.1', f'Host: {host}', 'Upgrade: websocket',
             'Connection: Upgrade', f'Sec-WebSocket-Key: {key}', 'Sec-WebSocket-Version: 13']
    lines += [f'{k}: {v}' for k, v in (headers or {}).items()]
    raw.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode())
    head = b''
    while b'\r\n\r\n' not in head:
        chunk = raw.recv(4096)
        if not chunk:
            raise ConnectionError('websocket handshake: connection closed')
        head += chunk
        if len(head) > 65536:
            raise WsError('websocket handshake: header too long')
    head, ws.buf = head.split(b'\r\n\r\n', 1)
    status, *fields = head.decode('latin-1').split('\r\n')
    if ' 101 ' not in status + ' ':
        raise WsError(f'websocket handshake refused: {status}')
    got = {f.split(':', 1)[0].strip().lower(): f.split(':', 1)[1].strip()
           for f in fields if ':' in f}
    want = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    if got.get('sec-websocket-accept') != want:
        raise WsError('websocket handshake: bad Sec-WebSocket-Accept')
    return ws


def _frame(op, data):
    """A client frame: FIN set, masked as RFC 6455 requires of clients."""
    n = len(data)
    if n < 126:
        head = struct.pack('!BB', 0x80 | op, 0x80 | n)
    elif n < 65536:
        head = struct.pack('!BBH', 0x80 | op, 0x80 | 126, n)
    else:
        head = struct.pack('!BBQ', 0x80 | op, 0x80 | 127, n)
    mask = os.urandom(4)
    body = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
    return head + mask + body


def _send(ws, op, data):
    with ws.lock:
        if ws.closed:
            raise ConnectionError('websocket closed')
        ws.sock.sendall(_frame(op, data))


def ws_send(ws, text):
    _send(ws, TEXT, text.encode() if isinstance(text, str) else text)


def ws_ping(ws, data=b''):
    _send(ws, PING, data)


def _need(ws, n):
    while len(ws.buf) < n:
        chunk = ws.sock.recv(65536)
        if not chunk:
            ws.closed = True
            raise ConnectionError('websocket closed by the peer')
        ws.buf += chunk
    out, ws.buf = ws.buf[:n], ws.buf[n:]
    return out


def _read_frame(ws):
    b0, b1 = _need(ws, 2)
    fin, op, masked, n = b0 & 0x80, b0 & 0x0F, b1 & 0x80, b1 & 0x7F
    if masked:
        raise WsError('masked frame from the server')
    if n == 126:
        n = struct.unpack('!H', _need(ws, 2))[0]
    elif n == 127:
        n = struct.unpack('!Q', _need(ws, 8))[0]
    if n > MAX_FRAME:
        raise WsError(f'frame of {n} bytes is over {MAX_FRAME}')
    return bool(fin), op, _need(ws, n) if n else b''


def ws_recv(ws, timeout=None):
    """The next message, or (None, None) when timeout passes with none."""
    while True:
        if not ws.buf:
            ws.sock.settimeout(timeout)
            try:
                ws.buf = ws.sock.recv(65536)
            except socket.timeout:
                return None, None
            if not ws.buf:
                ws.closed = True
                raise ConnectionError('websocket closed by the peer')
        ws.sock.settimeout(max(timeout or 0, 10.0))   # a started frame gets time to finish
        try:
            fin, op, data = _read_frame(ws)
        except socket.timeout:
            ws.closed = True
            raise ConnectionError('websocket frame cut off') from None
        if op == PING:
            _send(ws, PONG, data)
            return 'ping', b''
        if op == PONG:
            return 'pong', b''
        if op == CLOSE:
            ws.closed = True
            raise ConnectionError('websocket closed by the peer')
        if op in (TEXT, BINARY):
            ws.parts, ws.part_op = [data], op
        elif op == CONT and ws.part_op is not None:
            ws.parts.append(data)
            if sum(map(len, ws.parts)) > MAX_FRAME:
                raise WsError(f'message over {MAX_FRAME} bytes')
        else:
            raise WsError(f'unexpected websocket opcode {op}')
        if fin:
            msg, kind, ws.parts, ws.part_op = b''.join(ws.parts), ws.part_op, [], None
            return ('text', msg.decode()) if kind == TEXT else ('binary', msg)


def ws_close(ws):
    if ws.sock is None:
        return
    try:
        if not ws.closed:
            _send(ws, CLOSE, struct.pack('!H', 1000))
    except OSError:
        pass
    ws.closed = True
    try:
        ws.sock.close()
    except OSError:
        pass
