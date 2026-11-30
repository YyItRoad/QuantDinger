"""Queue a confirmed discipline exit and reconcile its original Quick Trade request."""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlsplit

from app.services.exchange_execution import resolve_exchange_config
from app.services.live_trading.binance import BinanceFuturesClient
from app.services.live_trading.execution_lock import TradeExecutionBusy, trade_execution_key, trade_execution_lock
from app.services.live_trading.factory import create_client
from app.trade_discipline.position_evidence import read_position_evidence
from app.services.live_trading.position_management import _management_leg_lock, read_account_position_inventory
from app.services.live_trading.symbols import to_binance_futures_symbol
from app.services.quick_trade.history import record_quick_trade
from app.services.quick_trade.orders import quick_order_status, submit_market_close
from app.services.settings.capabilities import is_live_trading_enabled
from app.services.strategy_command_repository import lock_strategy_command
from app.trade_discipline.adoption_failure import (
    UNATTENDED_PARAMETER_FAILURE, UNATTENDED_START_FAILURE, failed_start, has_exit_order_conflict,
    parameter_failure_is_due, read_failed_start, read_parameter_failure, stopped_registration, unchanged_since_failure,
)
from app.trade_discipline.observation import _next_hour, _observe_position
from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)
_SOURCE = "trade_discipline"
_QUEUED = "discipline_queued"
_SENT = "discipline_sent"
_SCOPE = "source = 'trade_discipline' AND (raw_result->'_discipline_exit'->>'key') IS NOT NULL"
_TERMINAL = {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}


def exit_start_from_env():
    if any(os.getenv(name, "").strip().lower() not in {"1", "true", "yes", "on"}
           for name in ("TRADE_DISCIPLINE_OBSERVATION_ENABLED", "TRADE_DISCIPLINE_AUTO_EXIT_ENABLED")):
        return None
    try:
        start = datetime.fromisoformat(os.getenv("TRADE_DISCIPLINE_EXIT_FROM", ""))
        if start.utcoffset() is not None:
            return start
    except ValueError:
        pass
    logger.error("Trade discipline auto exit requires a timezone-aware TRADE_DISCIPLINE_EXIT_FROM")
    return None


def _write(sql, params):
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(sql, params)
        row = cur.fetchone()
        db.commit()
        cur.close()
        return dict(row) if row else None


