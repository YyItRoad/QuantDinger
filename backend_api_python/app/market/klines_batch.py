"""批量标准 K 线。Agent 请求线程核验权限，工作线程调用现有行情服务。"""

from concurrent.futures import ThreadPoolExecutor, wait

from app.utils.logger import get_logger

MAX_ITEMS = 20
MAX_TOTAL_BARS = 10_000
MAX_ITEM_BARS = 2_000
DEFAULT_LIMIT = 300
WAIT_SECONDS = 45
BAR_COLUMNS = ("time", "open", "high", "low", "close", "volume")
PRODUCT_FIELDS = ("exchange_id", "market_type", "asset_id", "instrument_id")
logger = get_logger(__name__)


def _limit(item):
    value = item.get("limit", DEFAULT_LIMIT)
    return value if type(value) is int and 1 <= value <= MAX_ITEM_BARS else None


def validate_request(body):
    if not isinstance(body, dict) or set(body) - {"items", "bar_format"}:
        raise ValueError("invalid_request")
    items = body.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise ValueError("invalid_batch_size")
    bar_format = body.get("bar_format", "objects")
    if bar_format not in ("objects", "compact"):
        raise ValueError("invalid_bar_format")
    # 按请求项计算预算，重复项在响应中仍会出现多次。
    if sum(_limit(item) or 0 for item in items if isinstance(item, dict)) > MAX_TOTAL_BARS:
        raise ValueError("batch_bar_limit_exceeded")
    return items, bar_format


def _parse_item(item):
    fields = {"market", "symbol", "timeframe", "limit", "before_time", *PRODUCT_FIELDS}
    if not isinstance(item, dict) or set(item) - fields:
        raise ValueError("invalid_item")
    parsed = {}
    for field in ("market", "symbol", "timeframe"):
        value = item.get(field, "1D" if field == "timeframe" else None)
        if not isinstance(value, str) or not value.strip():
            raise ValueError("invalid_item")
        parsed[field] = value.strip()
    limit = _limit(item)
    before_time = item.get("before_time")
    if limit is None or ("before_time" in item and
                         (type(before_time) is not int or not 0 < before_time < 253402300800)):
        raise ValueError("invalid_item")
    for field in PRODUCT_FIELDS:
        if field not in item:
            continue
        value = item[field]
        if field == "asset_id":
            if type(value) is not int:
                raise ValueError("invalid_product")
        elif not isinstance(value, str):
            raise ValueError("invalid_product")
    return dict(**parsed, limit=limit, before_time=before_time)


def _read(fetch, params):
    try:
        return fetch(**params) or [], None
    except Exception:
        logger.exception("Batch K-lines read failed for %s %s", params["market"], params["symbol"])
        return [], "upstream_unavailable"


def _fetch_jobs(jobs, fetch):
    if not jobs:
        return {}
    pool = ThreadPoolExecutor(max_workers=min(4, len(jobs)), thread_name_prefix="klines-batch")
    try:
        futures = {key: pool.submit(_read, fetch, params) for key, params in jobs.items()}
        completed, _ = wait(futures.values(), timeout=WAIT_SECONDS)
        return {
            key: future.result() if future in completed else ([], "batch_timeout")
            for key, future in futures.items()
        }
    finally:
        # 未开始的读取可取消，进行中的调用沿用已有行情源的超时。
        pool.shutdown(wait=False, cancel_futures=True)


def build_batch(items, bar_format, *, allow_market, allow_instrument, resolve, fetch):
    jobs, descriptors = {}, []
    for item in items:
        key, metadata, reason = None, {}, None
        try:
            params = _parse_item(item)
            market, symbol, timeframe = (params[field] for field in ("market", "symbol", "timeframe"))
            metadata = dict(market=market, symbol=symbol, timeframe=timeframe)
            if not allow_market(market):
                reason = "market_forbidden"
            elif not allow_instrument(symbol):
                reason = "instrument_forbidden"
            else:
                # 与单查共用产品解析。权限拒绝时不会查目录或提交行情任务。
                try:
                    timeframe, product, identity = resolve(market, symbol, timeframe, item)
                except ValueError:
                    reason = "invalid_product"
                except Exception:
                    logger.exception("Batch K-lines product lookup failed")
                    reason = "catalog_unavailable"
                else:
                    params.update(product, timeframe=timeframe)
                    metadata.update(identity, timeframe=timeframe)
                    key = tuple(sorted(params.items()))
                    jobs.setdefault(key, params)
        except ValueError as exc:
            reason = str(exc)
        descriptors.append((key, metadata, reason))

    results = _fetch_jobs(jobs, fetch)
    output = []
    coverage = dict(requested=len(items), ok=0, empty=0, error=0)
    for index, (key, metadata, reason) in enumerate(descriptors):
        rows, reason = results[key] if key is not None else ([], reason)
        status = "error" if reason else ("ok" if rows else "empty")
        entry = dict(request_index=index, status=status, count=len(rows), **metadata)
        if bar_format == "compact":
            entry["klines"] = {"columns": BAR_COLUMNS, "rows": [[row.get(field) for field in BAR_COLUMNS] for row in rows]}
        else:
            entry["klines"] = rows
        if reason:
            entry["error"] = {"code": reason}
        elif rows and "instrument_id" in metadata:
            entry["source"] = "exchange_ohlcv"
        coverage[status] += 1
        output.append(entry)
    return {"items": output, "coverage": coverage}
