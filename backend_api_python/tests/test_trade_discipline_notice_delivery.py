"""使用真实隔离 PostgreSQL 核对通知事实、租户、并发与逐渠道恢复。"""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.trade_discipline import notifications
from app.trade_discipline.notice_delivery import record_notice, deliver_notice, publish_pending_notices, _delivery_result, _display_number, _display_event_time
from app.services.signal_notifier import SignalNotifier
from app.services.notifications.email_templates import _catalog, strategy_messages
from tests.test_trade_discipline_origin import source_db
from tests.test_trade_plan_app import full_app


@pytest.fixture
def notice_db(source_db):
    with source_db.cursor() as cur:
        cur.execute("""UPDATE qd_users SET notification_settings=%s WHERE id=1""", (json.dumps({
            "language": "zh-CN", "default_channels": ["browser", "webhook", "email"],
            "webhook_url": "https://example.invalid/fixture", "webhook_token": "fixture-secret-never-in-notice",
            "email": "fixture@example.invalid",
        }),))
    return source_db


def create_notice(uid=1, key="fixture-close"):
    return record_notice(user_id=uid, event_key=key, kind="exit_filled", symbol="TRX/USDC",
                         credential_id=901, request_id=701, filled=Decimal("82"), price=Decimal("0.30"))


@pytest.mark.parametrize("error,reason,code", [
    ("vendor_310000:安全设置：关键词不匹配 private-response-token", "keyword_rejected", "vendor_310000"),
    ("vendor_19021:signature invalid private-response-token", "signature_rejected", "vendor_19021"),
    ("http_401:private-response-token", "provider_rejected", "http_401"),
    ("http_503:private-response-token", "provider_rejected", "http_503"),
    ("connection_error:https://private-response-token", "connection_failed", None),
    ("timeout", "timeout", None),
    ("missing_SMTP_HOST", "provider_configuration_missing", None),
    ("webhook_private_address_blocked", "target_security_rejected", None),
    ("webhook_host_unresolvable", "target_dns_failed", None),
    ("vendor_private-response-token:unknown", "delivery_failed_or_unknown", None),
    ("http_401-private-response-token", "delivery_failed_or_unknown", None),
])
def test_provider_failure_is_actionable_without_persisting_private_response(error, reason, code):
    saved = _delivery_result({"ok": False, "error": error})
    assert saved["diagnostic"] == reason and saved.get("provider_code") == code
    assert "private-response-token" not in json.dumps(saved)


def read_notice(db, notice_id):
    with db.cursor() as cur:
        cur.execute("SELECT user_id,payload_json FROM qd_strategy_notifications WHERE id=%s", (notice_id,))
        uid, raw = cur.fetchone()
    return uid, json.loads(raw)


@pytest.mark.parametrize("value,expected", [
    (Decimal("82.000000000000000000"), "82"), ("100.00000000", "100"),
    (Decimal("0.300000000000000000"), "0.3"), ("0.000000010000000000", "0.00000001"),
    ("0.123456789123456789", "0.123456789123456789"), ("1E-18", "0.000000000000000001"),
    ("10000000000000000000.000000001", "10000000000000000000.000000001"),
    ("-0.00000000", "0"), ("unavailable", "unavailable"),
])
def test_display_numbers_preserve_significant_digits_without_zero_padding(value, expected):
    assert _display_number(value) == expected