def queue_observed_exit(*, user_id, credential_id, position, observed_at, exit_from):
    # 只有手动归属、未管理、成交可核对且明确违规的仓位才允许登记退出请求。
    reason = position.get("reason")
    manual = position.get("manual_opening") is True
    start_failure = position.get("start_failure") if reason == UNATTENDED_START_FAILURE else None
    parameter_failure = position.get("parameter_failure") if reason == UNATTENDED_PARAMETER_FAILURE else None
    management = "registered" if start_failure else "unregistered"
    if (not manual or position.get("outcome") != "proposed_exit"
            or (not start_failure and not parameter_failure and reason not in {"no_plan", "ema25_direction_blocked"})
            or position.get("management_status") != management
            or position.get("evidence_status") != "reconciled"
            or not position.get("opening_fill_id") or not position.get("last_fill_id")):
        return {"status": "deferred", "reason": "attribution_unconfirmed"}
    if datetime.fromisoformat(position["opened_at"]) < exit_from:
        return {"status": "deferred", "reason": "opened_before_exit_enabled"}

    plan_checks = position.get("plan_checks") or []
    expected_plan = "matched" if reason == "ema25_direction_blocked" else "no_plan"
    if not start_failure and not parameter_failure and (
            not plan_checks or any(plan["status"] != expected_plan or not plan.get("submitted_at") for plan in plan_checks)):
        return {"status": "deferred", "reason": "plan_evidence_unavailable"}
    if start_failure:
        registration = stopped_registration(position)
        if (not registration or registration["strategy_id"] != start_failure["strategy_id"]
                or read_failed_start(user_id, registration["strategy_id"], observed_at) != start_failure):
            return {"status": "deferred", "reason": "adoption_failure_changed"}
    # 参数失败尚无管理实例。登记前重读原专用通知，核对跨轮及原仓位快照，
    # 与已有管理实例的启动失败分支使用各自的失败凭据。
    if parameter_failure and (
            read_parameter_failure(user_id, credential_id, position) != parameter_failure
            or not parameter_failure_is_due(parameter_failure, position, observed_at)):
        return {"status": "deferred", "reason": "adoption_failure_changed"}
    side, instrument = position["side"], position["instrument"]
    # 退出使用回放已经确认的产品。登记前核对币对仍对应相同的原生交易所合约。
    product = position.get("product") or {}
    symbol = product.get("symbol", "")
    if (side not in {"long", "short"} or product.get("instrument_id") != instrument
            or not product.get("settlement_ccy") or product.get("market_type") != "swap"
            or to_binance_futures_symbol(symbol) != instrument):
        return {"status": "deferred", "reason": "unsupported_position"}
    cap = Decimal(str(position["proposed_quantity"]))
    if not cap.is_finite() or cap <= 0:
        return {"status": "deferred", "reason": "invalid_quantity"}
    key = hashlib.sha256(
        f'{user_id}|{credential_id}|{instrument}|{side}|{position["opening_fill_id"]}|{position["last_fill_id"]}'.encode()
    ).hexdigest()
    # 本轮请求在下一整点过期，同一开仓成交与尾笔成交用同一键去重。
    meta = {name: position[name] for name in ("opened_at", "opening_fill_id", "last_fill_id", "instrument")}
    # 原开仓及加仓的完整客户端号码随现有请求 JSON 持久化，不新增字段或来源表。
    meta["entry_client_ids"] = position.get("entry_client_ids", {})
    if start_failure:
        meta["start_failure"] = start_failure
    if parameter_failure:
        meta["parameter_failure"] = parameter_failure
    meta.update(key=key, cap=str(cap), manual_opening=manual, reason=reason, expires_at=int(_next_hour(observed_at).timestamp()),
                entry_order_times={str(plan["order_id"]): plan["submitted_at"] for plan in plan_checks})
    payload = {"_discipline_exit": meta, "_quick_trade": {"is_close": True, "close_side": side}}
    row = _write(
        f"""INSERT INTO qd_quick_trades
            (user_id, credential_id, exchange_id, market_type, symbol, side, source, status, raw_result)
            VALUES (%s, %s, 'binance', 'swap', %s, %s, '{_SOURCE}', '{_QUEUED}', %s::jsonb)
            ON CONFLICT (user_id, credential_id, (raw_result->'_discipline_exit'->>'key')) WHERE {_SCOPE}
            DO UPDATE SET status = '{_QUEUED}',
                client_order_id = CASE WHEN qd_quick_trades.status = '{_QUEUED}'
                    THEN qd_quick_trades.client_order_id ELSE '' END,
                exchange_order_id = CASE WHEN qd_quick_trades.status = '{_QUEUED}'
                    THEN qd_quick_trades.exchange_order_id ELSE '' END,
                raw_result = jsonb_set(EXCLUDED.raw_result, '{{_discipline_exit}}',
                    EXCLUDED.raw_result->'_discipline_exit' || jsonb_build_object(
                        'submit_attempt', COALESCE((qd_quick_trades.raw_result->'_discipline_exit'->>'submit_attempt')::int,0)
                            + CASE WHEN qd_quick_trades.status = '{_QUEUED}' THEN 0 ELSE 1 END,
                        'attempt_history', COALESCE(qd_quick_trades.raw_result->'_discipline_exit'->'attempt_history','[]'::jsonb)
                            || CASE WHEN qd_quick_trades.status = '{_QUEUED}' THEN '[]'::jsonb
                               ELSE jsonb_build_array(jsonb_build_object(
                                   'client_order_id', qd_quick_trades.client_order_id,
                                   'exchange_order_id', qd_quick_trades.exchange_order_id,
                                   'status', qd_quick_trades.raw_result->>'status',
                                   'filled', qd_quick_trades.filled_amount)) END))
            WHERE (qd_quick_trades.status = '{_QUEUED}' OR (
                    qd_quick_trades.status IN ('cancelled', 'failed') AND qd_quick_trades.filled_amount = 0
                    AND qd_quick_trades.raw_result->>'status' IN ('CANCELED','EXPIRED','EXPIRED_IN_MATCH','REJECTED')
                    AND COALESCE(qd_quick_trades.client_order_id,'') <> ''
                    AND COALESCE(qd_quick_trades.exchange_order_id,'') <> ''))
              AND (qd_quick_trades.raw_result->'_discipline_exit'->>'expires_at')::bigint
                   < (EXCLUDED.raw_result->'_discipline_exit'->>'expires_at')::bigint
            RETURNING id, status""",
        (user_id, credential_id, symbol, "sell" if side == "long" else "buy",
         json.dumps(payload)),
    )
    return {"status": "queued", "request_id": row["id"]} if row else {"status": "existing", "key": key}


