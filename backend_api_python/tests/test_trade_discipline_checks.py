"""隔离 PostgreSQL 验证首次判定、重启复用、并发及账户隔离，禁止真实交易。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from app.trade_discipline import manual, observation
from tests.test_trade_plan_app import full_app

NOW = datetime(2026, 12, 19, 10, tzinfo=timezone.utc)
TIME = NOW.isoformat()
PLAN = dict(status="matched", plan_id=str(uuid4()), version_id=str(uuid4()), submitted_at=TIME, order_id="101")


def run(fill="11", managed=False, **changes):
    inventory = dict(user_id=1, credential_id=9, exchange_id="binance", market_type="swap",
                     environment="live", record_checks=True)
    inventory.update(changes)
    position = dict(symbol="BTC/USDT", side="long", size=1,
                    management_status="registered" if managed else "unregistered")
    event = dict(order_id="101", action="open", side="buy", filled_at=TIME, book="both",
                 submitted_at=TIME, fill_id=fill, client_order_id="ios_im_fixture")
    evidence = dict(status="reconciled", opened_at={"long": TIME}, instrument="BTCUSDT", events=[event])
    return observation._observe_position(inventory, position, evidence, NOW, 24, manual_only=True)


def test_no_repeat_and_reopen(full_app, monkeypatch):
    db = full_app[1]
    sql = (Path(__file__).parents[1] / "migrations/20261220_discipline_checks.sql").read_text()
    with db.cursor() as cur:
        cur.execute("DROP TABLE qd_discipline_checks")
        cur.execute(sql)
    monkeypatch.setattr(manual, "opening_order_origin", Mock(return_value="manual"))
    plans = Mock(return_value=[PLAN])
    ema = Mock(return_value=[dict(status="allowed")])
    monkeypatch.setattr(observation, "check_plans", plans)
    monkeypatch.setattr(observation, "check_ema", ema)
    with ThreadPoolExecutor(2) as pool:
        a, b = list(pool.map(run, ["11", "11"]))
    assert a["check_id"] == b["check_id"]
    manual.apply_poll_window({}, a, NOW, adoption=None)
    with db.cursor() as cur:
        cur.execute(sql)
        cur.execute("SELECT status,checked_at,plan_version_id FROM qd_discipline_checks")
        status, stamp, version = cur.fetchone()
        assert status == "passed" and stamp and str(version) == PLAN["version_id"]
    assert run(managed=True)["outcome"] == "already_managed"
    assert plans.call_count == ema.call_count == 1
    plans.return_value = [dict(status="no_plan", submitted_at=TIME, order_id="101")]
    assert run("12")["outcome"] == "proposed_exit"
    assert run("12")["check_status"] == "violated"
    assert run("12", managed=True)["outcome"] == "needs_review"
    assert run(user_id=2)["check_status"] == "violated"
    assert run(credential_id=10)["check_status"] == "violated"
    assert run(environment="demo")["check_status"] == "violated"
    assert plans.call_count == 5 and ema.call_count == 1


def test_pending_exempt_system_and_managed(full_app, monkeypatch):
    origin = Mock(return_value="unknown")
    monkeypatch.setattr(manual, "opening_order_origin", origin)
    plans = Mock(return_value=[dict(status="unavailable")])
    monkeypatch.setattr(observation, "check_plans", plans)
    assert run()["check_status"] == "pending"
    origin.return_value = "grid"
    assert run()["check_status"] == "exempt"
    plans.assert_not_called()
    origin.return_value = "system"
    assert run("12")["check_status"] == "pending"
    plans.return_value = [dict(status="no_plan", submitted_at=TIME, order_id="101")]
    assert run("12")["check_status"] == "violated"
    assert run("12")["outcome"] == "needs_review"
    origin.return_value = "manual"
    assert run("13", managed=True)["check_status"] == "violated"
    origin.return_value = "strategy"
    assert run("14")["check_status"] == "violated"
    assert plans.call_count == 4


def test_legacy_pass_and_exit_are_not_rejudged(full_app, monkeypatch):
    from app.trade_plans.repository import PlanRepository

    monkeypatch.setattr(manual, "opening_order_origin", Mock(return_value="manual"))
    rules = Mock(side_effect=AssertionError("历史判定不得重查"))
    monkeypatch.setattr(manual, "check_rules", rules)
    old = Mock(return_value=dict(plan_id=PLAN["plan_id"], version_id=PLAN["version_id"], passed_round=NOW))
    monkeypatch.setattr(PlanRepository, "discipline_opening_pass", old)
    assert run()["prior_pass"]["passed_round"] == NOW
    old.return_value = None
    assert run()["check_status"] == "passed"
    with full_app[1].cursor() as cur:
        from psycopg2.extras import Json
        raw = {"_discipline_exit": dict(reason="no_plan", opening_fill_id="12", opened_at=TIME,
                                        instrument="BTCUSDT"), "_quick_trade": {"close_side": "long"}}
        cur.execute("""INSERT INTO qd_quick_trades
            (user_id,credential_id,exchange_id,market_type,symbol,side,source,status,raw_result)
            VALUES (1,9,'binance','swap','BTC/USDT','sell','trade_discipline','sent',%s)""", (Json(raw),))
    assert run("12")["check_status"] == "violated"
    assert run("12")["outcome"] == "needs_review"
    rules.assert_not_called()