@pytest.mark.parametrize("value,expected", [
    ("2026-11-28T16:05:06Z", "2026-11-29 00:05:06"),
    ("2026-11-28T16:05:06.123456+00:00", "2026-11-29 00:05:06"),
    ("2026-11-29T00:05:06.123456+08:00", "2026-11-29 00:05:06"),
    ("2026-11-28T11:05:06-05:00", "2026-11-29 00:05:06"),
    ("2026-11-28 16:05:06.123456", "2026-11-29 00:05:06"),
    (datetime(2026, 11, 28, 16, 5, 6, tzinfo=timezone.utc), "2026-11-29 00:05:06"),
    (datetime(2026, 11, 28, 16, 5, 6), "2026-11-29 00:05:06"),
    (datetime(2026, 11, 28, 16, 5, 6, tzinfo=timezone.utc).timestamp(), "2026-11-29 00:05:06"),
    (datetime(2026, 11, 28, 16, 5, 6, tzinfo=timezone.utc).timestamp() * 1000, "2026-11-29 00:05:06"),
    ("invalid-time", "invalid-time"),
])
def test_event_time_is_fixed_utc8_seconds_independent_of_machine_timezone(monkeypatch, value, expected):
    # 原数据库会话固定 UTC；容器 TZ 不能令无时区数据库时间多加或少加八小时。
    monkeypatch.delenv("DB_NAIVE_TIMESTAMP_TZ", raising=False)
    for machine_tz in ("UTC", "Asia/Shanghai", "America/New_York"):
        monkeypatch.setenv("TZ", machine_tz)
        assert _display_event_time(value) == expected


def test_saved_chinese_preference_localizes_actual_body_without_changing_fill_evidence(notice_db):
    occurred = "2026-11-28T16:05:06.123456+00:00"
    notice_id = record_notice(user_id=1, event_key="chinese-close", kind="exit_filled", symbol="TRX/USDC",
                             credential_id=901, request_id=701, quantity="82.000000000000000000",
                             filled=Decimal("82.000000000000000000"), price=Decimal("0.300000000000000000"),
                             side="short", reason="no_plan", exchange_status="FILLED", recovered=True,
                             occurred_at=occurred)
    _, raw = read_notice(notice_db, notice_id)
    assert "纪律退出已全部成交" in raw["title"]
    for detail in ("品种: TRX/USDC", "方向: 空头", "处理数量: 82", "已成交数量: 82", "成交均价: 0.3",
                   "交易所状态: 已成交", "原因: 下单时没有匹配的有效计划", "记录类型: 恢复补记",
                   "请求号: 701", "事件时间: 2026-11-29 00:05:06"):
        assert detail in raw["message"]
    assert "0.300000" not in raw["display"]["plain"] and "82.000000" not in raw["display"]["plain"]
    assert raw["filled"] == "82.000000000000000000" and raw["price"] == "0.300000000000000000"
    assert raw["exchange_status"] == "FILLED" and raw["side"] == "short" and raw["reason"] == "no_plan"
    assert raw["occurred_at"] == occurred and raw["request_id"] == 701
    assert raw["_discipline_notice"]["language"] == "zh-CN"


def test_other_users_explicit_notification_language_remains_effective(notice_db):
    with notice_db.cursor() as cur:
        cur.execute("UPDATE qd_users SET notification_settings=%s WHERE id=2",
                    (json.dumps({"language": "en-US", "default_channels": ["browser"]}),))
    notice_id = create_notice(uid=2)
    _, raw = read_notice(notice_db, notice_id)
    assert "Discipline exit filled" in raw["title"] and "Filled quantity: 82" in raw["message"]
    assert raw["_discipline_notice"]["language"] == "en-US"


def make_due(db, notice_id):
    with db.cursor() as cur:
        cur.execute("""UPDATE qd_strategy_notifications SET payload_json=jsonb_set(payload_json::jsonb,
            '{_discipline_notice,next_at}','0'::jsonb)::text WHERE id=%s""", (notice_id,))


def test_concurrent_business_event_creates_one_record_without_secrets(notice_db):
    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(lambda _: create_notice(), range(2)))
    assert ids[0] == ids[1] and ids[0]
    uid, raw = read_notice(notice_db, ids[0])
    assert uid == 1 and raw["filled"] == "82"
    assert raw["title"] == strategy_messages("zh-CN")["discipline"]["events"]["exit_filled"]
    assert "fixture-secret" not in json.dumps(raw)
    assert "example.invalid" not in json.dumps(raw)
    with notice_db.cursor() as cur:
        cur.execute("SELECT count(*) FROM qd_strategy_notifications")
        assert cur.fetchone()[0] == 1


