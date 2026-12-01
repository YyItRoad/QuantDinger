"""真实隔离 PostgreSQL、模拟成交和交易所，验证启动失败退出及人工介入。"""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import Mock

import pytest

from app.services.strategy_command_repository import StrategyCommandRepository
from app.trade_discipline import adoption, adoption_failure as failure, exit as exits
from app.trade_plans.repository import PlanRepository
from tests.test_trade_discipline_exit import CANDIDATE, OPENED, PRODUCT, ROUND, START, runtime
from tests.test_trade_discipline_origin import source_db
from tests.test_trade_plan_app import full_app

NEXT = ROUND + timedelta(hours=1)
REGISTRATION = {"strategy_id": 42, "strategy_status": "stopped", "execution_mode": "live", "size": "0.70"}
POSITION = dict(symbol="BTC/USDT", inst_id="BTCUSDT", instrument="BTCUSDT", side="long",
                size="0.70", outcome="already_managed", management_status="registered", registrations=[REGISTRATION])
KEY = adoption.adoption_identity(901, "BTCUSDT", "long", "10")
TEMPLATES = {"long": {"source_id": 1, "source_version_id": 1, "initial_capital": 100}}
_SQL = {name: getattr(exits, name) for name in ("_write", "_read_rows", "_has_unresolved_exit", "record_quick_trade")}


def seed_failure(db, *, initial=False):
    with db.cursor() as cur:
        cur.execute("""UPDATE qd_strategies_trading SET status='stopped', execution_mode='live',
            trading_config=%s WHERE user_id=1 AND id=42""",
                    (json.dumps({"position_management": {"discipline_adoption_key": KEY}}),))
        if initial:
            cur.execute("""INSERT INTO qd_strategy_logs(strategy_id,level,message)
                VALUES(42,'error','策略已创建并登记仓位，但自动启动失败，请手动启动')""")
            key = "initial"
        else:
            cur.execute("""INSERT INTO qd_strategy_commands(strategy_id,user_id,command_type,status,idempotency_key)
                VALUES(42,1,'start','failed','position-management:start:42') RETURNING id""")
            key = str(cur.fetchone()[0])
        cur.execute("""INSERT INTO qd_strategy_notifications(user_id,strategy_id,signal_type,payload_json,created_at)
            VALUES(1,42,'discipline_start_failed',%s,%s)""",
                    (json.dumps({"_discipline_notice": {"key": f"manager:42:{key}:failed"}}), ROUND + timedelta(minutes=1)))


def test_notice_grace_and_manual_start_block(source_db):
    seed_failure(source_db)
    assert failure.read_failed_start(1, 42, ROUND + timedelta(minutes=15)) is None
    assert failure.read_failed_start(2, 42, NEXT) is None
    assert failure.read_failed_start(1, 42, NEXT)["adoption_key"] == KEY
    # 网页的兼容命令客户端可以以 user_id=0 提交，仍属于同一实例的人工介入。
    StrategyCommandRepository().enqueue(strategy_id=42, command_type="start")
    assert failure.read_failed_start(1, 42, NEXT) is None


def test_confirmed_protection_persists_across_poll_restart(source_db):
    seed_failure(source_db, initial=True)
    saved = failure.read_failed_start(1, 42, NEXT)
    assert saved["failure_key"] == "initial"
    assert failure.has_exit_order_conflict(1, saved, "long", [{"side": "SELL", "positionSide": "LONG"}])
    assert failure.read_failed_start(1, 42, NEXT + timedelta(hours=1)) is None


