"""A receiver for Reamer Research's relay: the process rr.Relay connects to.

rr.Relay (reamer_relay_* in C and C++) sends the orders a strategy returns
over a Unix domain socket (loopback TCP on Windows, see relay_transport.py)
and reads fills back. Something has to listen on
that socket and talk to the broker. Without Reamer Server, that something is
yours, and this file is a complete one in the standard library: the wire
codec, a socket server, and a paper broker that fills orders against the bars
you mark it with. Replace PaperBroker with calls to your broker's API to trade
for real; the codec and the server stay as they are.

    from relay_receiver import Receiver, PaperBroker

    broker = PaperBroker()
    with Receiver('/tmp/reamer-live.sock', broker):
        ...  # rr.Relay('/tmp/reamer-live.sock', ['AAPL']) from here on

Or run it as its own process, for a strategy in C++ or any other language:

    python3 live/relay_receiver.py /tmp/reamer-live.sock
    python live\relay_receiver.py tcp://127.0.0.1:47380 --bars tcp://127.0.0.1:47381

That serves the relay on the address with a PaperBroker, and a bar channel on
"<socket>.bars" (or --bars) so the other process can mark each bar. One text line per
bar, "<messages sent> <instrument> <ts> <open> <high> <low> <close>", answered
"ok <fills so far>" once every relay message sent before it has arrived and
the bar's fills are written to the relay socket, so a poll that follows reads
them. cpp/live/live_paper.cpp drives it this way. The bar channel is only for
paper trading against replayed or live bars; a broker integration has none.

Wire format (Reamer Research 4.11.1 and later, ABI 8):

  Every frame is   version u8 (1) | payload length u32 big-endian | payload
  and the payload's first byte is its type. Integers are big-endian, a double
  is its 8 IEEE-754 bytes in big-endian order, a string is a u16 big-endian
  byte length then that many UTF-8 bytes.

  Relay -> receiver
    0 NewOrder  strategy_id str, intent_id str, instrument str, side u8,
                order_type u8, quantity f64, limit_price f64, stop_price f64,
                position_effect u8, time_in_force u8, expire_time str,
                then, only when the order has a take profit, a stop loss or a
                one-cancels-other partner: ext_version u8 (1), take_profit
                f64, stop_loss f64, fields the relay sends as zero (see
                _EXT_REST), contingency_type u8 (1 one-cancels-other),
                linked_intent_id str, and more zero or empty fields.
    1 Cancel    strategy_id str, request_id str, target_order_id str
    2 Replace   strategy_id str, request_id str, target_order_id str,
                new_quantity f64, new_limit_price f64, new_stop_price f64,
                then, only when it moves a take profit or stop loss:
                ext_version u8 (1), new_take_profit f64, new_stop_loss f64,
                new_trailing_offset f64. A 0 there leaves that level as it is.

  Receiver -> relay
    1 OrderUpdate  intent_id str, instrument str, side u8, status u8,
                   filled_quantity f64, last_price f64, venue_order_id str,
                   commission f64, reason str, timestamp str

  side 0 buy, 1 sell. order_type 0 market, 1 limit, 2 stop.
  position_effect 0 open, 1 close. time_in_force 1 gtc, 2 ioc, 4 gtd.
  status 1 new, 2 partially filled, 3 filled, 4 cancelled, 5 rejected.

  intent_id is "<strategy_id>-<session nonce>-<n>", n counting from 1 as the
  backtest numbers orders. A cancel's target_order_id is one of those.
  filled_quantity is cumulative per intent_id: the relay moves its position by
  the increase. A take profit or stop loss fills under "<intent_id>:tp" or
  "<intent_id>:sl", against the entry. A position's exits placed by
  modify_position arrive as their own NewOrders, "<strategy_id>-<nonce>-p<k>:tp"
  or ":sl", position_effect close, linked one-cancels-other to each other.
  The relay reads intent_id, status, filled_quantity and last_price: an
  order ends when its status is filled, cancelled or rejected. It sends no
  acknowledgement of its own.

  The four on_bar actions arrive as these messages: modify_order as a Replace
  of the order (and a Cancel of "<intent_id>:tp" or ":sl" for a level it
  clears), modify_position as a Replace or Cancel of each exit it moves or
  clears and a NewOrder for each level it adds, close_all as one close
  NewOrder per position, cancel_all as one Cancel per resting order.
"""

