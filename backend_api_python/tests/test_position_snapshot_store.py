"""持仓快照的服务边界与隔离 PostgreSQL 验收。"""
from unittest.mock import Mock

import pytest

from app.services.live_trading import position_snapshot_store as store
from tests.test_trade_plan_app import full_app, login


def snapshot(market, size=1):
    return {f"{market}_positions": [dict(symbol="BTC/USDC", inst_id="BTCUSDC", size=size,
                                         side="long", leverage=5, entry_price=30, mark_price=31)] if size else [],
            "exchange_id": "binance", "fetched_at": 1700000000, "environment": "demo"}


@pytest.mark.parametrize("changes", [
    {"partial": True}, {"warnings": ["timeout"]}, {"error": "timeout"}, {"swap_positions": None},
    {"swap_positions": [{"symbol": "BTC", "side": "long", "size": 0}]},
    {"swap_positions": snapshot("swap")["swap_positions"] * 2},
])
def test_incomplete_snapshot_cannot_replace_positions(changes):
    with pytest.raises(store.SnapshotUnavailable):
        store._legs(dict(snapshot("swap"), **changes), "swap")


def test_persist_read_rollback_scope_and_lock(monkeypatch, full_app):
    client, db, password, _ = full_app
    with db.cursor() as cur:
        cur.execute("""INSERT INTO qd_exchange_credentials(id,user_id,exchange_id,encrypted_config)
            VALUES (7,3,'binance','fixture'), (8,3,'binance','fixture')""")
    headers = login(client, "plan-admin", password)
    url = "/api/account/position-snapshot"
    account = dict(user_id=3, credential_id=7)
    fetch = Mock(side_effect=lambda **kw: snapshot(kw["market_type"]))
    monkeypatch.setattr(store, "fetch_target_position_snapshot", fetch)
    read = store.read_position_snapshot
    sync = store.sync_position_snapshot
    assert client.get(url + "?credential_id=7", headers=headers).get_json()["data"]["fetched_at"] is None
    with pytest.raises(PermissionError):
        sync(user_id=9, credential_id=7)
    fetch.assert_not_called()
    response = client.post(url, headers=headers, json={"credential_id": 7})
    assert response.status_code == 200 and response.get_json()["data"]["swap_positions"]
    sync(**account)
    assert len(read(**account)["swap_positions"]) == 1
    assert float(read(**account)["swap_positions"][0]["leverage"]) == 5
    assert not read(user_id=3, credential_id=8)["swap_positions"]
    # 合约已写入但现货失败时必须整批回滚。数量被数据库截断时也不能上报成功。
    fetch.side_effect = [snapshot("swap", 0.000000001)]
    with pytest.raises(store.SnapshotUnavailable, match="position_size_mismatch"):
        sync(**account, market_type="swap")
    assert read(**account)["swap_positions"][0]["size"] == 1
    fetch.side_effect = [snapshot("swap", 2), dict(snapshot("spot"), partial=True)]
    with pytest.raises(store.SnapshotUnavailable):
        sync(**account)
    assert read(**account)["swap_positions"][0]["size"] == 1
    fetch.reset_mock()
    # full_app 管理连接默认自动提交，显式开启事务才能在另一个连接测试冲突。
    with db, db.cursor() as cur:
        assert store.try_account_position_lock(cur, 3, 7, "swap")
        with pytest.raises(store.SnapshotUnavailable, match="sync_busy"):
            sync(**account)
        fetch.assert_not_called()
    fetch.side_effect = [snapshot("swap", 0.1 + 0.2)]
    sync(**account, market_type="swap")
    fetch.reset_mock()
    saved = client.get(url + "?credential_id=7", headers=headers).get_json()["data"]
    assert saved["swap_positions"][0]["size"] == 0.3
    fetch.assert_not_called()
    fetch.side_effect = [snapshot("swap", 0)]
    assert not sync(**account, market_type="swap")["swap_positions"]
    assert read(**account)["spot_positions"]
    fetch.side_effect = [snapshot("swap", 0), snapshot("spot", 0)]
    sync(**account)
    assert read(**account)["fetched_at"] is None
