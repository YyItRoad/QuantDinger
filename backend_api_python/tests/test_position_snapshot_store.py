"""持仓快照的服务边界与隔离 PostgreSQL 验收。"""
import os
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.services.live_trading import position_snapshot_store as store
from app.utils import db_postgres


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


@pytest.fixture
def isolated_pg(monkeypatch):
    # 仅显式指定本地 socket 时运行。每次独立 schema，使用仓库原表定义，不接项目数据库。
    socket = os.getenv("QD_TEST_PG_SOCKET")
    if not socket or not Path(socket).is_absolute():
        pytest.skip("requires QD_TEST_PG_SOCKET and PGPORT")
    from psycopg2.pool import ThreadedConnectionPool
    schema = "test_snapshot_" + uuid4().hex
    pool = ThreadedConnectionPool(1, 4, host=socket, dbname="postgres",
                                  options=f"-c search_path={schema} -c timezone=UTC")
    monkeypatch.setattr(db_postgres, "_connection_pool", pool)
    ddl = (Path(__file__).parents[1] / "migrations/init.sql").read_text()
    start = ddl.index("CREATE TABLE IF NOT EXISTS qd_account_positions (")
    conn = pool.getconn()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {schema}")
            cur.execute("CREATE TABLE qd_users(id int PRIMARY KEY)")
            cur.execute("INSERT INTO qd_users VALUES (3)")
            cur.execute("CREATE TABLE qd_exchange_credentials(id int PRIMARY KEY, user_id int)")
            cur.execute("INSERT INTO qd_exchange_credentials VALUES (7, 3), (8, 3)")
            cur.execute(ddl[start:ddl.index(";", start)])
        yield conn
    finally:
        with conn, conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        pool.closeall()


def test_persist_read_rollback_scope_and_lock(monkeypatch, isolated_pg):
    account = dict(user_id=3, credential_id=7)
    fetch = Mock(side_effect=lambda **kw: snapshot(kw["market_type"]))
    monkeypatch.setattr(store, "fetch_target_position_snapshot", fetch)
    read = store.read_position_snapshot
    sync = store.sync_position_snapshot
    assert read(**account)["fetched_at"] is None
    with pytest.raises(PermissionError):
        sync(user_id=9, credential_id=7)
    fetch.assert_not_called()
    sync(**account)
    sync(**account)
    assert len(read(**account)["swap_positions"]) == 1
    assert float(read(**account)["swap_positions"][0]["leverage"]) == 5
    assert not read(user_id=3, credential_id=8)["swap_positions"]
    # 第一桶已写入，第二桶失败必须整批回滚。
    fetch.side_effect = [snapshot("swap", 2), dict(snapshot("spot"), partial=True)]
    with pytest.raises(store.SnapshotUnavailable):
        sync(**account)
    assert read(**account)["swap_positions"][0]["size"] == 1
    fetch.reset_mock()
    with isolated_pg, isolated_pg.cursor() as cur:
        assert store.try_account_position_lock(cur, 3, 7, "swap")
        with pytest.raises(store.SnapshotUnavailable, match="sync_busy"):
            sync(**account)
        fetch.assert_not_called()
    fetch.side_effect = [snapshot("swap", 0)]
    assert not sync(**account, market_type="swap")["swap_positions"]
    assert read(**account)["spot_positions"]
    fetch.side_effect = [snapshot("swap", 0), snapshot("spot", 0)]
    sync(**account)
    assert read(**account)["fetched_at"] is None