def _read_rows(user_id, credential_id, *, row_id=None):
    where = "id = %s" if row_id is not None else f"""
        (status = '{_SENT}' OR (status = '{_QUEUED}'
            AND (raw_result->'_discipline_exit'->>'expires_at')::bigint > EXTRACT(EPOCH FROM NOW())))
        AND COALESCE((raw_result->'_discipline_exit'->>'checked_at')::bigint, 0) <= EXTRACT(EPOCH FROM NOW()) - 30"""
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"""SELECT * FROM qd_quick_trades WHERE user_id = %s AND credential_id = %s AND {_SCOPE}
                AND {where}
                ORDER BY COALESCE((raw_result->'_discipline_exit'->>'checked_at')::bigint, 0), id
                LIMIT 4""",
            (user_id, credential_id, row_id) if row_id is not None else (user_id, credential_id),
        )
        rows = [dict(row) for row in cur.fetchall()]
        cur.close()
        return rows


def _has_unresolved_exit(row):
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"""SELECT id FROM qd_quick_trades WHERE {_SCOPE}
                AND user_id = %s AND credential_id = %s AND symbol = %s AND side = %s AND status = '{_SENT}' LIMIT 1""",
            (row["user_id"], row["credential_id"], row["symbol"], row["side"]),
        )
        found = bool(cur.fetchone())
        cur.close()
        return found


def _update_request(row, payload, *, status, client_order_id="", cursor=None):
    expires_at = payload["_discipline_exit"]["expires_at"]
    sql = f"""UPDATE qd_quick_trades SET status = %s, raw_result = %s::jsonb, client_order_id = %s
            WHERE id = %s AND user_id = %s AND credential_id = %s AND status = %s AND {_SCOPE}
                AND (raw_result->'_discipline_exit'->>'expires_at')::bigint = %s
            RETURNING *"""
    params = (status, json.dumps(payload), client_order_id or row["client_order_id"],
              row["id"], row["user_id"], row["credential_id"], row["status"], expires_at)
    if cursor is None:
        return _write(sql, params)
    cursor.execute(sql, params)
    updated = cursor.fetchone()
    return dict(updated) if updated else None


def _claim_failed_start_exit(row, payload, client_order_id, now):
    failure = payload["_discipline_exit"]["start_failure"]
    # 与原启动命令入队共用事务锁。先入队的人工命令取消本次资格；先领取退出则通过
    # 原快捷请求的 sent 状态阻止人工启动。事务提交后才访问交易所，不占用连接发单。
    with get_db_connection() as db, closing(db.cursor()) as cur:
        lock_strategy_command(cur, failure["strategy_id"])
        if failed_start(cur, row["user_id"], failure["strategy_id"], now) != failure:
            return None
        tracked = _update_request(row, payload, status=_SENT, client_order_id=client_order_id, cursor=cur)
        db.commit()
        return tracked


