from threading import Event

import pytest

from app.routes.agent_v1 import markets
from tests.test_market_summary_http import gateway  # noqa: F401


PATH = '/api/agent/v1/klines/batch'
HEADERS = {'Authorization': 'Bearer qd_agent_test'}
ROW = dict(time=1796803200, open=10, high=15, low=9, close=12, volume=30)


def item(symbol='BTC/USDT', **fields):
    return {'market': 'Crypto', 'symbol': symbol, **fields}


def test_batch_matches_single_query_and_shares_duplicate_fetch(gateway, monkeypatch):
    client, token = gateway
    token['markets'] = 'Crypto,USStock'
    calls = []
    monkeypatch.setattr(markets._kline_service, 'get_kline', lambda **kwargs: calls.append(kwargs) or [ROW])
    monkeypatch.setattr(markets, 'get_catalog_product', lambda **kwargs: {
        'asset_id': 7, 'instrument_id': 'BTCUSDT', 'exchange_id': 'binance',
        'market_type': 'swap', 'settle_currency': 'USDT', 'api_family': 'swap',
    })
    query = item(exchange_id='binance', market_type='swap', timeframe='4h', before_time=1796817600)
    single = client.get('/api/agent/v1/klines', query_string=query, headers=HEADERS)
    assert single.status_code == 200
    single_data = single.get_json()['data']
    single_call = calls.pop()

    response = client.post(PATH, headers=HEADERS, json={'items': [query, query, item('AAPL', market='USStock')]})
    assert response.status_code == 200
    batch = response.get_json()['data']
    assert batch['coverage'] == dict(requested=3, ok=3, empty=0, error=0)
    for index in (0, 1):
        assert batch['items'][index] == dict(request_index=index, status='ok', **single_data)
    assert len(calls) == 2 and single_call in calls
    assert any(call['market'] == 'USStock' and call['symbol'] == 'AAPL' and call['limit'] == 300 for call in calls)


def test_batch_isolates_denied_invalid_empty_and_upstream_errors(gateway, monkeypatch):
    client, token = gateway
    token['instruments'] = 'BTC/USDT,ETH/USDT,SOL/USDT'
    calls = []

    def fetch(**kwargs):
        symbol = kwargs['symbol']
        calls.append(symbol)
        if symbol == 'SOL/USDT':
            raise RuntimeError('provider diagnostic')
        return [] if symbol == 'ETH/USDT' else [ROW]

    monkeypatch.setattr(markets._kline_service, 'get_kline', fetch)
    monkeypatch.setattr(markets, 'get_catalog_product', lambda **_: pytest.fail('Unexpected directory query'))
    payload = {'items': [
        item(), item('ETH/USDT'), item('SOL/USDT'),
        item('NO/USDT', exchange_id='binance', market_type='swap'),
        item(market='USStock'), item(exchange_id='binance'),
        item(limit=True), 'invalid',
    ], 'bar_format': 'compact'}
    assert client.post(PATH, json=payload).status_code == 401
    token['scopes'] = 'W'
    assert client.post(PATH, headers=HEADERS, json=payload).status_code == 403
    token['scopes'] = 'R'
    response = client.post(PATH, headers=HEADERS, json=payload)
    assert response.status_code == 200
    batch = response.get_json()['data']
    assert batch['coverage'] == dict(requested=8, ok=1, empty=1, error=6)
    assert sorted(calls) == ['BTC/USDT', 'ETH/USDT', 'SOL/USDT']
    results = batch['items']
    assert results[0]['klines'] == dict(columns=list(ROW), rows=[list(ROW.values())])
    assert results[1]['klines']['rows'] == []
    assert [result['error']['code'] for result in results[2:]] == [
        'upstream_unavailable', 'instrument_forbidden', 'market_forbidden',
        'invalid_product', 'invalid_item', 'invalid_item',
    ]


@pytest.mark.parametrize('payload', [
    {'items': []}, {'items': [item()] * 21}, {'items': [item(limit=2000)] * 6},
    {'items': [item()], 'bar_format': 'raw'},
])
def test_batch_rejects_invalid_envelope_or_budget_before_fetch(gateway, monkeypatch, payload):
    client, _ = gateway
    monkeypatch.setattr(markets._kline_service, 'get_kline', lambda **_: pytest.fail('Unexpected fetch'))
    assert client.post(PATH, headers=HEADERS, json=payload).status_code == 400


def test_timeout_retains_completed_batch_items(gateway, monkeypatch):
    from app.market import klines_batch

    client, _ = gateway
    release = Event()

    def fetch(**kwargs):
        if kwargs['symbol'] == 'ETH/USDT':
            assert release.wait(5)
        return [ROW]

    monkeypatch.setattr(klines_batch, 'WAIT_SECONDS', 0.25)
    monkeypatch.setattr(markets._kline_service, 'get_kline', fetch)
    try:
        response = client.post(PATH, headers=HEADERS, json={'items': [item(), item('ETH/USDT')]})
        first, second = response.get_json()['data']['items']
        assert first['status'] == 'ok'
        assert second['error']['code'] == 'batch_timeout'
    finally:
        release.set()


def test_batch_mixes_symbols_and_timeframes_in_request_order(gateway, monkeypatch):
    client, _ = gateway
    prices = {('BTC/USDT', '4H'): 12, ('ETH/USDT', '4H'): 13, ('BTC/USDT', '1D'): 14}
    monkeypatch.setattr(markets._kline_service, 'get_kline', lambda **params: [
        ROW | {'close': prices[(params['symbol'], params['timeframe'])]}
    ])

    response = client.post(PATH, headers=HEADERS, json={
        'items': [item(symbol, timeframe=timeframe) for symbol, timeframe in prices],
    })
    assert response.status_code == 200
    results = response.get_json()['data']['items']
    assert [(row['symbol'], row['timeframe']) for row in results] == list(prices)
    assert [row['klines'][0]['close'] for row in results] == list(prices.values())
