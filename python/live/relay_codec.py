"""The relay wire codec: frames to dicts and OrderUpdates to frames.

The format is described in relay_receiver.py, which re-exports every name
here, so "from relay_receiver import decode, BUY" keeps working.
"""
import struct

BUY, SELL = 0, 1
MARKET, LIMIT, STOP = 0, 1, 2
NEW, PARTIAL, FILLED, CANCELLED, REJECTED = 1, 2, 3, 4, 5

_MAX_PAYLOAD = 1 << 20
# After take_profit and stop_loss: stop_loss_limit, stop_loss_trailing_offset,
# trailing_offset (3 f64), offset_type u8, limit_offset f64, trigger_type u8,
# display_quantity, min_quantity (2 f64), exec_flags u32, contingency_type u8,
# linked_intent_id, account, destination (3 str), payload_schema u32,
# payload_len u32, payload bytes. The relay sends them as zero or empty, but
# for contingency_type and linked_intent_id on an exit modify_position places.


class _Reader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, n):
        if self.pos + n > len(self.data):
            raise ValueError('truncated frame')
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def u8(self):
        return self.take(1)[0]

    def u32(self):
        return struct.unpack('>I', self.take(4))[0]

    def f64(self):
        return struct.unpack('>d', self.take(8))[0]

    def str(self):
        return self.take(struct.unpack('>H', self.take(2))[0]).decode('utf-8')

    def left(self):
        return len(self.data) - self.pos


def decode(payload):
    """One relay payload -> a dict with 'type' 'new_order', 'cancel' or 'replace'."""
    r = _Reader(payload)
    kind = r.u8()
    if kind == 1:
        return {'type': 'cancel', 'strategy_id': r.str(), 'request_id': r.str(),
                'target_order_id': r.str()}
    if kind == 2:
        o = {'type': 'replace', 'strategy_id': r.str(), 'request_id': r.str(),
             'target_order_id': r.str(), 'quantity': r.f64(), 'limit_price': r.f64(),
             'stop_price': r.f64(), 'take_profit': 0.0, 'stop_loss': 0.0}
        if r.left():
            if r.u8() != 1:
                raise ValueError('unknown replace extension version')
            o['take_profit'], o['stop_loss'] = r.f64(), r.f64()
            r.f64()
        if r.left():
            raise ValueError('bytes left after the replace')
        return o
    if kind != 0:
        raise ValueError(f'unknown message type {kind}')
    o = {'type': 'new_order', 'strategy_id': r.str(), 'intent_id': r.str(),
         'instrument': r.str(), 'side': r.u8(), 'order_type': r.u8(),
         'quantity': r.f64(), 'limit_price': r.f64(), 'stop_price': r.f64(),
         'is_close': r.u8() == 1, 'time_in_force': r.u8(), 'expire_time': r.str(),
         'take_profit': 0.0, 'stop_loss': 0.0, 'linked_intent_id': ''}
    if r.left():
        if r.u8() != 1:
            raise ValueError('unknown order extension version')
        o['take_profit'], o['stop_loss'] = r.f64(), r.f64()
        for _ in range(3):
            r.f64()
        r.u8(); r.f64(); r.u8(); r.f64(); r.f64(); r.u32()
        if r.u8() == 1:
            o['linked_intent_id'] = r.str()
        else:
            r.str()
        r.str(); r.str()
        r.u32()
        r.take(r.u32())
    if r.left():
        raise ValueError('bytes left after the order')
    return o


def _s(text):
    raw = text.encode('utf-8')
    return struct.pack('>H', len(raw)) + raw


def encode_update(intent_id, instrument, side, status, filled_qty, last_price,
                  venue_order_id='', commission=0.0, reason='', timestamp=''):
    """An OrderUpdate frame, ready to write to the relay's connection."""
    payload = (bytes([1]) + _s(intent_id) + _s(instrument) + bytes([side, status])
               + struct.pack('>dd', filled_qty, last_price) + _s(venue_order_id)
               + struct.pack('>d', commission) + _s(reason) + _s(timestamp))
    return bytes([1]) + struct.pack('>I', len(payload)) + payload


def is_exit(intent_id):
    """True for a take profit or stop loss: "<id>:tp" or "<id>:sl"."""
    return intent_id.endswith((':tp', ':sl'))