def _fresh_cap(row, meta, side, now, lookback_hours):
    inventory = read_account_position_inventory(user_id=row["user_id"], credential_id=row["credential_id"])
    if inventory["status"] != "ok" or inventory["exchange_id"] != "binance":
        return None
    matches = [position for position in inventory["positions"]
               if position["side"] == side and position.get("inst_id") == meta["instrument"]]
    if len(matches) != 1:
        return None
    position = matches[0]
    failure = meta.get("start_failure") if meta.get("reason") == UNATTENDED_START_FAILURE else None
    if failure:
        registration = stopped_registration(position)
        if (not registration or registration["strategy_id"] != failure["strategy_id"]
                or read_failed_start(row["user_id"], registration["strategy_id"], now) != failure):
            return None
        # 只有明确失败的原登记允许进入既有的手动开仓证据核对。实际管理状态不改写。
        position = dict(position, management_status="unregistered")
    elif meta.get("reason") == UNATTENDED_START_FAILURE or position["management_status"] != "unregistered":
        return None
    manual = meta.get("manual_opening") is True
    evidence = read_position_evidence(inventory, meta["instrument"], verify_current=True)
    if evidence["status"] != "reconciled" or (failure and not unchanged_since_failure(evidence, side, failure)):
        return None
    # 只把已保存的下单时间回填给相同的交易所订单号，防止套用到新订单。
    order_times = meta["entry_order_times"]
    client_ids = meta.get("entry_client_ids", {})
    evidence = dict(evidence, events=[dict(event, submitted_at=order_times.get(str(event["order_id"])),
                                         client_order_id=client_ids.get(str(event["order_id"]), ""))
                                      for event in evidence["events"]])
    current = _observe_position(dict(inventory, exit_recheck=True, discipline_exit=meta), position, evidence,
                                now, lookback_hours, include_ema=False, manual_only=manual)
    if (current["outcome"] != "proposed_exit" or (manual and current.get("reason") != meta.get("reason"))
            or any(current[name] != meta[name] for name in ("opening_fill_id", "opened_at"))):
        return None
    if meta.get("reason") == UNATTENDED_PARAMETER_FAILURE:
        # 人工减仓等修改也视为介入，参数失败的退出范围要求完整保留原尾笔和数量。
        failure = meta.get("parameter_failure")
        if (read_parameter_failure(row["user_id"], row["credential_id"], current) != failure
                or not parameter_failure_is_due(failure, current, now)):
            return None
    book = [event for event in evidence["events"] if event["book"] in {"both", side}]
    observed_index = next((index for index, event in enumerate(book)
                           if event["fill_id"] == meta["last_fill_id"]), None)
    # 观察之后只允许发生减仓。遇到加仓、反手或证据断裂时撤回本轮执行资格。
    if observed_index is None or any(event["action"] != "reduce" for event in book[observed_index + 1:]):
        return None
    return min(Decimal(meta["cap"]), Decimal(str(current["proposed_quantity"])))


def _save_order(row, raw):
    payload = row["raw_result"]
    meta = payload["_discipline_exit"]
    native_status = raw.get("status")
    close_side = payload["_quick_trade"]["close_side"].upper()
    reduce_only = raw.get("positionSide") == close_side or (
        raw.get("positionSide") == "BOTH" and raw.get("reduceOnly") is True
    )
    if (not reduce_only or raw.get("clientOrderId") != row["client_order_id"]
            or raw.get("symbol") != meta["instrument"] or raw.get("side") != row["side"].upper()
            or not raw.get("orderId")
            or native_status not in _TERMINAL | {"NEW", "PARTIALLY_FILLED"}):
        return
    filled = Decimal(str(raw["executedQty"]))
    price = Decimal(str(raw["avgPrice"]))
    requested = Decimal(meta["submitted_qty"])
    if (Decimal(str(raw["origQty"])) != requested or not filled.is_finite() or not price.is_finite()
            or not Decimal(str(row["filled_amount"] or 0)) <= filled <= requested or price < 0
            or (native_status == "FILLED" and filled != requested)
            or (native_status == "PARTIALLY_FILLED" and not 0 < filled < requested)):
        return
    # Keep ownership with this reconciler until authoritative terminal evidence.
    terminal = native_status in _TERMINAL
    # Store the fields used for evidence without copying the full exchange response.
    payload = {name: raw[name] for name in ("orderId", "symbol", "side", "positionSide", "reduceOnly",
                                           "origQty", "executedQty", "avgPrice", "status", "time", "updateTime")
               if name in raw} | {"_discipline_exit": meta, "_quick_trade": payload["_quick_trade"]}
    payload["_quick_trade"].update(exchange_status=native_status, executable_base_qty=float(requested),
                                   fee_status="pending")
    if not terminal:
        # The execution stream binds only after the original request is terminal.
        saved = _write(
            f"""UPDATE qd_quick_trades SET raw_result = %s::jsonb,
                    filled_amount = %s, avg_fill_price = %s, exchange_order_id = %s
                WHERE id = %s AND user_id = %s AND credential_id = %s AND status = '{_SENT}' AND {_SCOPE}
                RETURNING id""",
            (json.dumps(payload), filled, price, str(raw["orderId"]), row["id"], row["user_id"], row["credential_id"]),
        )
        if saved:
            from app.trade_discipline.notifications import notify_exit_request

            notify_exit_request(row["user_id"], row["credential_id"], row["id"])
        return
    status = quick_order_status(requested_qty=float(requested), filled_qty=float(filled), exchange_status=native_status)
    trade_id = record_quick_trade(
        user_id=row["user_id"], credential_id=row["credential_id"], exchange_id="binance",
        symbol=row["symbol"], side=row["side"], order_type="market", amount=float(requested * price),
        price=float(price), leverage=1, market_type="swap", tp_price=0, sl_price=0, status=status,
        exchange_order_id=str(raw["orderId"]), filled=float(filled), avg_price=float(price), error_msg="",
        source=_SOURCE, raw_result=payload, client_order_id=row["client_order_id"], record_id=row["id"],
        connection_factory=get_db_connection, logger=logger,
    )
    if trade_id:
        from app.trade_discipline.notifications import notify_exit_request
        from app.trade_discipline.manual import audit

        notify_exit_request(row["user_id"], row["credential_id"], trade_id)
        audit("exit_reconciled", user_id=row["user_id"], credential_id=row["credential_id"],
              instrument=meta["instrument"], side=payload["_quick_trade"]["close_side"],
              request_id=trade_id, client_order_id=row["client_order_id"], status=status, filled=filled)


