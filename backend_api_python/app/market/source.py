"""M01 产品核验、标准 K 线读取与已收盘时间槽。"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import logging
from math import isfinite

from app.data_sources.candle_calendar import candle_origin, completed_candle_open
from app.services.kline import KlineService
from app.services.market.product_catalog import get_catalog_product
from app.services.market_context import parse_crypto_identifier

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
    origin: int | None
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
    if not exchange:
        # 标准默认行情不提供可核验的产品身份。显式限定的代码需走精确产品路由。
        if "@" in request["symbol"] or ":" in pair:
            raise ValueError("product_identity_conflict")
        return dict(market=request.get("market", "Crypto"), symbol=canonical, asset_id=None,
                    exchange_id=None, market_type=None, instrument_id=None, product_type=None,
                    api_family=None, base_currency=None, settle_currency=None)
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


def _parse_bar(opened, raw):
    values = [_number(value) for value in raw[1:5]]
    if any(value is None or value <= 0 for value in values):
        return None, "invalid_ohlc"
    opening, high, low, close = values
    if not low <= min(opening, close) <= max(opening, close) <= high:
        return None, "invalid_ohlc"
    volume = _number(raw[5]) if len(raw) > 5 else None
    if volume is not None and volume < 0:
        return Candle(opened, opening, high, low, close, None), "invalid_volume"
    return Candle(opened, opening, high, low, close, volume), None


def window_from_rows(rows, instrument, timeframe, as_of, *, source, reasons=(), fetched_at=None):
    period = TIMEFRAMES[timeframe]
    venue, kind = instrument["exchange_id"], instrument["market_type"]
    if venue:
        origin = candle_origin(timeframe, venue, kind)
        cutoff = completed_candle_open(as_of.timestamp(), timeframe, venue, kind) + period
    else:
        # 默认路由不暴露交易所，使用返回序列的开盘时间确定周期锚点。
        anchors = Counter()
        for row in rows:
            try:
                time = _opening(row["time"] if isinstance(row, dict) else row[0])
            except (IndexError, KeyError, TypeError, ValueError):
                continue
            if time + period <= as_of.timestamp():
                anchors[time % period] += 1
        origin = anchors.most_common(1)[0][0] if anchors else None
        stamp = int(as_of.timestamp())
        cutoff = stamp - (stamp - (origin or 0)) % period
    first = cutoff - (WINDOW_BARS + LOOKBACK_BARS) * period
    base = instrument.get("base_currency") or instrument["symbol"].partition("/")[0]
    # Binance 和 Gate 现货已确认返回基础币量。其它来源保留数值，未知单位用 null。
    base_volume = venue == "binance" or (venue == "gate" and kind == "spot")
    unit = (base or None) if source and base_volume else None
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
        if origin is not None and (opened - origin) % period:
            issue("timeframe_mismatch", opened)
            continue
        candle, problem = _parse_bar(opened, raw)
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


def read_window(instrument, timeframe, as_of):
    venue, kind = instrument["exchange_id"], instrument["market_type"]
    if instrument.get("api_family") != kind:
        return window_from_rows((), instrument, timeframe, as_of, source=None,
                                reasons=("unsupported_api_family",))

    # 精确产品已对齐收盘边界。默认行情让适配器按其日历检查收盘，并留一根缓冲。
    limit = WINDOW_BARS + LOOKBACK_BARS
    if venue:
        close = completed_candle_open(as_of.timestamp(), timeframe, venue, kind) + TIMEFRAMES[timeframe]
        product = dict(exchange_id=venue, market_type=kind,
                       instrument_id=instrument["instrument_id"], exact_product=True)
    else:
        close = int(as_of.timestamp())
        limit += 1
        product = {"closed_only": True}
    try:
        rows = KlineService().get_kline(
            market=instrument["market"], symbol=instrument["symbol"], timeframe=timeframe,
            limit=limit, before_time=close, **product,
        ) or []
    except Exception:
        logger.debug("Market summary upstream failed: %s %s", venue, timeframe, exc_info=True)
        return window_from_rows((), instrument, timeframe, as_of, source=None,
                                reasons=("upstream_unavailable",))

    source = "exchange_ohlcv" if venue else "default_kline_route"
    return window_from_rows(rows, instrument, timeframe, as_of,
                            source=source if rows else None,
                            fetched_at=utc_text(datetime.now(timezone.utc).timestamp()))