@pytest.mark.parametrize("locale", list(_catalog("strategy_stop_messages.json")))
def test_discipline_events_use_existing_dynamic_brand_in_every_locale(monkeypatch, locale):
    monkeypatch.setenv("BRAND_APP_NAME", "Fixture Brand")
    events = strategy_messages(locale)["discipline"]["events"]
    assert events and all(title.startswith("Fixture Brand | ") for title in events.values())
    monkeypatch.setenv("BRAND_APP_NAME", "Another Brand")
    assert all(title.startswith("Another Brand | ")
               for title in strategy_messages(locale)["discipline"]["events"].values())


@pytest.mark.parametrize("legacy_unbranded", [False, True])
def test_dingtalk_keyword_gate_uses_existing_brand_and_records_vendor_rejection(notice_db, monkeypatch, legacy_unbranded):
    from app.services import signal_notifier

    monkeypatch.setenv("BRAND_APP_NAME", "Fixture Brand")
    with notice_db.cursor() as cur:
        cur.execute("UPDATE qd_users SET notification_settings=%s WHERE id=1", (json.dumps({
            "language": "zh-CN", "default_channels": ["webhook"],
            "webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=fixture-only",
        }),))
    monkeypatch.setattr(signal_notifier, "_validate_outbound_http_url", lambda url: (url, ""))
    sent = []

    def post(url, *, json, **kwargs):
        text = json["text"]["content"]
        sent.append(text)
        return SimpleNamespace(status_code=200, text=(
            '{"errcode":0}' if "Fixture Brand" in text else
            '{"errcode":310000,"errmsg":"安全设置：关键词不匹配 private-response-token"}'))

    monkeypatch.setattr(signal_notifier.requests, "post", post)
    notice_id = create_notice()
    if legacy_unbranded:
        _, payload = read_notice(notice_db, notice_id)
        payload["display"]["plain"] = payload["display"]["plain"].replace("Fixture Brand | ", "", 1)
        with notice_db.cursor() as cur:
            cur.execute("UPDATE qd_strategy_notifications SET payload_json=%s WHERE id=%s",
                        (json.dumps(payload), notice_id))
    result = deliver_notice(1, notice_id)
    _, saved = read_notice(notice_db, notice_id)
    assert len(sent) == 1 and "TRX/USDC" in sent[0]
    assert result["status"] == ("pending" if legacy_unbranded else "delivered")
    details = saved["_discipline_notice"]["results"]["webhook"]
    if legacy_unbranded:
        assert details["diagnostic"] == "keyword_rejected" and details["provider_code"] == "vendor_310000"
    else:
        assert details["ok"] is True and saved["_discipline_notice"]["delivered"] == ["webhook"]
    assert "private-response-token" not in json.dumps(saved)


def test_wrong_user_cannot_deliver_another_users_notice(notice_db, monkeypatch):
    notice_id = create_notice(uid=2)
    monkeypatch.setattr(SignalNotifier, "_deliver_channels", lambda *a, **k: pytest.fail("跨用户发送"))
    assert deliver_notice(1, notice_id)["status"] == "missing"
    assert read_notice(notice_db, notice_id)[0] == 2


def test_partial_channel_failure_retries_only_failed_channel(notice_db, monkeypatch):
    calls = []

    def transport(self, **kwargs):
        channel = kwargs["channels"][0]
        calls.append(channel)
        return {channel: {"ok": channel != "email" or calls.count("email") > 1,
                          "error": "fixture-secret-must-not-be-persisted"}}

    monkeypatch.setattr(SignalNotifier, "_deliver_channels", transport)
    notice_id = create_notice()
    assert deliver_notice(1, notice_id)["status"] == "pending"
    make_due(notice_db, notice_id)
    assert deliver_notice(1, notice_id)["status"] == "delivered"
    assert deliver_notice(1, notice_id)["status"] == "delivered"
    assert calls == ["webhook", "email", "email"]
    raw = read_notice(notice_db, notice_id)[1]
    assert raw["_discipline_notice"]["results"]["webhook"]["ok"] is True
    assert "fixture-secret" not in json.dumps(raw)


