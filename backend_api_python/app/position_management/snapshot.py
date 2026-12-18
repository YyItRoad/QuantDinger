"""持仓管理页和 Scheduler 共用的当前仓位查询与同步。

GET 只查库。POST 刷新所选账户的现货和合约，定时观察只刷新合约。
不在这里判定交易纪律，也不替代 Worker 执行前的实时仓位核对。
"""
from contextlib import closing
from datetime import timezone
from math import isclose, isfinite

from app.services.live_trading.account_positions import (
    AccountLegSnapshot, list_account_positions, sync_account_positions, try_account_position_lock,
)
from app.services.live_trading.account_snapshot import fetch_target_position_snapshot
from app.services.live_trading.leg_context import inst_id_for_symbol
from app.utils.db import get_db_transaction
from app.utils.logger import get_logger

logger = get_logger(__name__)


class SnapshotUnavailable(Exception):
    """没有得到可信的完整快照，调用方保留旧展示或跳过本轮观察。"""


def _check_owner(cur, user_id, credential_id):
    # 空结果也要核对凭证，避免把无权限误判为空仓。查询不读取任何密钥。
    if user_id <= 0 or credential_id <= 0:
        raise PermissionError()
    cur.execute("SELECT 1 FROM qd_exchange_credentials WHERE id=%s AND user_id=%s",
                (credential_id, user_id))
    if not cur.fetchone():
        raise PermissionError()


def _read(user_id, credential_id, market_type=None):
    rows = list_account_positions(user_id=user_id, credential_id=credential_id, market_type=market_type)
    result = dict(swap_positions=[], spot_positions=[], open_orders=[], warnings=[],
                  partial=False, error="", fetched_at=None, exchange_id="")
    for row in rows:
        market = row["market_type"]
        if market not in ("swap", "spot"):
            continue
        result["exchange_id"] = row["exchange_id"]
        stamp = row["synced_at"]
        if stamp:
            stamp = stamp.replace(tzinfo=stamp.tzinfo or timezone.utc)
            result["fetched_at"] = max(result["fetched_at"] or 0, int(stamp.timestamp()))
        # 只返回页面及纪律需要的字段。空仓没有可恢复的时间，不能用查询时间代替。
        item = {key: row[key] for key in ("market_type", "symbol", "inst_id", "side")}
        # 保持原快照的数值类型，避免 Decimal 被 JSON 编码成带固定小数位的字符串。
        for field in ("size", "entry_price", "mark_price", "leverage"):
            if row.get(field) is not None:
                item[field] = float(row[field])
        result[f"{market}_positions"].append(item)
    return result


def read_position_snapshot(*, user_id, credential_id):
    """页面普通加载只查当前用户的数据库快照，即使空库也不触发同步。"""
    with get_db_transaction() as db, closing(db.cursor()) as cur:
        _check_owner(cur, user_id, credential_id)
        return _read(user_id, credential_id)


def _legs(snapshot, market):
    # 原写入函数会删除未出现的仓位，不能把缺字段、半份结果或坏行作为空仓提交。
    rows = snapshot.get(f"{market}_positions")
    if (not isinstance(rows, list) or not snapshot.get("exchange_id") or not snapshot.get("fetched_at")
            or snapshot.get("error") or snapshot.get("partial") or snapshot.get("warnings")):
        raise SnapshotUnavailable("incomplete_snapshot")
    legs = []
    seen = set()
    for row in rows:
        leg = AccountLegSnapshot(
            symbol=str(row.get("symbol") or "").strip(), inst_id=str(row.get("inst_id") or "").strip(),
            side=str(row.get("side") or "").lower(), size=float(row["size"]),
            entry_price=float(row.get("entry_price") or 0), mark_price=float(row.get("mark_price") or 0),
            leverage=float(row["leverage"]) if row.get("leverage") is not None else None,
        )
        if not leg.inst_id:
            leg.inst_id = inst_id_for_symbol(leg.symbol, market, snapshot["exchange_id"])
        key = (leg.inst_id, leg.side)
        if (not leg.symbol or not leg.inst_id or leg.side not in ("long", "short") or key in seen
                or row.get("market_type", market) != market or leg.size <= 0
                or not all(isfinite(n) for n in (leg.size, leg.entry_price, leg.mark_price, leg.leverage or 0))):
            raise SnapshotUnavailable("invalid_position")
        seen.add(key)
        legs.append(leg)
    return legs


def sync_position_snapshot(*, user_id, credential_id, market_type=None):
    """先取锁再采集，同账户的网页与定时任务不会以旧覆盖新。

    get_db_transaction 让原有同步函数内部的 commit 延迟到最外层。
    任一市场失败或回查异常都回滚，事务结束自动释放锁。
    """
    if market_type not in (None, "swap", "spot"):
        raise ValueError("invalid_market_type")
    markets = (market_type,) if market_type else ("swap", "spot")
    with get_db_transaction() as db, closing(db.cursor()) as cur:
        _check_owner(cur, user_id, credential_id)
        for market in markets:
            if not try_account_position_lock(cur, user_id, credential_id, market):
                raise SnapshotUnavailable("sync_busy")
        sizes = {}
        for market in markets:
            snap = fetch_target_position_snapshot(user_id=user_id, credential_id=credential_id,
                                                  market_type=market, request_timeout_sec=6.0)
            legs = _legs(snap, market)
            if not sync_account_positions(user_id=user_id, credential_id=credential_id,
                                          exchange_id=snap["exchange_id"], market_type=market, legs=legs):
                raise SnapshotUnavailable("sync_failed")
            sizes[market] = {(leg.inst_id, leg.side): leg.size for leg in legs}
        result = _read(user_id, credential_id, market_type)
        # 数据库数量列有精度限制。若数量被截断或漏写，禁止基于失真的持仓继续纪律检查。
        for market, expected in sizes.items():
            actual = {(r["inst_id"], r["side"]): r["size"] for r in result[f"{market}_positions"]}
            # 允许现货可用量与冻结量相加时产生的浮点尾差，逐合约、逐方向核对。
            if actual.keys() != expected.keys() or any(
                not isclose(actual[key], size, rel_tol=1e-15) for key, size in expected.items()
            ):
                raise SnapshotUnavailable("position_size_mismatch")
        if market_type:
            # 成交回放使用交易所实际采集时间和环境，不能用数据库事务开始时间代替。
            result.update(fetched_at=snap["fetched_at"], environment=snap.get("environment"))
        result["exchange_id"] = snap["exchange_id"]
    logger.info("position_snapshot synced user=%s credential=%s counts=%s",
                user_id, credential_id, {m: len(v) for m, v in sizes.items()})
    return result
