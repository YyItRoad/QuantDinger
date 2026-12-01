"""Scheduler 识别接管参数或策略启动失败，Worker 复核原失败事实后执行退出。"""

import json
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal

from app.services.live_trading.position_management import read_account_position_inventory
from app.trade_discipline.adoption import adoption_identity, read_adoption_orders
from app.trade_discipline.position_evidence import read_position_evidence
from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)
UNATTENDED_START_FAILURE = "adoption_start_failed_unattended"
UNATTENDED_PARAMETER_FAILURE = "adoption_parameters_failed_unattended"


def _parameter_notice_key(credential_id, position):
    key = adoption_identity(credential_id, position["instrument"], position["side"], position["opening_fill_id"])
    return f"manager-parameters:{key}"


def record_parameter_failure(user_id, credential_id, position):
    from app.trade_discipline.notice_delivery import record_notice

    # 专用事件键与旧通用异常通知区分。失败通知即人工窗口的持久化凭据，
    # 同一开仓重入读取原记录，不能把后来成交覆盖到首次失败的快照里。
    evidence = {key: str(position[key]) for key in ("opening_fill_id", "last_fill_id", "opened_at")}
    evidence["quantity"] = str(position["size"])
    evidence["plan_version_id"] = str(position["approved_plan"]["version_id"])
    return record_notice(
        user_id=user_id, credential_id=credential_id, event_key=_parameter_notice_key(credential_id, position),
        kind="needs_review", symbol=position["symbol"], side=position["side"], quantity=position["size"],
        reason="plan_parameters_unavailable", plan_version_id=evidence["plan_version_id"], parameter_failure=evidence,
    )


def read_parameter_failure(user_id, credential_id, position):
    # 凭证、合约、方向和开仓成交都在键内，并单独限定通知的用户及失败类型。
    with get_db_connection() as db, closing(db.cursor()) as cur:
        cur.execute("""SELECT id, payload_json, created_at AT TIME ZONE 'UTC' AS notified_at
            FROM qd_strategy_notifications WHERE user_id=%s AND strategy_id IS NULL
            AND signal_type='discipline_needs_review'
            AND NULLIF(payload_json,'')::jsonb->'_discipline_notice'->>'key'=%s
            AND NULLIF(payload_json,'')::jsonb->'parameter_failure' IS NOT NULL
            ORDER BY id LIMIT 1""", (user_id, _parameter_notice_key(credential_id, position)))
        row = cur.fetchone()
    if row is None:
        return None
    payload = json.loads(row["payload_json"])
    return {"notice_id": row["id"], "notified_at": row["notified_at"].isoformat(),
            "evidence": payload["parameter_failure"],
            "intervened": payload["_discipline_notice"].get("adoption_exit_intervened") is True}


def parameter_failure_is_due(failure, position, now):
    if not failure or failure["intervened"]:
        return False
    # 用真实落通知时间跨轮判断。即使模型响应跨过整点，该通知实际所在轮也不发送退出。
    notified = datetime.fromisoformat(failure["notified_at"])
    current_round = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    saved = failure["evidence"]
    return (
        notified < current_round
        and all(saved.get(key) == str(position.get(key)) for key in ("opening_fill_id", "last_fill_id", "opened_at"))
        and Decimal(saved["quantity"]) == Decimal(str(position["size"]))
    )


def review_parameter_failure(report, position, now, *, exit_enabled):
    """接管轮次先读原失败通知，确认无人处理时改走 Scheduler 的原退出分支。"""
    from app.trade_discipline.manual import audit

    user_id, credential_id = report["user_id"], report["credential_id"]
    side, instrument = position["side"], position["instrument"]
    context = dict(user_id=user_id, credential_id=credential_id, instrument=instrument, side=side,
                   opening_fill_id=position["opening_fill_id"], round_at=now)
    try:
        failure = read_parameter_failure(user_id, credential_id, position)
        if failure is None:
            return
        position.update(outcome="parameter_failure_waiting", reason="plan_parameters_unavailable")
        if (not exit_enabled or not parameter_failure_is_due(failure, position, now)
                or failure["evidence"]["plan_version_id"] != str(position["approved_plan"]["version_id"])):
            return
        if has_exit_order_conflict(user_id, failure, side, read_adoption_orders(user_id, credential_id, instrument)):
            audit("parameter_failure_exit_deferred", **context, reason="open_orders_present")
            return
        position.update(outcome="proposed_exit", reason=UNATTENDED_PARAMETER_FAILURE,
                        proposed_quantity=position["size"], parameter_failure=failure)
        audit("parameter_failure_exit_due", **context, notice_id=failure["notice_id"])
    except Exception as exc:
        position.update(outcome="needs_review", reason="plan_parameters_unavailable")
        audit("parameter_failure_exit_deferred", **context, reason="recheck_unavailable", error_type=type(exc).__name__)


