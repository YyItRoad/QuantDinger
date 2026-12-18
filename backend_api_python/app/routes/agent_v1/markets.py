"""Read-class market data endpoints."""
from __future__ import annotations

import math
import re

from app.config.data_sources import CryptoPublicConfig
from app.market.klines_batch import build_batch, validate_request as validate_kline_batch
from app.services.kline import KlineService
from app.services.market.assets import search_market_assets
from app.services.market.product_catalog import get_catalog_product
from app.services.market_context import (
    CRYPTO_MARKET_TYPES, SUPPORTED_CRYPTO_EXCHANGE_IDS, normalize_exchange_id, parse_crypto_identifier,
)
from app.utils.agent_auth import (
    SCOPE_R, agent_required, instrument_allowed, market_allowed,
)
from app.utils.logger import get_logger
from app.utils.market_visibility import is_market_visible
from flask import request

from . import agent_v1_bp
from ._helpers import clip_int, envelope, error

logger = get_logger(__name__)
_kline_service = KlineService()


_MARKETS = [
    {"value": "USStock",  "label": "US Stocks"},
    {"value": "CNStock",  "label": "China A-shares"},
    {"value": "HKStock",  "label": "HK Stocks"},
    {"value": "Crypto",   "label": "Crypto"},
    {"value": "Forex",    "label": "Forex"},
    {"value": "Futures",  "label": "Futures"},
    {"value": "MOEX",     "label": "MOEX"},
]


@agent_v1_bp.route("/markets", methods=["GET"])
@agent_required(SCOPE_R)
def list_markets():
    """List markets the calling token is allowed to query.

    Filtering is the intersection of three rules:
      1. The token's ``markets`` allowlist (set per credential).
      2. Per-deployment visibility (``ENABLED_MARKETS`` / legacy ``SHOW_*``),
         resolved by :func:`app.utils.market_visibility.is_market_visible` so
         the Agent API stays in lock-step with the watchlist picker.
    """
    visible = [
        m for m in _MARKETS
        if market_allowed(m["value"]) and is_market_visible(m["value"])
    ]
    return envelope(visible)


@agent_v1_bp.route("/markets/<market>/symbols", methods=["GET"])
@agent_required(SCOPE_R)
def market_symbols(market: str):
    """Search symbols within a market.

    Query params:
        keyword: substring/code to match (case-insensitive)
        limit:   1..100 (default 20)
    """
    if not market_allowed(market):
        return error(403, f"Market not allowed for this token: {market}", http=403)

    keyword = (request.args.get("keyword") or "").strip().upper()
    limit = clip_int(request.args.get("limit"), default=20, lo=1, hi=100)

    # MCP 仍使用同一个 Agent 入口。目录一次返回资产身份和可用产品，不让客户端猜 ID。
    assets = search_market_assets(
        market=market, keyword=keyword, limit=limit,
        include_products=True, hot_only=not keyword,
    )
    return envelope([asset for asset in assets if instrument_allowed(asset["symbol"])])


def _market_data_product(market: str, symbol: str, args=None) -> tuple[dict, dict]:
    """Agent 行情入口共用的产品解析。只读目录，完成身份确认后才请求行情。"""
    if args is None:
        args = request.args
    if not any(key in args for key in ("exchange_id", "market_type", "asset_id", "instrument_id")):
        return {}, {}

    exchange_id = normalize_exchange_id(args.get("exchange_id"))
    market_type = (args.get("market_type") or "").strip().lower()
    if market.lower() != "crypto" or not exchange_id or not market_type:
        raise ValueError("exchange_id and market_type must be supplied together for Crypto")
    if exchange_id not in SUPPORTED_CRYPTO_EXCHANGE_IDS:
        raise ValueError("Unsupported crypto exchange_id")
    if market_type not in CRYPTO_MARKET_TYPES:
        raise ValueError("market_type must be spot or swap")
    product = {"exchange_id": exchange_id, "market_type": market_type}

    asset_id = 0
    if "asset_id" in args:
        value = str(args["asset_id"]).strip()
        if not re.fullmatch(r"[0-9]{1,19}", value) or not 0 < int(value) < 2**63:
            raise ValueError("asset_id must be a positive integer")
        asset_id = int(value)
    instrument_id = (args.get("instrument_id") or "").strip()
    if "instrument_id" in args and not instrument_id:
        raise ValueError("instrument_id must not be empty")

    canonical, symbol_market_type, symbol_exchange = parse_crypto_identifier(symbol)
    if symbol_exchange and symbol_exchange != exchange_id:
        raise ValueError("marketData.cryptoExchangeConflict")
    pair = symbol.lower().removeprefix("crypto:").split("@", 1)[0]
    if (symbol_market_type and symbol_market_type != market_type) or (":" in pair and market_type != "swap"):
        raise ValueError("marketData.cryptoProductConflict")
    try:
        row = get_catalog_product(
            market="Crypto", symbol=canonical, asset_id=asset_id, instrument_id=instrument_id,
            require_unique=True, **product,
        )
    except ValueError:
        raise
    except Exception:
        # 老式交易所查询此前不依赖目录服务。目录故障时只允许它继续读取无身份声明的行情。
        if asset_id or instrument_id:
            raise
        logger.warning("Catalog unavailable for market data on %s:%s", exchange_id, canonical, exc_info=True)
        return product, {}
    # 原有指定交易所的请求可以读到目录尚未同步的代码。只有已确认的原生合约才回显来源。
    if not row or row["api_family"] != market_type or not row["instrument_id"]:
        if asset_id or instrument_id:
            raise ValueError("market.assetProductNotFound" if not row else "marketData.exactProductUnsupported")
        return product, {}

    identity = {key: row[key] for key in (
        "asset_id", "exchange_id", "market_type", "instrument_id", "settle_currency", "api_family",
    )}
    return {"symbol": canonical, "instrument_id": row["instrument_id"], "exact_product": True, **product}, identity


