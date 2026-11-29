"""Where a relay receiver listens: a Unix socket, or loopback TCP on Windows.

rr.Relay connects to an address, which is either a filesystem path (a Unix
domain socket) or "tcp://127.0.0.1:PORT". Python on Windows has no AF_UNIX,
so a receiver there listens on a loopback port. The engine accepts only
loopback TCP addresses, because the relay carries orders and has no transport
security of its own. A Unix socket is created readable by its owner only; a
loopback port is reachable by every process on the machine, so on a shared
Windows machine keep a receiver that talks to a real broker behind your own
check of who connects.

    server, address = listen(default_address('reamer-live'))
    # rr.Relay(address, ['AAPL']) connects to it
"""

import os
import socket
import tempfile

LOOPBACK = ('127.0.0.1', 'localhost')


def default_address(name):
    """A Unix socket named name in the temp directory, or a free loopback
    port where Python has no Unix sockets (Windows)."""
    if not hasattr(socket, 'AF_UNIX'):
        return 'tcp://127.0.0.1:0'
    return os.path.join(tempfile.gettempdir(), name + '.sock')


def is_tcp(address):
    return str(address).startswith('tcp://')


def tcp_port(address):
    """The port of a "tcp://127.0.0.1:PORT" address. ValueError for a
    malformed or non-loopback one, as the engine refuses it too."""
    host, _, port = str(address)[len('tcp://'):].rpartition(':')
    if host not in LOOPBACK:
        raise ValueError(f'tcp relay addresses must be loopback (127.0.0.1 or localhost): {address}')
    if not port.isdigit() or int(port) > 65535:
        raise ValueError(f'tcp address has a bad port: {address}')
    return int(port)


def listen(address, backlog=8):
    """A listening socket for address. Returns (server, address), where the
    address has the port filled in when address asked for port 0."""
    address = str(address)
    if is_tcp(address):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(('127.0.0.1', tcp_port(address)))
        server.listen(backlog)
        return server, f'tcp://127.0.0.1:{server.getsockname()[1]}'
    if os.path.exists(address):
        os.unlink(address)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(address)
    os.chmod(address, 0o600)
    server.listen(backlog)
    return server, address


def accepted(conn):
    """Prepare an accepted connection: frames are small and latency-bound,
    so a TCP one sends each at once."""
    if conn.family == socket.AF_INET:
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return conn


def connect(address, timeout=5.0):
    """A client connection to address (a path or a loopback tcp:// one)."""
    address = str(address)
    if is_tcp(address):
        conn = socket.create_connection(('127.0.0.1', tcp_port(address)), timeout=timeout)
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    else:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(timeout)
        conn.connect(address)
    conn.settimeout(None)
    return conn


def remove(address):
    """Remove a Unix socket's file; a TCP address leaves nothing behind."""
    if not is_tcp(address):
        try:
            os.unlink(str(address))
        except FileNotFoundError:
            pass


def bars_address(address):
    """The bar channel's address beside a receiver's own: "<path>.bars", or
    a free loopback port for a TCP receiver."""
    return 'tcp://127.0.0.1:0' if is_tcp(address) else str(address) + '.bars'