def test_delivery_has_retry_limit_and_preserves_in_app_record(notice_db, monkeypatch):
    calls = []
    monkeypatch.setattr(SignalNotifier, "_deliver_channels", lambda self, **kw:
                        calls.extend(kw["channels"]) or {kw["channels"][0]: {"ok": False}})
    notice_id = create_notice()
    for expected in ["pending", "pending", "failed", "failed"]:
        make_due(notice_db, notice_id)
        assert deliver_notice(1, notice_id)["status"] == expected
    assert calls.count("webhook") == 3 and calls.count("email") == 3
    assert read_notice(notice_db, notice_id)[1]["_discipline_notice"]["attempts"] == 3


def test_channel_opt_out_before_delivery_is_respected(notice_db, monkeypatch):
    notice_id = create_notice()
    with notice_db.cursor() as cur:
        cur.execute("UPDATE qd_users SET notification_settings='{}' WHERE id=1")
    monkeypatch.setattr(SignalNotifier, "_deliver_channels", lambda *a, **k: pytest.fail("退出订阅后仍发送"))
    assert deliver_notice(1, notice_id)["status"] == "skipped"
    assert read_notice(notice_db, notice_id)[1]["_discipline_notice"]["delivered"] == []


def test_legacy_unknown_notice_is_reused_for_external_channels(notice_db):
    old_id = None
    with notice_db.cursor() as cur:
        cur.execute("""INSERT INTO qd_strategy_notifications(user_id,symbol,signal_type,payload_json)
            VALUES(1,'TRX/USDC','discipline_exit_unconfirmed','{"request_id":"701"}') RETURNING id""")
        old_id = cur.fetchone()[0]
    notifications.notify_unconfirmed_exit(dict(user_id=1, credential_id=901, id=701, symbol="TRX/USDC"))
    with notice_db.cursor() as cur:
        cur.execute("SELECT count(*) FROM qd_strategy_notifications")
        assert cur.fetchone()[0] == 1
    assert read_notice(notice_db, old_id)[1]["_discipline_notice"]["channels"] == ["webhook", "email"]


def add_exit(db, state="FILLED", filled="82", credential=901):
    raw = {"status": state, "orderId": 123, "symbol": "TRXUSDC",
           "_discipline_exit": {"instrument": "TRXUSDC", "submit_attempt": 0,
                                "submitted_qty": "82", "reason": "no_plan"},
           "_quick_trade": {"close_side": "short"}}
    with db.cursor() as cur:
        cur.execute("""INSERT INTO qd_quick_trades(user_id,credential_id,exchange_id,symbol,side,market_type,
            status,exchange_order_id,filled_amount,avg_fill_price,source,raw_result)
            VALUES(1,%s,'binance','TRX/USDC','buy','swap',%s,'123',%s,0.30,'trade_discipline',%s::jsonb) RETURNING id""",
                    (credential, "filled" if state == "FILLED" else "cancelled", filled, json.dumps(raw)))
        return cur.fetchone()[0]


@pytest.mark.parametrize("state,filled,kind", [("FILLED", "82", "exit_filled"),
                                             ("CANCELED", "40", "exit_partial"),
                                             ("EXPIRED", "0", "exit_failed")])
def test_restart_recovers_confirmed_result_once_without_resubmitting(notice_db, monkeypatch, state, filled, kind):
    from app.trade_discipline import exit as exit_module

    monkeypatch.setenv("TRADE_DISCIPLINE_USER_ID", "1")
    monkeypatch.setattr(notifications, "publish_pending_notices", lambda *a, **k: None)
    monkeypatch.setattr(exit_module, "submit_market_close", lambda *a, **k: pytest.fail("通知恢复重新下单"))
    request_id = add_exit(notice_db, state, filled)
    for _ in range(2):
        notifications.process_discipline_notices(still_active=lambda: True)
    with notice_db.cursor() as cur:
        cur.execute("SELECT signal_type,payload_json FROM qd_strategy_notifications")
        rows = cur.fetchall()
        cur.execute("SELECT raw_result->'_discipline_exit'->>'notice_marker' FROM qd_quick_trades WHERE id=%s", (request_id,))
        assert cur.fetchone()[0]
    assert len(rows) == 1 and rows[0][0] == f"discipline_{kind}"
    assert json.loads(rows[0][1])["recovered"] is True
    assert json.loads(rows[0][1])["request_id"] == request_id