def _process_exit(row, *, exit_from, lookback_hours, still_active):
    user_id, credential_id, symbol = row["user_id"], row["credential_id"], row["symbol"]
    key = trade_execution_key(user_id=user_id, credential_id=credential_id, market_type="swap", symbol=symbol)
    with trade_execution_lock(key, timeout_sec=0):
        current = _read_rows(user_id, credential_id, row_id=row["id"])
        if not current or not still_active():
            return
        row = current[0]
        if row["status"] not in {_SENT, _QUEUED}:
            return
        from app.trade_discipline.manual import audit

        context = dict(user_id=user_id, credential_id=credential_id, symbol=symbol, request_id=row["id"])
        payload = row["raw_result"]
        meta = payload["_discipline_exit"]
        side = payload["_quick_trade"]["close_side"]
        now = datetime.now(timezone.utc)
        if now.timestamp() < meta.get("checked_at", 0) + 30:
            return
        if row["status"] == _QUEUED and now.timestamp() >= meta["expires_at"]:
            return
        meta["checked_at"] = int(now.timestamp())
        row = _update_request(row, payload, status=row["status"])
        if not row:
            return
        if (row["status"] == _QUEUED
                and (exit_from is None or not is_live_trading_enabled() or not meta.get("manual_opening")
                     or datetime.fromisoformat(meta["opened_at"]) < exit_from or _has_unresolved_exit(row))):
            return
        cfg = resolve_exchange_config({"credential_id": credential_id}, user_id=user_id)
        client = create_client(cfg, market_type="swap")
        if not isinstance(client, BinanceFuturesClient):
            return
        client.timeout_sec = min(client.timeout_sec, 6.0)
        # 币安凭证换密钥时创建新凭证。原用户、凭证和无鉴权信息的接口地址共同限定回查范围。
        endpoint = urlsplit(client.base_url)
        account_scope = [user_id, credential_id, endpoint.scheme, endpoint.hostname, endpoint.port, endpoint.path]
        # 已提交状态进入回查分支。即使上次请求超时，也继续按原号查结果。
        if row["status"] == _SENT:
            if meta.get("account_scope") == account_scope:
                audit("exit_lookup", **context, client_order_id=row["client_order_id"])
                try:
                    raw = client.get_order(symbol=meta["instrument"], client_order_id=row["client_order_id"])
                except Exception:
                    # 本地提交记录不能证明请求是否已抵达交易所。失败时保留原号继续
                    # 回查，并通知人工，不能因查不到就生成另一笔平仓单。
                    from app.trade_discipline.notifications import notify_unconfirmed_exit

                    notify_unconfirmed_exit(row)
                    raise
                _save_order(row, raw)
            else:
                audit("exit_deferred", **context, reason="exit_account_scope_unverified")
            return
        # 提交使用快捷交易币对，回查使用原生合约。提交前再次确认两者始终指向同一合约。
        if to_binance_futures_symbol(symbol) != meta["instrument"]:
            audit("exit_deferred", **context, reason="exit_product_mismatch")
            return
        with _management_leg_lock(credential_id=credential_id, market_type="swap", symbol=symbol, side=side):
            # 发送退出请求前复核当前仓位和归属，数量上限以本次核对结果为准。
            cap = _fresh_cap(row, meta, side, now, lookback_hours)
            if cap is None or cap <= 0:
                audit("exit_deferred", **context, reason="live_recheck_failed")
                return
            if not client.get_symbol_filters(symbol=symbol):
                return
            quantity, _ = client._normalize_quantity(symbol=symbol, quantity=float(cap), for_market=True)
            if not 0 < quantity <= cap or client.get_dual_side_position() is None:
                return
            failed_start_exit = meta.get("reason") == UNATTENDED_START_FAILURE
            failed_adoption_exit = failed_start_exit or meta.get("reason") == UNATTENDED_PARAMETER_FAILURE
            if failed_adoption_exit:
                from app.trade_discipline.adoption import _read_orders, adoption_identity, adoption_settings_from_env

                settings = adoption_settings_from_env()
                failure = meta["start_failure"] if failed_start_exit else meta["parameter_failure"]
                if (not settings or side not in settings["templates"] or datetime.fromisoformat(meta["opened_at"]) < settings["from"]
                        or (failed_start_exit and adoption_identity(credential_id, meta["instrument"], side, meta["opening_fill_id"]) != failure["adoption_key"])
                        or has_exit_order_conflict(user_id, failure, side, _read_orders(client, meta["instrument"]))):
                    reason = ("start_failure_scope_or_orders_changed" if failed_start_exit
                              else "parameter_failure_scope_or_orders_changed")
                    audit("exit_deferred", **context, reason=reason)
                    return
            def authorized():
                return (still_active() and is_live_trading_enabled() and exit_start_from_env() is not None
                        and (not failed_adoption_exit or adoption_settings_from_env() is not None)
                        and datetime.now(timezone.utc).timestamp() < meta["expires_at"])

            if not authorized():
                return
            client.strict_market_close_guard = authorized
            now = datetime.now(timezone.utc)
            # 请求发出前先保存客户端订单号，超时或重启后按原订单号回查。
            attempt = int(meta.get("submit_attempt", 0))
            prefix = f"qde{attempt}_" if attempt else "qde"
            client_order_id = client._format_client_order_id(f"{prefix}{meta['key']}")
            meta.update(submitted_qty=str(quantity), checked_at=int(now.timestamp()), account_scope=account_scope)
            tracked = (_claim_failed_start_exit(row, payload, client_order_id, now) if failed_start_exit
                       else _update_request(row, payload, status=_SENT, client_order_id=client_order_id))
            if tracked and authorized():
                audit("exit_submit", **context, client_order_id=client_order_id, quantity=quantity,
                      reason=meta.get("reason"))
                result = submit_market_close(client=client, position_side=side, symbol=symbol,
                                             amount=float(quantity), market_type="swap", exchange_config=cfg,
                                             client_order_id=client_order_id)
                _save_order(tracked, result.raw)


