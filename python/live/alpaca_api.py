"""Alpaca's trading REST API, standard library only, for alpaca_broker.

AlpacaClient calls one account: paper-api.alpaca.markets, or with live=True
api.alpaca.markets (127.0.0.1 and localhost for tests). It keeps under
Alpaca's 200 requests a minute with a token bucket, waits out a 429 for its
Retry-After, and retries a GET or DELETE on an outage. A POST or PATCH
places an order, so a timeout or a 5xx on one is never retried: it raises
AlpacaTimeout and the broker looks the order up by its client id.
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from live_link import Bucket, take

PAPER_URL = 'https://paper-api.alpaca.markets'
LIVE_URL = 'https://api.alpaca.markets'
TEST_HOSTS = ('http://127.0.0.1:', 'http://localhost:')
RETRY_S = 0.5        # first wait before a GET or DELETE is tried again, doubling
ENDED = ('filled', 'canceled', 'expired', 'rejected', 'done_for_day', 'replaced')
STATUS = {'partially_filled': 'partial', 'filled': 'filled', 'canceled': 'cancelled',
          'expired': 'cancelled', 'done_for_day': 'cancelled', 'rejected': 'rejected',
          'replaced': 'replaced'}   # everything else (new, accepted, held, pending_*) is 'new'


class AlpacaError(Exception):
    pass


class AlpacaTimeout(AlpacaError):
    """Alpaca may or may not have taken the order: look it up, do not resend."""


class AlpacaDown(AlpacaError):
    """Alpaca did not answer at all."""


def is_crypto(symbol):
    return '/' in symbol


def num(x):
    return f'{x:.9f}'.rstrip('0').rstrip('.')


def price(symbol, px):
    """Alpaca refuses sub-penny stock prices at or above $1."""
    if is_crypto(symbol):
        return num(round(px, 6))
    return num(round(px, 2) if px >= 1 else round(px, 4))


def position_symbol(symbol):
    return symbol.replace('/', '')


def to_update(x, cid=None):
    """An Alpaca order record as a live_core update."""
    return {'venue_id': x['id'], 'cid': cid or x.get('client_order_id'),
            'status': STATUS.get(x.get('status'), 'new'),
            'cum': float(x.get('filled_qty') or 0), 'avg': float(x.get('filled_avg_price') or 0),
            'reason': x.get('status', '') if x.get('status') in ('expired', 'done_for_day') else ''}


def classify(e):
    """live_core.place()'s question: what does this exception mean?"""
    if isinstance(e, (AlpacaTimeout, AlpacaDown)):
        return 'transient'
    if 'unique' in str(e):
        return 'duplicate'
    return 'reject'


class AlpacaClient:
    """Calls one Alpaca account, within its rate limit."""

    def __init__(self, key_id, secret, base_url=PAPER_URL, live=False, rate_per_min=200):
        base_url = base_url.rstrip('/')
        allowed = (PAPER_URL, LIVE_URL) if live else (PAPER_URL,)
        if base_url not in allowed and not base_url.startswith(TEST_HOSTS):
            raise ValueError(f'Alpaca paper trading only: {PAPER_URL}' if not live
                             else f'Alpaca live trading is at {LIVE_URL}')
        self.base, self.live = base_url, live
        self._headers = {'APCA-API-KEY-ID': key_id, 'APCA-API-SECRET-KEY': secret,
                         'Accept': 'application/json', 'Content-Type': 'application/json'}
        self.bucket = Bucket(rate_per_min / 60.0, rate_per_min)

    def call(self, method, path, body=None, params=None, timeout=20):
        url = self.base + path + ('?' + urllib.parse.urlencode(params) if params else '')
        data = json.dumps(body).encode() if body is not None else None
        places = method in ('POST', 'PATCH')
        for attempt in range(4):
            take(self.bucket)
            req = urllib.request.Request(url, data=data, method=method, headers=self._headers)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    raw = r.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as e:
                text = e.read().decode('utf-8', 'replace')
                if e.code == 429:   # refused, not taken: safe to send again
                    time.sleep(retry_after(e.headers.get('Retry-After'), attempt))
                    continue
                if e.code >= 500:
                    if places:
                        raise AlpacaTimeout(f'Alpaca {e.code} on {method} {path}') from None
                    time.sleep(RETRY_S * 2 ** attempt)
                    continue
                try:
                    text = json.loads(text).get('message') or text
                except (ValueError, AttributeError):
                    pass
                raise AlpacaError(f'Alpaca {e.code}: {text}') from None
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                if places:
                    raise AlpacaTimeout(f'Alpaca did not answer {method} {path}: {e}') from None
                time.sleep(RETRY_S * 2 ** attempt)
        raise AlpacaDown(f'Alpaca did not answer {method} {path}')

    def order_by_cid(self, cid):
        """The order with this client id, or None."""
        try:
            return self.call('GET', '/v2/orders:by_client_order_id',
                             params={'client_order_id': cid, 'nested': 'true'})
        except AlpacaError as e:
            if '404' in str(e):
                return None
            raise


def retry_after(header, attempt):
    try:
        return min(60.0, max(0.0, float(header)))
    except (TypeError, ValueError):
        return float(2 ** attempt)