def failed_start(cur, user_id, strategy_id, now):
    # 已有失败通知的时间是人工窗口起点。复用原通知及命令，无需新增表或计时任务。
    # 查询所有同实例命令（包括旧客户端以 user_id=0 入队的命令），新启动或停止都能阻断。
    cur.execute("""SELECT s.trading_config->'position_management'->>'discipline_adoption_key' AS adoption_key,
               COALESCE(c.id::text,'initial') AS failure_key, n.id AS notice_id,
               n.created_at AT TIME ZONE 'UTC' AS notified_at
        FROM qd_strategies_trading s
        LEFT JOIN LATERAL (SELECT id, user_id, command_type, status, idempotency_key FROM qd_strategy_commands
            WHERE strategy_id=s.id ORDER BY id DESC LIMIT 1) c ON TRUE
        JOIN qd_strategy_notifications n ON n.user_id=s.user_id AND n.strategy_id=s.id
          AND n.signal_type='discipline_start_failed'
          AND NULLIF(n.payload_json,'')::jsonb->'_discipline_notice'->>'key'=
              concat('manager:',s.id,':',COALESCE(c.id::text,'initial'),':failed')
          AND NULLIF(n.payload_json,'')::jsonb->'_discipline_notice'->>'adoption_exit_intervened' IS NULL
        WHERE s.id=%s AND s.user_id=%s AND s.status='stopped' AND s.execution_mode='live'
          AND s.trading_config->'position_management'->>'discipline_adoption_key' IS NOT NULL
          AND (c.command_type='start' AND c.status='failed' AND c.user_id=s.user_id
                 AND c.idempotency_key=concat('position-management:start:',s.id)
               OR (c.id IS NULL AND EXISTS (SELECT 1 FROM qd_strategy_logs log
                   WHERE log.strategy_id=s.id AND log.level='error'
                     AND log.message='策略已创建并登记仓位，但自动启动失败，请手动启动')))
          AND NOT EXISTS (SELECT 1 FROM qd_strategy_commands pending WHERE pending.strategy_id=s.id
                  AND pending.status IN ('pending','processing'))
          AND NOT EXISTS (SELECT 1 FROM qd_strategy_runtime_leases lease WHERE lease.strategy_id=s.id
                  AND lease.lease_expires_at > (NOW() AT TIME ZONE 'UTC'))
          AND n.created_at < %s
        ORDER BY n.created_at, n.id LIMIT 1""",
        (strategy_id, user_id, now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0, tzinfo=None)),
    )
    row = cur.fetchone()
    if not row:
        return None
    return {"strategy_id": strategy_id, "adoption_key": row["adoption_key"], "failure_key": row["failure_key"],
            "notice_id": row["notice_id"], "notified_at": row["notified_at"].isoformat()}


def read_failed_start(user_id, strategy_id, now):
    with get_db_connection() as db, closing(db.cursor()) as cur:
        return failed_start(cur, user_id, strategy_id, now)


def stopped_registration(position):
    registrations = position.get("registrations") or []
    if position.get("management_status") != "registered" or len(registrations) != 1:
        return None
    row = registrations[0]
    if row.get("execution_mode") != "live" or row.get("strategy_status") != "stopped":
        return None
    return row if Decimal(str(row["size"])) >= Decimal(str(position["size"])) else None


