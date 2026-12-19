"""Scheduler 合约轮询的开仓判定台账。只保存事实，提交后由原流程决定能否执行。"""
from contextlib import closing
from datetime import datetime

from psycopg2.extras import Json

from app.trade_discipline import manual
from app.trade_plans.repository import PlanRepository, public
from app.utils.db import get_db_transaction


def _lock(cur, inventory, opening, report):
    # 当前持仓行会被其他任务覆盖或删除。始终按首笔成交定位，不能拿同步时间去重。
    key = (inventory["user_id"], inventory["credential_id"], inventory["exchange_id"],
           inventory["environment"], inventory["market_type"], report["instrument"],
           report["side"], str(report["opening_fill_id"]))
    cur.execute("SET LOCAL lock_timeout = '5s'")
    cur.execute("""
        INSERT INTO qd_discipline_checks
          (user_id, credential_id, exchange_id, environment, market_type, inst_id, side,
           opening_fill_id, opening_order_id, opening_source, submitted_at, opened_at, reason)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'first_seen')
        ON CONFLICT DO NOTHING
    """, (*key, opening["order_id"], report["opening_origin"], opening.get("submitted_at"), report["opened_at"]))
    cur.execute("""
        SELECT * FROM qd_discipline_checks WHERE user_id=%s AND credential_id=%s AND exchange_id=%s
          AND environment=%s AND market_type=%s AND inst_id=%s AND side=%s AND opening_fill_id=%s
        FOR UPDATE
    """, key)
    return cur.fetchone()


def _legacy_violation(cur, inventory, report):
    # 旧请求没有环境字段，只认实盘、同账户合约、同一开仓时间和首笔成交。
    # 无人接管导致的退出不代表最初违规，不能据此推翻通过记录。
    if inventory["environment"] != "live" or inventory["exchange_id"] != "binance":
        return None
    cur.execute("""
        SELECT DISTINCT raw_result->'_discipline_exit'->>'reason' AS reason
        FROM qd_quick_trades WHERE user_id=%s AND credential_id=%s AND exchange_id='binance'
          AND market_type='swap' AND source='trade_discipline'
          AND raw_result->'_discipline_exit'->>'instrument'=%s
          AND raw_result->'_discipline_exit'->>'opening_fill_id'=%s
          AND raw_result->'_discipline_exit'->>'opened_at'=%s
          AND raw_result->'_quick_trade'->>'close_side'=%s
          AND raw_result->'_discipline_exit'->>'reason' IN ('no_plan','ema25_direction_blocked')
    """, (inventory["user_id"], inventory["credential_id"], report["instrument"],
          str(report["opening_fill_id"]), report["opened_at"], report["side"]))
    rows = cur.fetchall()
    if len(rows) > 1:
        raise ValueError("conflicting_exit_reasons")
    return rows[0]["reason"] if rows else None


def _decide(cur, inventory, opening, report, context, hours, event_id):
    # 首次判定前先找旧版凭据。旧通过保留原计划及轮次，旧违规只恢复已有事实。
    passed = PlanRepository().discipline_opening_pass(cur, context["user_id"], event_id)
    violation = _legacy_violation(cur, inventory, report)
    if passed and violation:
        return "pending", "conflicting_history"
    if passed:
        report["plan_checks"] = [dict(status="matched", plan_id=passed["plan_id"], version_id=passed["version_id"])]
        report["prior_pass"] = dict(passed)
        return "passed", "legacy_pass"
    if violation:
        return "violated", violation
    if report["opening_origin"] == "grid":
        return "exempt", "grid_strategy"
    if not opening.get("submitted_at"):
        return "pending", "order_submission_time_unavailable"
    result = manual.check_rules(inventory, opening, report, context, hours, event_id)
    if result["outcome"] == "opening_passed":
        return "passed", "rules_passed"
    if result["outcome"] == "proposed_exit":
        return "violated", result["reason"]
    return "pending", result["reason"]


