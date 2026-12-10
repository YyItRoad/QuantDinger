"""M01 产品核验、同源取数和收盘时间槽。原 K 线入口继续使用自己的数据口径。"""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import logging
from math import isfinite

from app.data_sources.candle_calendar import candle_origin, completed_candle_open
from app.services.market.product_catalog import get_catalog_product
from app.services.market_context import parse_crypto_identifier
from app.utils.resource_guard import assert_fd_available, is_fd_exhaustion, mark_fd_exhausted

logger = logging.getLogger(__name__)

WINDOW_BARS = 120
LOOKBACK_BARS = 1
TIMEFRAMES = {"1W": 604800, "1D": 86400, "4H": 14400, "1H": 3600}


def utc_text(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Candle:
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float | None

    def compact(self):
        return [self.time, self.open, self.high, self.low, self.close, self.volume]


@dataclass(frozen=True)
class Window:
    expected_close: int
    period: int
    origin: int
    candles: dict[int, Candle]
    source: str | None
    volume_unit: str | None
    duplicates: int
    anomalies: list[dict]
    reasons: tuple[str, ...]
    fetched_at: str | None

    @property
    def start(self):
        return self.expected_close - WINDOW_BARS * self.period

    @property
    def openings(self):
        return range(self.start, self.expected_close, self.period)


def resolve_product(request):
    canonical, symbol_kind, symbol_exchange = parse_crypto_identifier(request["symbol"])
    exchange, kind = request["exchange_id"], request["market_type"]
    # 结算币后缀是永续标识，沿用精确 K 线接口的现货冲突判定。
    pair = request["symbol"].lower().removeprefix("crypto:").split("@", 1)[0]
    if (not canonical or (symbol_kind and symbol_kind != kind)
            or (symbol_exchange and symbol_exchange != exchange) or (":" in pair and kind != "swap")):
        raise ValueError("product_identity_conflict")
    try:
        row = get_catalog_product(
            market="Crypto", symbol=canonical, exchange_id=exchange, market_type=kind,
            instrument_id=request.get("instrument_id", ""), asset_id=request.get("asset_id", 0),
            require_unique=True,
        )
    except ValueError as exc:
        raise ValueError("product_identity_conflict") from exc
    native = request.get("instrument_id")
    if not row or not row.get("instrument_id"):
        raise ValueError("product_identity_conflict" if native or request.get("asset_id") else "product_not_found")
    if (row["exchange_id"] != exchange or row["market_type"] != kind
            or (native and row["instrument_id"].casefold() != native.casefold())
            or (request.get("asset_id") and row["asset_id"] != request["asset_id"])):
        raise ValueError("product_identity_conflict")
    base, separator, _ = canonical.partition("/")
    return {
        **{key: row.get(key) for key in (
            "asset_id", "market", "symbol", "exchange_id", "instrument_id",
            "market_type", "settle_currency", "product_type", "api_family",
        )},
        "base_currency": base.upper() if separator and base else None,
    }


def _opening(value):
    if isinstance(value, bool):
        raise ValueError("invalid_open_time")
    try:
        stamp = Decimal(str(value))
        if stamp > 10_000_000_000:
            stamp /= 1000
        if not stamp.is_finite() or not 0 <= stamp < 253402300800 or stamp != stamp.to_integral_value():
            raise ValueError("invalid_open_time")
        return int(stamp)
    except (InvalidOperation, TypeError, OverflowError) as exc:
        raise ValueError("invalid_open_time") from exc


def _number(value):
    try:
        result = float(value)
        if not isinstance(value, bool) and isfinite(result):
            return result
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _parse_bar(opened, raw, unit):
    values = [_number(value) for value in raw[1:5]]
    if any(value is None or value <= 0 for value in values):
        return None, "invalid_ohlc"
    opening, high, low, close = values
    if not low <= min(opening, close) <= max(opening, close) <= high:
        return None, "invalid_ohlc"
    volume = _number(raw[5]) if unit and len(raw) > 5 else None
    if volume is not None and volume < 0:
        return Candle(opened, opening, high, low, close, None), "invalid_volume"
    return Candle(opened, opening, high, low, close, volume), None


def window_from_rows(rows, instrument, timeframe, as_of, *, source, volume_verified=True,
                     reasons=(), fetched_at=None, require_close_time=False):
    period = TIMEFRAMES[timeframe]
    venue, kind = instrument["exchange_id"], instrument["market_type"]
    origin = candle_origin(timeframe, venue, kind)
    cutoff = completed_candle_open(as_of.timestamp(), timeframe, venue, kind) + period
    first = cutoff - (WINDOW_BARS + LOOKBACK_BARS) * period
    base = instrument.get("base_currency") or instrument["symbol"].partition("/")[0]
    unit = base if volume_verified and source else None
    candles, seen, blocked = {}, {}, set()
    issues = {}
    duplicates = 0

    def issue(code, opened=None):
        issues.setdefault(code, []).append(opened)

    for row in rows:
        raw = ([row.get(key) for key in ("time", "open", "high", "low", "close", "volume")]
               if isinstance(row, dict) else row)
        if not isinstance(raw, (list, tuple)) or len(raw) < 5:
            issue("invalid_bar")
            continue
        try:
            opened = _opening(raw[0])
        except ValueError:
            issue("invalid_open_time")
            continue
        # 这里只保留本次 as_of 前已收盘的槽位和一根前置 K 线。
        if not first <= opened <= cutoff - period:
            continue
        if (opened - origin) % period:
            issue("timeframe_mismatch", opened)
            continue
        if require_close_time:
            native_close = _number(raw[6]) if len(raw) > 6 else None
            if native_close != (opened + period) * 1000 - 1:
                issue("timeframe_mismatch", opened)
                continue
        candle, problem = _parse_bar(opened, raw, unit)
        fingerprint = (candle, problem)
        if opened in seen:
            duplicates += 1
            if seen[opened] != fingerprint:
                blocked.add(opened)
                candles.pop(opened, None)
                issue("conflicting_duplicate", opened)
            continue
        seen[opened] = fingerprint
        if problem:
            issue(problem, opened)
        if candle is not None and opened not in blocked:
            candles[opened] = candle

    anomalies = [
        {"code": code, "count": len(times), "open_times": [utc_text(t) for t in sorted(set(times) - {None})]}
        for code, times in sorted(issues.items())
    ]
    return Window(cutoff, period, origin, candles, source, unit, duplicates, anomalies, tuple(reasons), fetched_at)


def _binance_rows(instrument, timeframe, expected_close, window_start):
    from app.data_sources.crypto import CryptoDataSource

    kind = instrument["market_type"]
    assert_fd_available("market summary Binance klines")
    client = CryptoDataSource.for_exchange("binance", kind).exchange
    # 复用原生客户端的代理、限流及超时。直接保留 REST 数组里的原始量和重复记录。
    url = ("https://fapi.binance.com/fapi/v1/klines" if kind == "swap"
           else "https://api.binance.com/api/v3/klines")
    payload = client._get(url, {
        "symbol": instrument["instrument_id"], "interval": timeframe.lower(),
        "startTime": window_start * 1000, "endTime": expected_close * 1000 - 1,
        "limit": WINDOW_BARS + LOOKBACK_BARS,
    })
    if not isinstance(payload, list):
        raise ValueError("invalid_source_response")
    return payload


def _native_pages(client, instrument, timeframe, close, start):
    step = TIMEFRAMES[timeframe]
    page_size = client.ohlcv_page_limit(historical=True)
    if client.id == "bitget":
        page_size = min(page_size, 90 * 86400 // step)
    # 原生页可以缺槽。按预期槽位翻页，保留各页证据并避免跨缺口补值。
    for opening in range(start, close, page_size * step):
        yield client.fetch_ohlcv(
            instrument["symbol"], timeframe.lower(), since=opening * 1000, until=close * 1000,
            limit=min(page_size, (close - opening) // step), instrument_id=instrument["instrument_id"],
            closed_only=True, preserve_duplicates=True,
        )


def read_window(instrument, timeframe, as_of):
    from app.data_sources.crypto import CryptoDataSource

    venue, kind = instrument["exchange_id"], instrument["market_type"]
    step = TIMEFRAMES[timeframe]
    close = completed_candle_open(as_of.timestamp(), timeframe, venue, kind) + step
    start = close - (WINDOW_BARS + LOOKBACK_BARS) * step
    raw, reasons, source, volume_verified, fetched_at = [], (), None, False, None
    if instrument.get("api_family") != kind:
        reasons = ("unsupported_api_family",)
    else:
        try:
            if venue == "binance":
                raw = _binance_rows(instrument, timeframe, close, start)
                source = f"binance:{'fapi/v1' if kind == 'swap' else 'api/v3'}/klines"
                volume_verified = True
            else:
                assert_fd_available("market summary native klines")
                client = CryptoDataSource.for_exchange(venue, kind).exchange
                if timeframe.lower() not in client.timeframes:
                    reasons = ("unsupported_timeframe",)
                else:
                    source = f"{venue}:native-rest/{kind}"
                    for page in _native_pages(client, instrument, timeframe, close, start):
                        raw.extend(page)
            fetched_at = utc_text(datetime.now(timezone.utc).timestamp())
        except Exception as exc:
            if is_fd_exhaustion(exc):
                mark_fd_exhausted(exc)
            logger.debug("Market summary upstream failed: %s %s", venue, timeframe, exc_info=True)
            reasons = ("upstream_unavailable",)
    if raw and not volume_verified:
        # 原生适配层可能已把缺失量转成 0，且部分合约用张数，保留 OHLC 证据。
        reasons += ("raw_precision_unverified", "volume_unit_unverified")
    window = window_from_rows(raw, instrument, timeframe, as_of, source=source, reasons=reasons,
                              volume_verified=volume_verified, fetched_at=fetched_at,
                              require_close_time=volume_verified)
    if logger.isEnabledFor(logging.DEBUG):
        # 指纹覆盖计算使用的时间槽和前置点，顺序确定。排障时无需记录原始 K 线。
        openings = range(start, close, step)
        inputs = [window.candles[t].compact() if t in window.candles else None for t in openings]
        count = sum(t in window.candles for t in window.openings)
        fingerprint = sha256(json.dumps(inputs, separators=(",", ":")).encode()).hexdigest()
        logger.debug("Market summary source=%s instrument=%s timeframe=%s window_start_at=%s "
                     "requested_count=%s coverage_pct=%s input_sha256=%s", source,
                     instrument["instrument_id"], timeframe, utc_text(window.start), WINDOW_BARS,
                     100 * count / WINDOW_BARS, fingerprint)
    return window