def test_upgraded_fill_precision_does_not_starve_later_recovery_batches(notice_db, monkeypatch):
    monkeypatch.setenv("TRADE_DISCIPLINE_USER_ID", "1")
    monkeypatch.setattr(notifications, "publish_pending_notices", lambda *a, **k: None)
    with notice_db.cursor() as cur:
        # 与已有 20260916_fill_accounting 迁移后的生产列类型一致。
        cur.execute("ALTER TABLE qd_quick_trades ALTER COLUMN filled_amount TYPE NUMERIC(38,18)")
    amount = "0.123456789123456789"
    ids = [add_exit(notice_db, filled=amount) for _ in range(12)]
    for _ in range(3):
        notifications.process_discipline_notices(still_active=lambda: True)
    with notice_db.cursor() as cur:
        cur.execute("SELECT payload_json FROM qd_strategy_notifications ORDER BY id")
        payloads = [json.loads(row[0]) for row in cur.fetchall()]
        cur.execute("SELECT raw_result->'_discipline_exit'->>'notice_marker' FROM qd_quick_trades ORDER BY id")
        markers = [row[0] for row in cur.fetchall()]
    assert len(payloads) == 12 and {p["request_id"] for p in payloads} == set(ids)
    assert all(p["filled"] == amount for p in payloads)
    assert markers == [f"0:FILLED:{amount}"] * 12


def test_worker_observes_actual_start_completion_and_never_restarts_it(notice_db, monkeypatch):
    monkeypatch.setenv("TRADE_DISCIPLINE_USER_ID", "1")
    monkeypatch.setattr(notifications, "publish_pending_notices", lambda *a, **k: None)
    with notice_db.cursor() as cur:
        cur.execute("""UPDATE qd_strategies_trading SET status='starting',
            trading_config='{"position_management":{"discipline_adoption_key":"fixture"}}' WHERE id=42""")
        cur.execute("""INSERT INTO qd_strategy_commands(user_id,strategy_id,command_type,status,idempotency_key)
            VALUES(1,42,'start','pending','start-fixture') RETURNING id""")
        command_id = cur.fetchone()[0]
    notifications.process_discipline_notices(still_active=lambda: True)
    with notice_db.cursor() as cur:
        cur.execute("SELECT count(*) FROM qd_strategy_notifications")
        assert cur.fetchone()[0] == 0
        cur.execute("UPDATE qd_strategy_commands SET status='succeeded' WHERE id=%s", (command_id,))
        cur.execute("UPDATE qd_strategies_trading SET status='running' WHERE id=42")
    for _ in range(2):
        notifications.process_discipline_notices(still_active=lambda: True)
    with notice_db.cursor() as cur:
        cur.execute("SELECT signal_type FROM qd_strategy_notifications")
        assert cur.fetchall() == [("discipline_start_succeeded",)]
        cur.execute("SELECT count(*) FROM qd_strategy_commands")
        assert cur.fetchone()[0] == 1


