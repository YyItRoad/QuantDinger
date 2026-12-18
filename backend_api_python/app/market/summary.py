"""M01 HTTP 后端的批量只读入口。先确定调用范围和共同时间，随后各周期独立计算。"""

from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone

from app.services.market_context import (
    SUPPORTED_CRYPTO_EXCHANGE_IDS, normalize_exchange_id, parse_crypto_identifier,
)
from app.utils.logger import get_logger

from .source import TIMEFRAMES, read_window, resolve_product, utc_text, window_from_rows
from .summary_calculation import CALCULATION_CONFIG, calculate_period

PRODUCT_SELECTORS = {"exchange_id", "market_type", "asset_id", "instrument_id"}
MAX_ITEMS = 20
MAX_SERIES = 80
BATCH_WORK_TIMEOUT_S = 45
logger = get_logger(__name__)


def _text(item, key, maximum=80):
    value = item.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"invalid_{key}")
    return value.strip()


def validate_request(body, now):
    if not isinstance(body, dict) or set(body) - {"items", "as_of", "recent_bars_limit", "bar_format"}:
        raise ValueError("invalid_request")
    as_of = now
    if "as_of" in body:
        try:
            as_of = datetime.fromisoformat(_text(body, "as_of", 40).replace("Z", "+00:00"))
            if as_of.utcoffset() is None or as_of > now or as_of.timestamp() < 0:
                raise ValueError()
            as_of = as_of.astimezone(timezone.utc)
        except (ValueError, OverflowError) as exc:
            raise ValueError("invalid_as_of") from exc
    limit = body.get("recent_bars_limit", 5)
    if type(limit) is not int or not 1 <= limit <= 60:
        raise ValueError("invalid_recent_bars_limit")
    bar_format = body.get("bar_format", "objects")
    if bar_format not in ("objects", "compact"):
        raise ValueError("invalid_bar_format")
    raw_items = body.get("items")
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= MAX_ITEMS:
        raise ValueError("invalid_batch_size")
    items = []
    for raw in raw_items:
        if not isinstance(raw, dict) or set(raw) - (PRODUCT_SELECTORS | {"market", "symbol", "timeframes"}):
            raise ValueError("invalid_product")
        market = _text(raw, "market", 20) if "market" in raw else "Crypto"
        if market.lower() != "crypto":
            raise ValueError("invalid_product")
        symbol = _text(raw, "symbol")
        exchange = kind = None
        if PRODUCT_SELECTORS.intersection(raw):
            if not {"exchange_id", "market_type"} <= raw.keys():
                raise ValueError("invalid_product")
            exchange = normalize_exchange_id(_text(raw, "exchange_id", 30))
            kind = _text(raw, "market_type", 8).lower()
            if exchange not in SUPPORTED_CRYPTO_EXCHANGE_IDS or kind not in ("spot", "swap"):
                raise ValueError("invalid_product")
        periods = raw.get("timeframes")
        if (not isinstance(periods, list) or not 1 <= len(periods) <= len(TIMEFRAMES)
                or any(not isinstance(period, str) or period.upper() not in TIMEFRAMES for period in periods)):
            raise ValueError("invalid_timeframes")
        item = dict(market="Crypto", symbol=symbol, exchange_id=exchange, market_type=kind,
                    timeframes=tuple(dict.fromkeys(period.upper() for period in periods)))
        if "asset_id" in raw:
            asset_id = raw["asset_id"]
            if type(asset_id) is not int or not 1 <= asset_id < 2**63:
                raise ValueError("invalid_asset_id")
            item["asset_id"] = asset_id
        if "instrument_id" in raw:
            item["instrument_id"] = _text(raw, "instrument_id")
        items.append(item)
    if sum(len(item["timeframes"]) for item in items) > MAX_SERIES:
        raise ValueError("invalid_batch_size")
    return dict(items=items, as_of=as_of, recent_bars_limit=limit, compact=bar_format == "compact")