def test_manual_start_and_exit_claim_cannot_both_win(source_db):
    seed_failure(source_db)
    saved = failure.read_failed_start(1, 42, NEXT)
    candidate = dict(CANDIDATE, reason=failure.UNATTENDED_START_FAILURE, management_status="registered",
                     registrations=[REGISTRATION], size="0.70", start_failure=saved, plan_checks=[])
    request = exits.queue_observed_exit(user_id=1, credential_id=901, position=candidate,
                                        observed_at=NEXT, exit_from=START)
    row = exits._read_rows(1, 901, row_id=request["request_id"])[0]
    barrier = Barrier(2)

    def start():
        barrier.wait(timeout=5)
        try:
            return bool(StrategyCommandRepository().enqueue(strategy_id=42, command_type="start"))
        except RuntimeError as exc:
            assert "退出结果待确认" in str(exc)
            return False

    def claim():
        barrier.wait(timeout=5)
        return bool(exits._claim_failed_start_exit(row, row["raw_result"], "next-poll-fixture", NEXT))

    with ThreadPoolExecutor(max_workers=2) as pool:
        started, claimed = pool.submit(start), pool.submit(claim)
        assert started.result(timeout=10) != claimed.result(timeout=10)


@pytest.mark.parametrize("intervention", ["none", "manual_start", "protective_order", "changed_fill", "order_query_failed"])
def test_next_poll_and_worker_recheck_real_request(source_db, runtime, monkeypatch, intervention):
    seed_failure(source_db)
    for name, function in _SQL.items():
        monkeypatch.setattr(exits, name, function)
    monkeypatch.setattr(PlanRepository, "discipline_opening_pass", Mock(return_value={
        "passed_round": ROUND - timedelta(hours=1), "plan_id": "p", "version_id": "v",
    }))
    # 持仓与成交以模拟交易所为准，其余命令、通知、请求及事务锁使用真实隔离数据库。
    def inventory(**scope):
        return dict(scope, status="ok", exchange_id="binance", market_type="swap", environment="live",
                    positions=[POSITION])

    fills = [dict(runtime.fills[0], client_order_id="ios_fixture")]
    def evidence(*args, **kwargs):
        return dict(instrument="BTCUSDT", status="reconciled", opened_at={"long": OPENED}, product=PRODUCT, events=fills)

    for module in (failure, exits):
        monkeypatch.setattr(module, "read_account_position_inventory", inventory)
        monkeypatch.setattr(module, "read_position_evidence", evidence)
    monkeypatch.setattr(failure, "read_adoption_orders", Mock(return_value=[]))
    open_orders = Mock(return_value=[])
    monkeypatch.setattr(adoption, "_read_orders", open_orders)
    for key, value in {"TRADE_DISCIPLINE_OBSERVATION_ENABLED": "true", "TRADE_DISCIPLINE_AUTO_EXIT_ENABLED": "true",
                       "TRADE_DISCIPLINE_AUTO_ADOPT_ENABLED": "true", "TRADE_DISCIPLINE_EXIT_FROM": START.isoformat(),
                       "TRADE_DISCIPLINE_ADOPTION_FROM": START.isoformat(),
                       "TRADE_DISCIPLINE_ADOPTION_TEMPLATES_JSON": json.dumps(TEMPLATES)}.items():
        monkeypatch.setenv(key, value)

    def observe(now):
        return failure.propose_start_failure_exit(user_id=1, credential_id=901, position=POSITION, now=now,
                                                 adoption={"from": START, "templates": TEMPLATES})

    assert observe(ROUND + timedelta(minutes=20)) is None
    candidate = observe(NEXT)
    assert candidate["reason"] == failure.UNATTENDED_START_FAILURE
    def queue():
        return exits.queue_observed_exit(user_id=1, credential_id=901, position=candidate,
                                         observed_at=NEXT, exit_from=START)

    request = queue()
    assert request["status"] == "queued" and queue()["status"] == "existing"
    if intervention == "manual_start":
        StrategyCommandRepository().enqueue(strategy_id=42, command_type="start")
    elif intervention == "protective_order":
        open_orders.return_value = [{"side": "SELL", "positionSide": "LONG"}]
    elif intervention == "changed_fill":
        fills.append(dict(fills[0], action="reduce", fill_id="11", filled_at=NEXT.isoformat()))
    elif intervention == "order_query_failed":
        open_orders.side_effect = adoption.AdoptionDeferred("open_orders_unavailable")
    runtime.now = NEXT + timedelta(minutes=1)
    row = dict(user_id=1, credential_id=901, symbol=CANDIDATE["symbol"], id=request["request_id"])

    def run_worker():
        exits._process_exit(row, exit_from=START, lookback_hours=None, still_active=lambda: True)

    if intervention == "order_query_failed":
        with pytest.raises(adoption.AdoptionDeferred):
            run_worker()
    elif intervention != "none":
        run_worker()
    else:
        runtime.timeout = True
        with pytest.raises(TimeoutError):
            run_worker()
        assert len(runtime.posts) == 1 and runtime.posts[0][1] == "0.7"
        with pytest.raises(RuntimeError, match="退出结果待确认"):
            StrategyCommandRepository().enqueue(strategy_id=42, command_type="start")
        runtime.now += timedelta(minutes=1)
        run_worker()
        assert runtime.reads == [runtime.posts[0][0]] and len(runtime.posts) == 1
        return
    assert not runtime.posts


