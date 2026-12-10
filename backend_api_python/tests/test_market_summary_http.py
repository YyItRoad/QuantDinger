from flask import Flask
import pytest

from app.routes.agent_v1 import register
from app.utils import agent_auth


@pytest.fixture
def gateway(monkeypatch):
    token = dict(id=9, user_id=1, scopes='R', markets='Crypto', instruments='*',
                 status='active', rate_limit_per_min=200)
    monkeypatch.setattr(agent_auth, '_ensure_schema', lambda: None)
    monkeypatch.setattr(agent_auth, '_lookup_token', lambda raw: token)
    monkeypatch.setattr(agent_auth, '_check_rate_limit', lambda *args: {
        'allowed': True, 'limit': 200, 'remaining': 199, 'reset_at': 1,
    })
    monkeypatch.setattr(agent_auth, '_touch_token_last_used', lambda *args: None)
    monkeypatch.setattr(agent_auth, '_audit', lambda *args: None)
    app = Flask(__name__)
    app.config['TESTING'] = True
    register(app)
    return app.test_client(), token


def test_agent_summary_read_scope_batch_and_partial_failure(gateway, monkeypatch):
    from app.market import summary
    from tests.test_market_summary import item, product, rows
    from app.market.source import window_from_rows

    client, token = gateway
    calls = []
    def load(catalog_product, timeframe, as_of):
        calls.append((catalog_product['symbol'], timeframe))
        return window_from_rows(rows(), catalog_product, timeframe, as_of, source='test')
    monkeypatch.setattr(summary, 'resolve_product', lambda request: product(request['symbol']))
    monkeypatch.setattr(summary, 'read_window', load)
    payload = {'as_of': '2026-12-09T12:05:00Z', 'items': [item(), item('ETH/USDT')]}
    headers = {'Authorization': 'Bearer qd_agent_test'}
    path = '/api/agent/v1/market-summary'

    assert client.post(path, json=payload).status_code == 401
    token['scopes'] = 'W'
    assert client.post(path, headers=headers, json=payload).status_code == 403
    token['scopes'] = 'R'
    token['markets'] = 'USStock'
    assert client.post(path, headers=headers, json=payload).status_code == 403
    token['markets'] = 'Crypto'
    token['instruments'] = 'BTC/USDT'
    response = client.post(path, headers=headers, json=payload)
    assert response.status_code == 200, response.get_json()
    data = response.get_json()['data']
    assert data['coverage']['series'] == dict(requested=2, ok=1, partial=0, error=1)
    assert data['items'][1]['periods']['4H']['quality']['reasons'] == ['instrument_forbidden']
    assert calls == [('BTC/USDT', '4H')]
    assert client.post(path, headers=headers, json={'items': []}).status_code == 400