import struct
import sys
import threading
import traceback

from relay_codec import (BUY, SELL, MARKET, LIMIT, STOP, NEW, PARTIAL, FILLED,  # noqa: F401
                         CANCELLED, REJECTED, _MAX_PAYLOAD, decode, encode_update, is_exit)
from relay_router import Router, add_conn, claim, drop_conn, route
from relay_transport import accepted, listen, remove


class Receiver:
    """Listens on socket_path (a Unix socket path, or "tcp://127.0.0.1:PORT"
    where PORT 0 picks a free port) and hands each decoded message to broker.
    self.address is where rr.Relay connects, the port filled in.

    broker needs on_order(order, report), on_cancel(cancel, report) and
    on_replace(replace, report), where report(intent_id, instrument, side,
    status, filled_qty, price, reason='') writes an OrderUpdate to the relay
    that sent the order, or to the one that reconnected in its place (see
    relay_router.py). A broker with attach(report) gets the same report at
    start, for orders it already had. on_report, if given, sees each update
    first (a reject's reason too). Messages are handled on one thread per
    connection, in the order sent; a broker call that raises is logged, and a
    new order it raised on is rejected.
    """

    def __init__(self, socket_path, broker, on_report=None):
        self.broker = broker
        self.on_report = on_report    # sees every update the strategy gets, rejects with reasons
        self.router = Router()
        self._server, self.address = listen(socket_path)
        self._closed = False
        if hasattr(broker, 'attach'):
            broker.attach(self.report)
        threading.Thread(target=self._accept, daemon=True).start()

    def report(self, intent_id, instrument, side, status, filled_qty, price, reason=''):
        if self.on_report is not None:
            try:
                self.on_report(intent_id, instrument, side, status, filled_qty, price, reason)
            except Exception as e:     # a watcher never stops the update
                print(f'relay receiver: on_report raised {type(e).__name__}: {e}', flush=True)
        route(self.router, intent_id, encode_update(intent_id, instrument, side, status,
                                                    filled_qty, price, reason=reason))

    def _call(self, msg):
        kind = msg['type']
        fn = {'new_order': 'on_order', 'replace': 'on_replace'}.get(kind, 'on_cancel')
        try:
            getattr(self.broker, fn)(msg, self.report)
        except Exception as e:
            print(f'relay receiver: broker {fn} raised {type(e).__name__}: {e}', flush=True)
            traceback.print_exc()
            if kind == 'new_order':
                self.report(msg['intent_id'], msg['instrument'], msg['side'], REJECTED, 0.0,
                            0.0, f'broker error: {type(e).__name__}: {e}')

    def _accept(self):
        while not self._closed:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(accepted(conn),), daemon=True).start()

    def _serve(self, conn):
        def exact(n):
            buf = b''
            while len(buf) < n:
                chunk = conn.recv(n - len(buf))
                if not chunk:
                    raise ConnectionError
                buf += chunk
            return buf

        add_conn(self.router, conn)
        with conn:
            try:
                while True:
                    head = exact(5)
                    length = struct.unpack('>I', head[1:])[0]
                    if head[0] != 1 or length > _MAX_PAYLOAD:
                        return   # malformed: close, as Reamer Server does
                    msg = decode(exact(length))
                    claim(self.router, conn, msg.get('intent_id') or msg.get('target_order_id'))
                    self._call(msg)
            except (ConnectionError, OSError, ValueError):
                return
            finally:
                drop_conn(self.router, conn)

    def close(self):
        self._closed = True
        self._server.close()
        remove(self.address)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class PaperBroker:
    """Fills orders against the bars you pass to mark(), with no broker at all.

    A market order fills at the next marked bar's open. A buy limit fills when
    the bar's low reaches it, a buy stop when the high does, at the limit or
    stop or the open if the bar opened through it; sells mirror that. Once an
    entry fills, its take profit and stop loss rest as one-cancels-other exits,
    checked from the next bar, the stop first when one bar reaches both; the
    exits modify_position places rest the same way, linked to each other. A
    close or an exit that fills takes the instrument's other exits with it.
    A Replace re-prices a resting order or exit, and moves a resting entry's
    take profit or stop loss. No fees, slippage or partial fills: this tests
    the plumbing, and the backtest's execution model (EXECUTION_SPEC.md) stays
    the one to trust for results.
    """

    def __init__(self):
        self._lock = threading.Condition()
        self._resting = []        # [order, report] waiting for a bar
        self.received = 0         # NewOrder, Cancel and Replace messages handled
        self.fills = []           # (intent_id, instrument, side, qty, price, ts)

    def _handled(self):
        self.received += 1
        self._lock.notify_all()

    def on_order(self, order, report):
        with self._lock:
            report(order['intent_id'], order['instrument'], order['side'], NEW, 0.0, 0.0)
            self._resting.append([order, report])
            self._handled()

    def on_cancel(self, cancel, report):
        with self._lock:
            target = cancel['target_order_id']
            for item in list(self._resting):
                o, rep = item
                if o['intent_id'] == target or o.get('parent') == target:
                    self._resting.remove(item)
                    rep(o['intent_id'], o['instrument'], o['side'], CANCELLED, 0.0, 0.0)
                elif is_exit(target) and o['intent_id'] == target[:-3]:
                    # An exit of an entry still resting: drop that level.
                    o['take_profit' if target.endswith(':tp') else 'stop_loss'] = 0.0
            self._handled()

    def on_replace(self, rep_msg, report):
        with self._lock:
            for o, rep in self._resting:
                if o['intent_id'] != rep_msg['target_order_id']:
                    continue
                if rep_msg['quantity'] > 0:
                    o['quantity'] = rep_msg['quantity']
                for f in ('limit_price', 'stop_price', 'take_profit', 'stop_loss'):
                    if rep_msg[f]:
                        o[f] = rep_msg[f]
                rep(o['intent_id'], o['instrument'], o['side'], NEW, 0.0, 0.0)
            self._handled()

    def wait_for(self, count, timeout=5.0):
        """Block until count messages have arrived. A replay needs this so an
        order is resting before the next bar is marked; a live feed, with a
        bar every minute or more, does not."""
        with self._lock:
            if not self._lock.wait_for(lambda: self.received >= count, timeout):
                raise TimeoutError(f'{self.received} of {count} relay messages arrived')

    @staticmethod
    def _price(o, bar):
        buy = o['side'] == BUY
        if o['order_type'] == MARKET:
            return bar['open']
        if o['order_type'] == LIMIT:
            px = o['limit_price']
            if buy and bar['low'] <= px:
                return min(bar['open'], px)
            if not buy and bar['high'] >= px:
                return max(bar['open'], px)
        if o['order_type'] == STOP:
            px = o['stop_price']
            if buy and bar['high'] >= px:
                return max(bar['open'], px)
            if not buy and bar['low'] <= px:
                return min(bar['open'], px)
        return None

    def mark(self, instrument, bar):
        """Fill what this bar reaches. bar holds open, high, low, close, ts."""
        with self._lock:
            keep, armed, gone, flat = [], [], set(), False
            # Market orders first, at the open: a close then takes its exits
            # with it. Stops before take profits, so a bar reaching both stops out.
            first = {MARKET: 0, STOP: 1}
            for item in sorted(self._resting, key=lambda i: first.get(i[0]['order_type'], 2)):
                o, report = item
                if o['intent_id'] in gone or (flat and is_exit(o['intent_id'])
                                              and o['instrument'] == instrument):
                    continue                      # its partner exit or a close just filled
                px = self._price(o, bar) if o['instrument'] == instrument else None
                if px is None:
                    keep.append(item)
                    continue
                report(o['intent_id'], instrument, o['side'], FILLED, o['quantity'], px)
                self.fills.append((o['intent_id'], instrument, o['side'], o['quantity'],
                                   px, int(bar['ts'])))
                if is_exit(o['intent_id']) or o['is_close']:
                    flat = True       # the position is closed, so its exits go with it
                    if o.get('linked_intent_id'):
                        gone.add(o['linked_intent_id'])
                else:
                    armed += self._exits(o, report)
            self._resting = [i for i in keep + armed if i[0]['intent_id'] not in gone
                             and not (flat and is_exit(i[0]['intent_id'])
                                      and i[0]['instrument'] == instrument)]

    @staticmethod
    def _exits(o, report):
        side = SELL if o['side'] == BUY else BUY
        legs = [(':tp', LIMIT, o['take_profit']), (':sl', STOP, o['stop_loss'])]
        ids = [o['intent_id'] + suffix for suffix, _, px in legs if px]
        out = []
        for suffix, kind, px in legs:
            if px:
                me = o['intent_id'] + suffix
                out.append([{'intent_id': me, 'instrument': o['instrument'],
                             'side': side, 'order_type': kind, 'quantity': o['quantity'],
                             'limit_price': px if kind == LIMIT else 0.0,
                             'stop_price': px if kind == STOP else 0.0,
                             'is_close': True, 'parent': o['intent_id'],
                             'linked_intent_id': next((i for i in ids if i != me), '')},
                            report])
        return out


