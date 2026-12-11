"""Agent 快捷平仓的提交记录与断线处理，供现有 Quick Trade 平仓入口调用。"""

from app.services.pending_orders.error_classification import classify_exchange_order_error


def prepare_agent_close_record(
    record_trade, *, ledger_fields, client_order_id, position_side, close_scope, close_size,
    actual_close_size, status_close_size, exchange_config, resolved_product, limit_price,
):
    """在已有执行锁内先落台账，跨进程重放时可凭客户端订单号识别原单。"""
    submission = {
        "client_order_id": client_order_id,
        "exchange_id": ledger_fields["exchange_id"],
        "symbol": ledger_fields["symbol"],
        "market_type": ledger_fields["market_type"],
        "position_side": position_side,
        "close_scope": close_scope,
        "requested_size": close_size or actual_close_size,
        "submitted_size": status_close_size,
        "filled_size": None,
        "avg_price": None,
        "remaining_size": None,
        "close_complete": None,
    }
    # 网关过期重占用时只回读已落库的提交意图。该记录存在即禁止再次送单。
    pending_metadata = {
        "is_close": True, "close_side": position_side, "close_scope": close_scope,
        "client_order_id": client_order_id, "requested_base_qty": actual_close_size,
        "executable_base_qty": status_close_size,
        "agent_requested_size": submission["requested_size"],
        "margin_mode": exchange_config.get("margin_mode"),
        "instrument_id": (resolved_product or {}).get("instrument_id"),
    }
    record_id = record_trade(
        **ledger_fields, amount=0, price=limit_price,
        status="submission_unknown", exchange_order_id="", filled=0, avg_price=0, error_msg="",
        raw_result={"_quick_trade": pending_metadata}, client_order_id=client_order_id,
    )
    return submission, pending_metadata, record_id


def record_agent_close_failure(
    record_trade, exc, *, ledger_fields, limit_price, record_id, submission, pending_metadata,
    exchange_order_id, filled, avg_fill, sending,
):
    """保留 ACK 或明确拒单证据，提交结果不明时交给原单回查。"""
    if exchange_order_id:
        # 已收到 ACK 时保留订单号，原有对账器可继续核验状态及成交。
        record_trade(
            **ledger_fields, amount=0, price=limit_price, status="submitted",
            exchange_order_id=exchange_order_id, filled=filled, avg_price=avg_fill,
            error_msg="", raw_result={"_quick_trade": pending_metadata},
            client_order_id=submission["client_order_id"], record_id=record_id,
        )
    if sending:
        category = classify_exchange_order_error(exc)["category"]
        # 只有已知的交易所或本地校验拒绝才结案。连接中断与无法分类的异常保留未知。
        if category not in {"transport", "exchange_rejected"}:
            saved = record_trade(
                **ledger_fields, amount=0, price=limit_price, status="failed",
                exchange_order_id="", filled=0, avg_price=0, error_msg=category,
                raw_result={"_quick_trade": pending_metadata}, client_order_id=submission["client_order_id"],
                record_id=record_id,
            )
            if saved:
                return {
                    "code": 1, "msg": "Close order rejected",
                    "data": {**submission, "trade_id": record_id, "exchange_order_id": None,
                             "status": "failed", "reason": category},
                }, 200
    return unknown_close_result(record_id, submission, exchange_order_id)


def unknown_close_result(record_id, submission, exchange_order_id=""):
    return {
        "code": 1, "msg": "Close submission outcome is unknown; check the original order",
        "data": {**submission, "trade_id": record_id, "exchange_order_id": exchange_order_id or None,
                 "status": "submission_unknown"},
    }, 202
