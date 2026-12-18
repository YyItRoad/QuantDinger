from datetime import datetime, timezone
from threading import Event

import pytest

from app.market.source import read_window, resolve_product, window_from_rows
from app.market.summary import build_summary, validate_request
from app.market.summary_calculation import calculate_period


AS_OF = datetime(2026, 12, 9, 12, 5, tzinfo=timezone.utc)
CLOSE = int(datetime(2026, 12, 9, 12, tzinfo=timezone.utc).timestamp())
STEP = 14_400
FIELDS = ('status', 'source', 'valid_count', 'actual_close_at')


def item(symbol='BTC/USDT', timeframes=None, **changes):
    return dict(symbol=symbol, exchange_id='binance', market_type='swap',
                timeframes=timeframes or ['4H']) | changes


def product(symbol='BTC/USDT', exchange='binance', market_type='swap', **changes):
    return dict(asset_id=1, symbol=symbol, exchange_id=exchange, market='Crypto', market_type=market_type,
                instrument_id=symbol.replace('/', ''), product_type='crypto', api_family=market_type,
                settle_currency='USDT') | changes


def rows(close_at=CLOSE, step=STEP):
    return [
        [(close_at - (121 - i) * step) * 1000, 99.5 + i, 100.5 + i, 98.5 + i, 100 + i, (1000 + i) / 10000]
        for i in range(121)
    ]


def calculate(raw, close_at=CLOSE, timeframe='4H', size=5, compact=True, **options):
    window = window_from_rows(raw, product(), timeframe, AS_OF, source='test', **options)
    assert window.expected_close == close_at
    return calculate_period(window, size, compact)


def test_metrics_and_compact_bars_are_independently_reproducible():
    result = calculate(rows())
    assert set(result['quality']) == set(FIELDS)
    assert result['quality']['status'] == 'ok'
    assert result['quality']['actual_close_at'] == '2026-12-09T12:00:00Z'
    assert result['moving_average']['sma20']['value'] == 210.5
    assert result['moving_average']['sma20']['avg_change_5_pct'] == pytest.approx(
        sum(1 / value for value in (205.5, 206.5, 207.5, 208.5, 209.5)) * 20
    )
    assert result['volatility'] == pytest.approx(dict(tr=2, atr14=2, atr_pct=200 / 220,
                                                      atr_change_pct=0, tr_to_previous_atr=1))
    assert result['period_config']['atr_seeded_at'] == '2026-11-21T20:00:00Z'
    assert result['momentum']['return_20_pct'] == pytest.approx(10)
    assert result['momentum']['last_10'] == dict(up=10, down=0, flat=0)
    assert result['range']['last_20']['prior_high'] == 219.5
    assert result['range']['last_20']['distance_to_high_pct'] == pytest.approx(50 / 220)
    assert result['volume']['average_prev_20'] == pytest.approx(.11095)
    assert result['recent_bars']['rows'][-1][-1] == .112
    expanded = calculate(rows(), size=60, compact=False)
    assert len(expanded['recent_bars']['items']) == 60
    assert {k: v for k, v in expanded.items() if k != 'recent_bars'} == {
        k: v for k, v in result.items() if k != 'recent_bars'
    }


def test_atr_five_period_change_is_measured_against_same_seed():
    raw = rows()
    raw[-1][2] += 14
    result = calculate(raw)['volatility']
    assert result['atr14'] == pytest.approx(3)
    assert result['atr_change_pct'] == pytest.approx(50)
    assert result['tr_to_previous_atr'] == pytest.approx(8)


def test_gap_stale_duplicate_and_unknown_volume_remain_visible():
    data = rows()
    data[-2][5] = None
    result = calculate(data[:-1] + [data[-2]])
    assert result['quality']['status'] == 'partial'
    assert result['quality']['valid_count'] == 119
    assert result['quality']['duplicates'] == 1
    assert result['quality']['lag_periods'] == 1
    assert 'latest_bar_missing' in result['quality']['reasons']
    assert result['price']['close'] == 219
    assert result['volume']['current'] is None
    conflict = calculate(rows() + [[*rows()[-3][:5], 2]])
    assert conflict['moving_average']['sma7']['value'] is None
    assert conflict['volatility']['atr14'] is None
    assert conflict['quality']['anomalies'][0]['code'] == 'conflicting_duplicate'


@pytest.mark.parametrize(('timeframe', 'close_at', 'step'), [
    ('1W', 1796601600, 604800),
    ('1D', 1796774400, 86400),
    ('4H', CLOSE, STEP),
    ('1H', CLOSE, 3600),
])
def test_venue_boundary_and_open_bar_exclusion(timeframe, close_at, step):
    raw = rows(close_at, step) + [[close_at * 1000, 221, 222, 220, 221, 1]]
    result = calculate(raw, close_at=close_at, timeframe=timeframe)
    assert result['quality']['valid_count'] == 120
    assert result['price']['close'] == 220