def serve_bars(path, broker):
    """The bar channel for a receiver run as its own process (see the module
    docstring): mark each bar a client sends, after the relay messages it
    names, and answer once the fills are on the relay socket. Returns
    (server, address), the address with any port 0 filled in."""
    server, address = listen(path)

    def serve(conn):
        with conn, conn.makefile('rw', newline='\n') as f:
            for line in f:
                try:
                    sent, instrument, ts, o, h, l, c = line.split()
                    broker.wait_for(int(sent))
                    broker.mark(instrument, {'ts': int(ts), 'open': float(o), 'high': float(h),
                                             'low': float(l), 'close': float(c)})
                    f.write(f'ok {len(broker.fills)}\n')
                except (ValueError, TimeoutError) as e:
                    f.write(f'error {e}\n')
                f.flush()

    def accept():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=serve, args=(accepted(conn),), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return server, address


def main(argv=None):
    import argparse
    import signal
    from relay_transport import bars_address, default_address
    ap = argparse.ArgumentParser(description='A paper receiver for the relay, with a bar channel '
                                             'at <socket>.bars (see this file\'s docstring).')
    ap.add_argument('socket', nargs='?', default=default_address('reamer-live'),
                    help='a Unix socket path, or tcp://127.0.0.1:PORT (Windows)')
    ap.add_argument('--bars', help='the bar channel\'s address (default <socket>.bars, '
                                   'or a free port for tcp://)')
    args = ap.parse_args(argv)
    stop = {signal.SIGINT, signal.SIGTERM}
    if hasattr(signal, 'pthread_sigmask'):
        # Block SIGINT and SIGTERM before any thread or socket exists, then
        # wait for one with sigwait: no signal can arrive between a check and
        # a wait.
        signal.pthread_sigmask(signal.SIG_BLOCK, stop)
        wait = lambda: signal.sigwait(stop)
    else:   # Windows: Ctrl-C raises KeyboardInterrupt in the main thread
        stopped = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stopped.set())
        def wait():
            try:
                while not stopped.wait(0.5):
                    pass
            except KeyboardInterrupt:
                pass
    broker = PaperBroker()
    with Receiver(args.socket, broker) as receiver:
        bars, bars_at = serve_bars(args.bars or bars_address(receiver.address), broker)
        print(f'paper receiver on {receiver.address}, bars on {bars_at}; Ctrl-C to stop',
              flush=True)
        try:
            wait()
        finally:
            bars.close()
            remove(bars_at)
        print(f'{len(broker.fills)} fills')


if __name__ == '__main__':
    main()