@pytest.fixture
def parameter_recovery(source_db, runtime, monkeypatch):
    """原通知和请求使用真实数据库，模型及交易所通信使用模拟结果。"""
    from app.services.llm import LLMService
    from app.trade_discipline import observation

    for name, function in _SQL.items():
        monkeypatch.setattr(exits, name, function)
    for key, value in {
            "TRADE_DISCIPLINE_AUTO_ADOPT_ENABLED": "true",
            "TRADE_DISCIPLINE_ADOPTION_FROM": START.isoformat(),
            "TRADE_DISCIPLINE_ADOPTION_TEMPLATES_JSON": json.dumps(TEMPLATES)}.items():
        monkeypatch.setenv(key, value)

    approved = {"passed_round": ROUND - timedelta(hours=1), "plan_id": "p", "version_id": "v"}
    monkeypatch.setattr(PlanRepository, "versions", Mock(return_value=[{
        "id": "v", "snapshot": {"direction": "long", "hypothesis": "回踩支撑",
                                 "analysis_timeframe": "1h", "decision_timeframe": "1h"},
    }]))
    model = Mock(return_value=json.dumps({
        "timeframe": None, "timeframe_evidence": None, "entry_reason": "回踩支撑",
        "reason_evidence": "回踩支撑", "fixed_stop_price": None, "stop_evidence": None,
    }))
    monkeypatch.setattr(LLMService, "call_llm_api", model)
    monkeypatch.setattr(adoption, "create_managed_strategy", Mock(side_effect=AssertionError("invalid plan must not adopt")))
    orders = Mock(return_value=[])
    monkeypatch.setattr(failure, "read_adoption_orders", orders)
    monkeypatch.setattr(adoption, "_read_orders", orders)
    monkeypatch.setattr(observation, "observe_account", lambda **kw: {
        "user_id": 1, "credential_id": 901, "positions": [
            dict(CANDIDATE, outcome="opening_passed", reason=None, prior_pass=approved,
                 size=runtime.qty, plan_checks=[], entry_client_ids={"1": "ios_fixture"})
        ],
    })

    def observe(now):
        scheduler = observation.HourlyDisciplineObserver(
            now=now, adoption=adoption.adoption_settings_from_env(), exit_from=START,
        )
        scheduler._observe(now, {"user_id": 1, "credential_id": 901, "manual_only": True})

    def requests():
        with source_db.cursor() as cur:
            cur.execute("SELECT id FROM qd_quick_trades WHERE user_id=1 AND source='trade_discipline' ORDER BY id")
            return [row[0] for row in cur.fetchall()]

    def worker(request_id):
        exits._process_exit(dict(user_id=1, credential_id=901, symbol=CANDIDATE["symbol"], id=request_id),
                            exit_from=START, lookback_hours=24, still_active=lambda: True)

    return observe, requests, worker, model, orders