def _kline_product(market, symbol, timeframe, args=None):
    product, identity = _market_data_product(market, symbol, args)
    if product:
        # 显式产品查询拒绝不支持的周期，避免底层静默回退为日线。
        supported = {key.lower(): key for key in CryptoPublicConfig.TIMEFRAME_MAP}
        timeframe = supported.get(timeframe.lower())
        if timeframe is None:
            raise ValueError("Unsupported crypto timeframe")
    return timeframe, product, identity


@agent_v1_bp.route("/klines", methods=["GET"])
@agent_required(SCOPE_R)
def klines():
    """OHLCV bars.

    Query params:
        market, symbol     (required)
        timeframe          (default 1D)
        limit              1..2000 (default 300)
        before_time        unix seconds (optional, for backwards pagination)
        exchange_id        optional Crypto exchange, paired with market_type
        market_type        optional Crypto product (spot or swap), paired with exchange_id
        asset_id, instrument_id  optional exact catalog identity
    """
    market = (request.args.get("market") or "").strip()
    symbol = (request.args.get("symbol") or "").strip()
    timeframe = (request.args.get("timeframe") or "1D").strip()
    limit = clip_int(request.args.get("limit"), default=300, lo=1, hi=2000)
    before_raw = request.args.get("before_time") or request.args.get("beforeTime")

    if not market or not symbol:
        return error(400, "market and symbol are required")
    if not market_allowed(market):
        return error(403, f"Market not allowed: {market}", http=403)
    if not instrument_allowed(symbol):
        return error(403, f"Instrument not allowed: {symbol}", http=403)

    before_time = None
    if before_raw:
        try:
            before_time = int(before_raw)
        except Exception:
            return error(400, "before_time must be unix seconds")

    try:
        try:
            timeframe, product, identity = _kline_product(market, symbol, timeframe)
        except ValueError as exc:
            return error(400, str(exc))
        rows = _kline_service.get_kline(
            market=market,
            timeframe=timeframe,
            limit=limit,
            before_time=before_time,
            **{"symbol": symbol, **product},
        ) or []
    except Exception as exc:
        logger.error(f"agent_v1/klines failed: {exc}", exc_info=True)
        return error(500, "kline fetch failed", details=str(exc), retriable=True, http=502)

    return envelope({
        "market": market,
        "symbol": symbol,
        "timeframe": timeframe,
        "count": len(rows),
        "klines": rows,
        **identity,
        **({"source": "exchange_ohlcv"} if identity and rows else {}),
    })


@agent_v1_bp.route("/klines/batch", methods=["POST"])
@agent_required(SCOPE_R)
def klines_batch():
    # POST 只用于承载多个现有 K 线查询，继续沿用 Agent 的只读权限和审计。
    if request.content_length and request.content_length > 32768:
        return error(413, "request_too_large", http=413)
    try:
        items, bar_format = validate_kline_batch(request.get_json(silent=True))
    except ValueError as exc:
        return error(400, str(exc))
    return envelope(build_batch(
        items, bar_format, allow_market=market_allowed, allow_instrument=instrument_allowed,
        resolve=_kline_product, fetch=_kline_service.get_kline,
    ))


@agent_v1_bp.route("/price", methods=["GET"])
@agent_required(SCOPE_R)
def price():
    """Latest price for a symbol."""
    market = (request.args.get("market") or "").strip()
    symbol = (request.args.get("symbol") or "").strip()
    if not market or not symbol:
        return error(400, "market and symbol are required")
    if not market_allowed(market):
        return error(403, f"Market not allowed: {market}", http=403)
    if not instrument_allowed(symbol):
        return error(403, f"Instrument not allowed: {symbol}", http=403)
    try:
        try:
            product, identity = _market_data_product(market, symbol)
        except ValueError as exc:
            return error(400, str(exc))
        quote = _kline_service.get_realtime_price(market=market, **{"symbol": symbol, **product}) or {}
        close = float(quote.get("price") or 0)
        if not math.isfinite(close) or close <= 0:
            return error(503, "brokerAccounts.quoteUnavailable", retriable=True, http=503)
        source = str(quote.get("source") or "unknown")
        return envelope({
            "market": market,
            "symbol": symbol,
            "price": close,
            "source": source,
            "quote_type": "historical" if source == "kline_1d" else "latest_available",
            "timestamp": quote.get("timestamp"),
            "raw": quote,
            **identity,
        })
    except Exception as exc:
        logger.error(f"agent_v1/price failed: {exc}", exc_info=True)
        return error(500, "price fetch failed", details=str(exc), retriable=True, http=502)