def unchanged_since_failure(evidence, side, failure):
    # 人工成交、减仓或新开仓均视为已介入。用交易所时间核对，证据缺失时暂缓。
    book = [event for event in evidence["events"] if event["book"] in {"both", side}]
    return bool(book and datetime.fromisoformat(book[-1]["filled_at"]) < datetime.fromisoformat(failure["notified_at"]))


def has_exit_order_conflict(user_id, failure, side, orders):
    if not orders:
        return False
    closing_side = "SELL" if side == "long" else "BUY"
    if any(order.get("side") == closing_side and (
            order.get("positionSide") == side.upper()
            or (order.get("positionSide") == "BOTH" and
                (order.get("reduceOnly") is True or order.get("closePosition") is True))) for order in orders):
        # 看到了该方向的保护或平仓委托，保留人工介入事实。与通知投递共用原锁，
        # 避免投递进程回写旧载荷把该标志覆盖掉。其他余单只阻断本轮。
        notice_id = failure["notice_id"]
        with get_db_connection() as db, closing(db.cursor()) as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                        (f"discipline-delivery:{user_id}:{notice_id}",))
            cur.execute("""UPDATE qd_strategy_notifications SET payload_json=jsonb_set(
                payload_json::jsonb,'{_discipline_notice,adoption_exit_intervened}','true'::jsonb)::text
                WHERE id=%s AND user_id=%s AND strategy_id IS NOT DISTINCT FROM %s AND signal_type=%s""",
                        (notice_id, user_id, failure.get("strategy_id"),
                         "discipline_start_failed" if "strategy_id" in failure else "discipline_needs_review"))
            db.commit()
    return True


def propose_start_failure_exit(*, user_id, credential_id, position, now, adoption):
    """从正常已登记分支筛选原纪律实例；保护单或任一冲突委托都会阻断退出。"""
    if position["outcome"] != "already_managed" or position["side"] not in adoption["templates"]:
        return None
    registration = stopped_registration(position)
    if registration is None:
        return None
    from app.trade_discipline.manual import audit
    from app.trade_discipline.observation import _observe_position

    instrument, side = position["instrument"], position["side"]
    context = dict(user_id=user_id, credential_id=credential_id, instrument=instrument, side=side, round_at=now)
    try:
        failure = read_failed_start(user_id, registration["strategy_id"], now)
        if not failure:
            return None
        inventory = read_account_position_inventory(user_id=user_id, credential_id=credential_id, market_type="swap")
        if inventory["status"] != "ok" or inventory["exchange_id"] != "binance":
            return None
        matches = [row for row in inventory["positions"] if row.get("inst_id") == instrument and row["side"] == side]
        if len(matches) != 1 or stopped_registration(matches[0]) != registration:
            return None
        evidence = read_position_evidence(inventory, instrument, verify_current=True)
        if evidence["status"] != "reconciled" or not unchanged_since_failure(evidence, side, failure):
            return None
        # 仅重新核对来源和原开仓通过记录。这里不重新判计划与 EMA，也不让普通已管理仓位进入纪律。
        current = _observe_position(dict(inventory, require_opening_pass=True),
                                    dict(matches[0], management_status="unregistered"), evidence, now, None,
                                    manual_only=True)
        if (current["outcome"] != "opening_passed" or not current.get("prior_pass")
                or datetime.fromisoformat(current["opened_at"]) < adoption["from"]
                or adoption_identity(credential_id, instrument, side, current["opening_fill_id"]) != failure["adoption_key"]):
            return None
        if has_exit_order_conflict(user_id, failure, side, read_adoption_orders(user_id, credential_id, instrument)):
            audit("adoption_failure_exit_deferred", **context, reason="open_orders_present")
            return None
        audit("adoption_failure_exit_due", **context, strategy_id=registration["strategy_id"],
              opening_fill_id=current["opening_fill_id"], notice_id=failure["notice_id"])
        current.pop("prior_pass")
        return dict(current, outcome="proposed_exit", reason=UNATTENDED_START_FAILURE,
                    proposed_quantity=current["size"], management_status="registered", start_failure=failure)
    except Exception as exc:
        audit("adoption_failure_exit_deferred", **context, reason="recheck_unavailable", error_type=type(exc).__name__)
        return None