@pytest.mark.parametrize(('venue', 'kind', 'unit'), [
    ('binance', 'swap', 'BTC'),
    ('binance', 'spot', 'BTC'),
    ('gate', 'spot', 'BTC'),
    ('bybit', 'swap', None),
])
def test_market_summary_uses_standard_kline_service_volume(monkeypatch, venue, kind, unit):
    from app.services.kline import KlineService

    data = rows()
    data[-1][5] = 0
    data[-2][5] = .25
    calls = []

    def fetch(_, **kwargs):
        calls.append(kwargs)
        keys = ('time', 'open', 'high', 'low', 'close', 'volume')
        return [dict(zip(keys, (row[0] // 1000, *row[1:]))) for row in data]

    monkeypatch.setattr(KlineService, 'get_kline', fetch)
    subject = product(exchange=venue, market_type=kind)
    result = calculate_period(read_window(subject, '4H', AS_OF), 5, True)
    assert calls == [dict(market='Crypto', symbol='BTC/USDT', timeframe='4H', limit=121,
                          before_time=CLOSE, exchange_id=venue, market_type=kind,
                          instrument_id='BTCUSDT', exact_product=True)]
    assert result['quality'] == dict(status='ok', source='exchange_ohlcv', valid_count=120,
                                     actual_close_at='2026-12-09T12:00:00Z')
    assert result['volume']['unit'] == unit
    assert result['volume']['current'] == 0
    for size in (5, 20):
        baseline = sum(row[5] for row in data[-size-1:-1]) / size
        assert result['volume'][f'average_prev_{size}'] == pytest.approx(baseline)
        assert result['volume'][f'relative_to_prev_{size}'] == 0
    assert result['recent_bars']['rows'][-1][-1] == 0


def test_default_products_share_kline_routing_without_sharing_each_others_data(monkeypatch):
    from app.services.kline import KlineService

    calls = []

    def fetch(_, **kwargs):
        calls.append(kwargs)
        data = rows(close_at=CLOSE - 2 * 3600)
        data += [[(CLOSE - 2 * 3600) * 1000, 221, 222, 220, 221, 1]]
        if kwargs['symbol'] == 'ETH/USDT':
            data[-2][4] = 220.25
        return data

    monkeypatch.setattr(KlineService, 'get_kline', fetch)
    options = validate_request({'items': [
        {'symbol': 'BTC/USDT', 'timeframes': ['4H']},
        {'market': 'Crypto', 'symbol': 'ETH/USDT', 'timeframes': ['4H']},
    ]}, AS_OF)
    result = build_summary(options, lambda _: True)
    assert result['coverage']['series']['ok'] == 2
    assert len(calls) == 2
    for call in calls:
        assert set(call) == {'market', 'symbol', 'timeframe', 'limit', 'before_time', 'closed_only'}
        assert call['before_time'] == int(AS_OF.timestamp())
        assert call['limit'] == 122 and call['closed_only'] is True
    for entry, price in zip(result['items'], (220, 220.25)):
        assert entry['instrument']['exchange_id'] is None
        assert entry['instrument']['market_type'] is None
        period = entry['periods']['4H']
        assert period['price']['close'] == price
        assert period['quality']['actual_close_at'] == '2026-12-09T10:00:00Z'
        assert period['quality']['source'] == 'default_kline_route'


@pytest.mark.parametrize('includes_forming', [False, True])
def test_default_kline_service_keeps_latest_closed_bar(monkeypatch, includes_forming):
    from app.data_sources.crypto import CryptoDataSource
    from app.data_sources.factory import DataSourceFactory

    upstream = CryptoDataSource.for_exchange('binance', 'spot')
    data = [[(CLOSE - offset * STEP) * 1000, 99, 102, 98, 100, 10]
            for offset in range(150, 0, -1)]
    if includes_forming:
        data.append([CLOSE * 1000, 100, 202, 99, 200, 25])

    def fetch(_url, params):
        return [row for row in data if params['startTime'] <= row[0] <= params['endTime']][:params['limit']]

    monkeypatch.setattr(DataSourceFactory, '_resolve_source', lambda *args, **kwargs: upstream)
    monkeypatch.setattr(upstream.exchange, '_get', fetch)
    instrument = resolve_product(dict(symbol='BTC/USDT', exchange_id=None, market_type=None))
    result = calculate_period(read_window(instrument, '4H', AS_OF), 5, True)
    assert result['quality']['status'] == 'ok'
    assert result['quality']['valid_count'] == 120
    assert result['quality']['actual_close_at'] == '2026-12-09T12:00:00Z'
    assert result['price']['close'] == 100
    assert result['recent_bars']['rows'][-1][0] == CLOSE - STEP


@pytest.mark.parametrize('params', [
    {'exchange_id': 'binance'}, {'market_type': 'spot'}, {'asset_id': 1},
    {'instrument_id': 'BTCUSDT'}, {'market': 'USStock'},
])
def test_default_products_reject_partial_exact_selector(params):
    with pytest.raises(ValueError, match='invalid_product'):
        validate_request({'items': [{'symbol': 'BTC/USDT', 'timeframes': ['4H'], **params}]}, AS_OF)


def test_empty_kline_service_result_keeps_reason_and_null_indicators(monkeypatch):
    from app.services.kline import KlineService

    monkeypatch.setattr(KlineService, 'get_kline', lambda self, **kw: [])
    summary = calculate_period(read_window(product(), '4H', AS_OF), 5, True)
    assert summary['quality']['status'] == 'error'
    assert summary['quality']['reasons'] == ['no_valid_bars']
    assert summary['volume']['current'] is None


def test_resolution_preserves_actual_product_type_and_checks_identity(monkeypatch):
    calls = []
    def catalog(**kwargs):
        calls.append(kwargs)
        return {**product('XAU/USDT'), 'product_type': 'metal_swap'}
    monkeypatch.setattr('app.market.source.get_catalog_product', catalog)
    assert resolve_product(item('XAU/USDT'))['product_type'] == 'metal_swap'
    assert resolve_product(item('XAU/USDT'))['api_family'] == 'swap'
    assert calls[0]['require_unique'] is True
    with pytest.raises(ValueError, match='product_identity_conflict'):
        resolve_product(item('XAU/USDT', instrument_id='OTHER'))
    lookup_count = len(calls)
    with pytest.raises(ValueError, match='product_identity_conflict'):
        resolve_product(item('Crypto:XAU/USDT:USDT', market_type='spot'))
    assert len(calls) == lookup_count


def test_batch_shares_time_and_failures_do_not_hide_healthy_results(monkeypatch):
    catalog_calls, fetch_calls = [], []
    def catalog(request):
        catalog_calls.append(request['symbol'])
        return product(request['symbol'], market_type=request['market_type'])
    def read(instrument, timeframe, as_of):
        fetch_calls.append((instrument['symbol'], timeframe, as_of))
        if timeframe == '1W':
            return window_from_rows([], instrument, timeframe, as_of, source=None,
                                    reasons=('upstream_unavailable',))
        return window_from_rows(rows(), instrument, timeframe, as_of, source='test')
    monkeypatch.setattr('app.market.summary.resolve_product', catalog)
    monkeypatch.setattr('app.market.summary.read_window', read)
    options = validate_request({'items': [
        item(timeframes=['4h', '1W', '4H']), item('ETH/USDT'), item(timeframes=['4H']),
    ]}, AS_OF)
    result = build_summary(options, lambda symbol: symbol != 'ETH/USDT')
    assert result['as_of'] == '2026-12-09T12:05:00Z'
    assert result['calculation_config']['atr_smoothing'] == 'wilder'
    assert result['calculation_config']['atr_change_window'] == 5
    assert result['coverage']['series'] == dict(requested=4, ok=2, partial=0, error=2)
    assert result['coverage']['products'] == dict(requested=3, ok=1, partial=1, error=1)
    assert result['items'][1]['instrument'] is None
    assert result['items'][1]['periods']['4H']['quality']['reasons'] == ['instrument_forbidden']
    assert catalog_calls == ['BTC/USDT']
    assert set(fetch_calls) == {('BTC/USDT', '4H', AS_OF), ('BTC/USDT', '1W', AS_OF)}
    assert len(fetch_calls) == 2
    assert [entry['status'] for entry in result['items']] == ['partial', 'error', 'ok']
    failed = result['items'][0]['periods']['1W']
    assert failed['price']['close'] is None
    assert failed['quality']['reasons'] == ['upstream_unavailable']
    assert 'gaps' not in failed['quality']
    assert failed['quality']['missing_fields'] == ['price', 'moving_average', 'momentum', 'volatility', 'range', 'volume']


def test_slow_source_does_not_hold_completed_periods(monkeypatch):
    ready = calculate(rows())
    release = Event()

    def series(instrument, timeframe, options):
        if timeframe == '1W':
            assert release.wait(timeout=5)
        return ready

    monkeypatch.setattr('app.market.summary.BATCH_WORK_TIMEOUT_S', 0.1)
    monkeypatch.setattr('app.market.summary.resolve_product', lambda request: product(request['symbol']))
    monkeypatch.setattr('app.market.summary._series', series)
    options = validate_request({'items': [item(timeframes=['1W', '4H'])]}, AS_OF)
    try:
        result = build_summary(options, lambda _: True)
        periods = result['items'][0]['periods']
        assert periods['1W']['quality']['reasons'] == ['batch_timeout']
        assert periods['4H']['quality']['status'] == 'ok'
    finally:
        release.set()


@pytest.mark.parametrize(('change', 'error'), [
    ({'as_of': '2026-12-09T12:00:00'}, 'invalid_as_of'),
    ({'as_of': '2026-12-09T13:00:00Z'}, 'invalid_as_of'),
    ({'items': []}, 'invalid_batch_size'),
    ({'recent_bars_limit': True}, 'invalid_recent_bars_limit'),
    ({'items': [item(timeframes=['15m'])]}, 'invalid_timeframes'),
])
def test_request_validation(change, error):
    with pytest.raises(ValueError, match=error):
        validate_request({'items': [item()], **change}, AS_OF)