def process_discipline_exits(*, still_active):
    exit_from = exit_start_from_env()
    # 开关约束新提交，已经发出的请求仍由原 Worker 回查并更新本地状态。
    if os.getenv("TRADE_DISCIPLINE_MARKET_TYPE", "swap").strip().lower() != "swap":
        return
    try:
        user_id = int(os.getenv("TRADE_DISCIPLINE_USER_ID", ""))
        lookback = os.getenv("TRADE_DISCIPLINE_PLAN_LOOKBACK_HOURS")
        lookback_hours = int(lookback) if lookback else None
        if user_id <= 0 or (lookback_hours is not None and lookback_hours <= 0):
            return
    except ValueError:
        return
    from app.services.live_trading.position_management import list_position_inventory_accounts

    for account in list_position_inventory_accounts(user_id=user_id):
        if not still_active():
            break
        try:
            _process_account_exits(user_id, int(account["id"]), exit_from, lookback_hours, still_active)
        except Exception:
            logger.warning("Discipline exit account read failed user=%s credential=%s", user_id, account["id"])


def _process_account_exits(user_id, credential_id, exit_from, lookback_hours, still_active):
    for row in _read_rows(user_id, credential_id):
        if not still_active():
            break
        try:
            _process_exit(row, exit_from=exit_from, lookback_hours=lookback_hours, still_active=still_active)
        except TradeExecutionBusy:
            continue
        except Exception:
            logger.warning("Discipline exit awaiting verification request_id=%s", row["id"])