def _save(cur, row, opening, report, status, reason):
    # 只保存判定依据，不复制账户配置、原单或行情报文。只有 pending 能转为终态。
    plans = report.get("plan_checks", [])
    plan = plans[0] if plans else {}
    evidence = public(dict(plan_checks=plans, ema_checks=report.get("ema_checks", [])))
    cur.execute("""
        UPDATE qd_discipline_checks SET opening_source=%s,submitted_at=COALESCE(%s,submitted_at),
          plan_id=%s, plan_version_id=%s, status=%s, reason=%s, evidence=%s,
          checked_at=CASE WHEN %s='pending' THEN NULL ELSE clock_timestamp() END
        WHERE user_id=%s AND id=%s AND status='pending'
    """, (report["opening_origin"], opening.get("submitted_at"), plan.get("plan_id"), plan.get("version_id"),
          status, reason, Json(evidence), status, row["user_id"], row["id"]))
    if cur.rowcount != 1:
        raise ValueError("opening_check_update_failed")


def assess_once(inventory, opening, report, context, other_origins, hours):
    """首笔成交确认后按行串行判定。同一开仓重启后只复核数量与归属，不重新取计划或行情。"""
    if not report.get("opening_fill_id") or inventory.get("environment") not in {"live", "demo", "testnet"}:
        return dict(report, outcome="needs_review", reason="opening_identity_unavailable")
    event_id = manual.opening_event_id(inventory, context)
    origin = report["opening_origin"]
    mixed = bool(other_origins - {origin})
    blocked = mixed or origin == "unknown" or report["evidence_status"] != "reconciled"
    with get_db_transaction() as db, closing(db.cursor()) as cur:
        row = _lock(cur, inventory, opening, report)
        if (row["opening_order_id"] != str(opening["order_id"])
                or row["opened_at"] != datetime.fromisoformat(report["opened_at"])
                or (row["submitted_at"] and opening.get("submitted_at")
                    and row["submitted_at"] != datetime.fromisoformat(opening["submitted_at"]))):
            return dict(report, outcome="needs_review", reason="opening_identity_changed")
        status, reason = row["status"], row["reason"]
        cached = status != "pending"
        if cached:
            # 已判定仍要阻止来源变化、混合敞口和回放不完整时的自动操作。
            blocked = blocked or row["opening_source"] != origin
            report.update(row["evidence"])
        else:
            if blocked:
                status, reason = "pending", "opening_or_quantity_origin_unverified"
            else:
                status, reason = _decide(cur, inventory, opening, report, context, hours, event_id)
            _save(cur, row, opening, report, status, reason)

    manual.audit("opening_check", **context, check_id=row["id"], status=status, reason=reason, cached=cached)
    report.update(check_id=row["id"], check_status=status, check_reason=reason)
    if blocked or status == "pending":
        return dict(report, outcome="notify_only" if mixed else "needs_review",
                    reason="mixed_strategy_exposure" if mixed else (reason if not cached else "opening_origin_changed"))
    if status == "exempt":
        return dict(report, outcome="skipped", reason=reason)
    # 纳入检查不改变执行权限。已管理违规和系统单违规交人工复核，避免与策略争抢仓位。
    if report["management_status"] == "registered" or origin != "manual":
        report.pop("prior_pass", None)
        outcome = "already_managed" if report["management_status"] == "registered" else "skipped"
        return dict(report, outcome="needs_review" if status == "violated" else outcome, reason=reason)
    report["manual_opening"] = True
    if status == "violated":
        if not report.get("plan_checks"):
            # 旧版只有请求时不重造计划或扩大原请求数量，交给原 Worker 回查。
            return dict(report, outcome="needs_review", reason="legacy_exit_request")
        return dict(report, outcome="proposed_exit", reason=reason, proposed_quantity=report["size"])
    return dict(report, outcome="opening_passed", _opening_pass_event_id=event_id)