def test_created_manager_without_start_command_is_not_misreported_as_failed(notice_db, monkeypatch):
    monkeypatch.setenv("TRADE_DISCIPLINE_USER_ID", "1")
    monkeypatch.setattr(notifications, "publish_pending_notices", lambda *a, **k: None)
    with notice_db.cursor() as cur:
        cur.execute("""UPDATE qd_strategies_trading SET status='stopped',
            trading_config='{"position_management":{"discipline_adoption_key":"fixture"}}' WHERE id=42""")
    notifications.process_discipline_notices(still_active=lambda: True)
    with notice_db.cursor() as cur:
        cur.execute("SELECT count(*) FROM qd_strategy_notifications")
        assert cur.fetchone()[0] == 0
        cur.execute("""INSERT INTO qd_strategy_logs(strategy_id,level,message)
            VALUES(42,'error','策略已创建并登记仓位，但自动启动失败，请手动启动')""")
    for _ in range(2):
        notifications.process_discipline_notices(still_active=lambda: True)
    with notice_db.cursor() as cur:
        cur.execute("SELECT signal_type FROM qd_strategy_notifications")
        assert cur.fetchall() == [("discipline_start_failed",)]
        cur.execute("SELECT count(*) FROM qd_strategy_commands")
        assert cur.fetchone()[0] == 0


def test_queue_publication_is_claimed_and_uses_original_event(notice_db, monkeypatch):
    from contextlib import nullcontext
    from app.celery_app import celery_app

    notice_id = create_notice()
    calls = []
    monkeypatch.setattr(celery_app, "connection_for_write", lambda **kw: nullcontext(object()))
    monkeypatch.setattr(celery_app, "send_task", lambda name, **kw: calls.append((name, kw["args"])))
    publish_pending_notices(1, still_active=lambda: True)
    publish_pending_notices(1, still_active=lambda: True)
    assert calls == [("quantdinger.tasks.trade_discipline_notice", [1, notice_id])]
    assert read_notice(notice_db, notice_id)[1]["_discipline_notice"]["attempts"] == 0


def test_mixed_exposure_is_recorded_once_for_the_opening(notice_db):
    report = {"user_id": 1, "credential_id": 901}
    position = {"symbol": "TRX/USDC", "instrument": "TRXUSDC", "side": "short", "size": 82,
                "opening_fill_id": "fixture-open", "outcome": "notify_only", "reason": "mixed_strategy_exposure"}
    for _ in range(3):
        notifications.notify_observation(report, position)
    with notice_db.cursor() as cur:
        cur.execute("SELECT user_id,signal_type FROM qd_strategy_notifications")
        assert cur.fetchall() == [(1, "discipline_mixed_exposure")]


def test_production_probe_reports_actual_ack_without_private_details(notice_db, monkeypatch, capsys):
    import sys
    from pathlib import Path

    notice_id = create_notice()
    monkeypatch.setattr(SignalNotifier, "_deliver_channels", lambda self, **kw:
                        {kw["channels"][0]: {"ok": True}})
    assert deliver_notice(1, notice_id)["status"] == "delivered"
    script = (Path(__file__).resolve().parents[2] / "ops/deploy/deploy-remote.sh").read_text()
    probe = script.split('log "Checking discipline notification delivery (aggregate health only)"', 1)[1]
    probe = probe.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    monkeypatch.setattr(sys, "argv", ["-", "1"])
    exec(compile(probe, "production-notification-probe", "exec"), {})
    text = capsys.readouterr().out
    assert '"external_acknowledged": true' in text and '"pending": false' in text
    assert "example.invalid" not in text and "TRX" not in text and "fixture-secret" not in text


def test_missing_personal_target_never_falls_back_to_global_target(notice_db, monkeypatch):
    with notice_db.cursor() as cur:
        cur.execute("UPDATE qd_users SET notification_settings=%s WHERE id=1",
                    (json.dumps({"default_channels": ["webhook"]}),))
    monkeypatch.setenv("WEBHOOK_URL", "https://example.invalid/global-operations")
    monkeypatch.setattr(SignalNotifier, "_deliver_channels", lambda *a, **k: pytest.fail("不能发送到全局运维目标"))
    notice_id = create_notice()
    assert deliver_notice(1, notice_id)["status"] == "pending"
    result = read_notice(notice_db, notice_id)[1]["_discipline_notice"]["results"]["webhook"]
    assert result == {"ok": False, "skipped": False, "diagnostic": "target_not_configured"}
