"""Alpaca's paper trading REST API, standard library only, for alpaca_broker."""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

PAPER_URL = 'https://paper-api.alpaca.markets'
TEST_HOSTS = ('http://127.0.0.1:', 'http://localhost:')
ENDED = ('filled', 'canceled', 'expired', 'rejected', 'done_for_day', 'replaced')
GONE = ('canceled', 'expired', 'done_for_day')


class AlpacaError(Exception):
    pass


def is_crypto(symbol):
    return '/' in symbol


def num(x):
    return f'{x:.9f}'.rstrip('0').rstrip('.')


def price(symbol, px):
    """Alpaca refuses sub-penny stock prices at or above $1."""
    if is_crypto(symbol):
        return num(round(px, 6))
    return num(round(px, 2) if px >= 1 else round(px, 4))


class AlpacaClient:
    """Calls one Alpaca paper account, retrying rate limits and outages."""

    def __init__(self, key_id, secret, base_url=PAPER_URL):
        base_url = base_url.rstrip('/')
        if base_url != PAPER_URL and not base_url.startswith(TEST_HOSTS):
            raise ValueError(f'Alpaca paper trading only: {PAPER_URL}')
        self._base = base_url
        self._headers = {'APCA-API-KEY-ID': key_id, 'APCA-API-SECRET-KEY': secret,
                         'Accept': 'application/json', 'Content-Type': 'application/json'}

    def call(self, method, path, body=None, params=None):
        url = self._base + path + ('?' + urllib.parse.urlencode(params) if params else '')
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(4):
            req = urllib.request.Request(url, data=data, method=method, headers=self._headers)
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    raw = r.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as e:
                text = e.read().decode('utf-8', 'replace')
                if e.code == 429 or e.code >= 500:
                    time.sleep(2 ** attempt)
                    continue
                try:
                    text = json.loads(text).get('message') or text
                except (ValueError, AttributeError):
                    pass
                raise AlpacaError(f'Alpaca {e.code}: {text}') from None
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                time.sleep(2 ** attempt)
        raise AlpacaError(f'Alpaca did not answer {method} {path}')