def _failure(item, period, options, reason, instrument=None):
    # 未核验的产品可返回固定指标键，但不对外推断日历边界或泄漏目录数据。
    window = window_from_rows((), instrument or item, period, options["as_of"], source=None, reasons=(reason,))
    data = calculate_period(window, options["recent_bars_limit"], options["compact"])
    quality = data["quality"]
    if instrument is None:
        quality.pop("expected_close_at", None)
        data["period_config"]["candle_origin_seconds"] = None
    quality["reasons"] = [reason]
    return data


def _resolution(item, allows):
    try:
        canonical, _, _ = parse_crypto_identifier(item["symbol"])
    except ValueError:
        return None, "product_identity_conflict"
    if not allows(canonical):
        return None, "instrument_forbidden"
    try:
        instrument = resolve_product(item)
    except ValueError as exc:
        return None, str(exc)
    except Exception:
        logger.exception("market_summary product lookup failed")
        return None, "catalog_unavailable"
    if not allows(instrument["symbol"]):
        return None, "instrument_forbidden"
    return instrument, None


def _coverage(statuses):
    return {"requested": len(statuses), **{status: statuses.count(status) for status in ("ok", "partial", "error")}}


def _series(instrument, period, options):
    try:
        window = read_window(instrument, period, options["as_of"])
        return calculate_period(window, options["recent_bars_limit"], options["compact"])
    except Exception:
        logger.exception("market_summary calculation failed for %s %s", instrument["instrument_id"], period)
        return _failure(instrument, period, options, "calculation_failed", instrument)


def build_summary(options, allows):
    """在请求线程完成权限核验，工作线程只读取已确认产品的公开行情。"""
    resolved, jobs, descriptors = {}, {}, []
    for item in options["items"]:
        lookup_key = tuple(item.get(field) for field in ("symbol", "exchange_id", "market_type", "asset_id", "instrument_id"))
        if lookup_key not in resolved:
            resolved[lookup_key] = _resolution(item, allows)
        instrument, reason = resolved[lookup_key]
        period_keys = {}
        if instrument:
            for period in item["timeframes"]:
                key = (instrument["market"], instrument["exchange_id"], instrument["market_type"],
                       instrument["instrument_id"] or instrument["symbol"], period)
                jobs[key] = (instrument, period)
                period_keys[period] = key
        descriptors.append((item, instrument, reason, period_keys))

    results = {}
    if jobs:
        # 独立周期的有限并发降低批次耗时，底层交易所共享原生客户端限流。
        pool = ThreadPoolExecutor(max_workers=min(4, len(jobs)), thread_name_prefix="market-summary")
        try:
            futures = {key: pool.submit(_series, *arguments, options) for key, arguments in jobs.items()}
            completed, _ = wait(futures.values(), timeout=BATCH_WORK_TIMEOUT_S)
            for key, future in futures.items():
                instrument, period = jobs[key]
                if future in completed:
                    results[key] = future.result()
                else:
                    results[key] = _failure(instrument, period, options, "batch_timeout", instrument)
        finally:
            # 取消超时批次尚未开始的任务；已开始的只读调用沿用上游超时并释放连接。
            pool.shutdown(wait=False, cancel_futures=True)

    items, product_statuses, series_statuses = [], [], []
    for index, (item, instrument, reason, period_keys) in enumerate(descriptors):
        if instrument:
            periods = {period: results[key] for period, key in period_keys.items()}
        else:
            periods = {period: _failure(item, period, options, reason) for period in item["timeframes"]}
        statuses = [value["quality"]["status"] for value in periods.values()]
        status = statuses[0] if len(set(statuses)) == 1 else "partial"
        items.append(dict(request_index=index, status=status, instrument=instrument, periods=periods))
        series_statuses.extend(statuses)
        product_statuses.append(status)
    return dict(
        schema_version=1, as_of=options["as_of"].isoformat().replace("+00:00", "Z"),
        calculation_config=CALCULATION_CONFIG, items=items,
        coverage=dict(products=_coverage(product_statuses), series=_coverage(series_statuses)),
    )