@pytest.mark.parametrize("intervention", ["none", "manual_manager", "manual_reduce", "protective_order", "query_failed"])
def test_parameter_failure_exits_next_poll_and_rechecks_before_submission(source_db, runtime, parameter_recovery, intervention):
    observe, requests, worker, model, orders = parameter_recovery
    notice = lambda: failure.read_parameter_failure(1, 901, CANDIDATE)
    observe(ROUND)
    saved = notice()
    assert saved and saved["evidence"]["plan_version_id"] == "v"
    assert failure.read_parameter_failure(2, 901, CANDIDATE) is None
    assert failure.read_parameter_failure(1, 902, CANDIDATE) is None
    assert not requests()

    with source_db.cursor() as cur:
        cur.execute("UPDATE qd_strategy_notifications SET created_at=%s WHERE id=%s",
                    (ROUND + timedelta(minutes=1), saved["notice_id"]))
    # 模拟进程重启后反复执行同一轮，只读回原通知。
    observe(ROUND + timedelta(minutes=20))
    assert notice()["notice_id"] == saved["notice_id"]
    assert model.call_count == 1 and not requests()

    observe(NEXT)
    assert len(requests()) == 1
    request_id = requests()[0]
    observe(NEXT)
    assert requests() == [request_id]
    assert model.call_count == 1

    if intervention == "manual_manager":
        runtime.managed = "registered"
    elif intervention == "manual_reduce":
        runtime.qty = "0.50"
        runtime.fills.append(dict(runtime.fills[0], action="reduce", fill_id="11", filled_at=NEXT.isoformat()))
    elif intervention == "protective_order":
        orders.return_value = [{"side": "SELL", "positionSide": "LONG"}]
    elif intervention == "query_failed":
        orders.side_effect = adoption.AdoptionDeferred("open_orders_unavailable")

    runtime.now = NEXT + timedelta(minutes=1)
    if intervention != "none":
        if intervention == "query_failed":
            with pytest.raises(adoption.AdoptionDeferred):
                worker(request_id)
        else:
            worker(request_id)
        assert not runtime.posts
        if intervention == "protective_order":
            assert notice()["intervened"] is True
            orders.return_value = []
            observe(NEXT + timedelta(hours=1))
            assert requests() == [request_id]
        return

    runtime.timeout = True
    with pytest.raises(TimeoutError):
        worker(request_id)
    client_order_id, quantity = runtime.posts[0]
    assert str(quantity) in {"0.70", "0.7"}
    assert requests() == [request_id]
    runtime.now += timedelta(seconds=31)
    runtime.timeout = False
    worker(request_id)
    assert runtime.reads == [client_order_id]
    assert len(runtime.posts) == 1


@pytest.mark.parametrize("response", [
    TimeoutError("fixture timeout"), ValueError("fixture provider unavailable"),
    '<think>参数草稿 {"timeframe":null}</think>{"timeframe":',
    '<think>无最终结果 {"timeframe":null}', '{"error":"provider unavailable"}', '{"timeframe":null}',
    json.dumps(dict(timeframe="4h", timeframe_evidence="无法对照的引文",
                    entry_reason="回踩支撑", reason_evidence="回踩支撑", fixed_stop_price=None, stop_evidence=None)),
    json.dumps(dict(timeframe="1h", timeframe_evidence="1h", entry_reason="回踩支撑",
                    reason_evidence="无法对照的引文", fixed_stop_price=None, stop_evidence=None)),
])
def test_model_unavailable_or_incomplete_retries_without_an_exit_record(parameter_recovery, response):
    observe, requests, _, model, _ = parameter_recovery
    if isinstance(response, Exception):
        model.side_effect = response
    else:
        model.return_value = response
    for round_at in (ROUND, NEXT):
        observe(round_at)
        assert failure.read_parameter_failure(1, 901, CANDIDATE) is None
        assert not requests()
    assert model.call_count == 2
