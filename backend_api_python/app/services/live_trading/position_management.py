"""使用标准策略实例管理交易所当前整笔仓位。"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import uuid
from typing import Any, Callable, Dict, Iterator

from app.services.live_trading.account_snapshot import (
    fetch_managed_positions_snapshot,
    fetch_target_position_snapshot,
)
from app.services.live_trading.records import normalize_strategy_symbol, upsert_position
from app.services.strategy import get_strategy_service
from app.services.strategy_command_repository import StrategyCommandRepository
from app.services.strategy_v2.position_management_timeframe import (
    normalize_position_management_timeframe,
)
from app.utils.db import get_db_connection
from app.utils.logger import get_logger
from app.utils.strategy_runtime_logs import append_strategy_log


logger = get_logger(__name__)


class PositionManagementError(ValueError):
    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.status_code = int(status_code)


def list_managed_positions_for_account(*, user_id: int, credential_id: int) -> list[Dict[str, Any]]:
    """返回一个凭证下已登记到标准策略实例的当前持仓。"""
    uid = int(user_id or 0)
    cred = int(credential_id or 0)
    if uid <= 0 or cred <= 0:
        return []

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT p.strategy_id, s.strategy_name, s.status AS strategy_status,
                   s.execution_mode, p.symbol, p.symbol_canonical, p.side, p.size,
                   p.market_type, p.credential_id, p.inst_id
            FROM qd_strategy_positions p
            JOIN qd_strategies_trading s ON s.id = p.strategy_id
            WHERE s.user_id = %s AND p.credential_id = %s AND p.size > 0
            ORDER BY p.strategy_id, p.market_type, p.symbol, p.side
            """,
            (uid, cred),
        )
        raw_rows = cur.fetchall() or []
        cur.close()

    items: list[Dict[str, Any]] = []
    for raw in raw_rows:
        row = dict(raw)
        side = str(row.get("side") or "").strip().lower()
        if side not in ("long", "short"):
            continue
        market_type = str(row.get("market_type") or "").strip().lower()
        if market_type in ("future", "futures", "perp", "perpetual"):
            market_type = "swap"
        symbol = normalize_strategy_symbol(
            str(row.get("symbol_canonical") or row.get("symbol") or "")
        )
        if not symbol:
            continue
        items.append({
            "strategy_id": int(row.get("strategy_id") or 0),
            "strategy_name": str(row.get("strategy_name") or ""),
            "strategy_status": str(row.get("strategy_status") or ""),
            "execution_mode": str(row.get("execution_mode") or ""),
            "symbol": symbol,
            "side": side,
            "size": str(row.get("size") or "0"),
            "market_type": market_type,
            "credential_id": int(row.get("credential_id") or 0),
            "inst_id": str(row.get("inst_id") or ""),
        })
    return items


def _market_type(value: Any) -> str:
    market_type = str(value or "swap").strip().lower()
    if market_type in {"future", "futures", "perp", "perpetual"}:
        return "swap"
    return market_type


def _symbol(value: Any) -> str:
    raw = str(value or "").strip().split(":", 1)[0]
    return normalize_strategy_symbol(raw)


def _same_leg(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    return (
        _symbol(left.get("symbol") or left.get("symbol_canonical"))
        == _symbol(right.get("symbol") or right.get("symbol_canonical"))
        and str(left.get("side") or "").strip().lower()
        == str(right.get("side") or "").strip().lower()
        and _market_type(left.get("market_type")) == _market_type(right.get("market_type"))
    )


def list_position_inventory_accounts(*, user_id: int) -> list[Dict[str, Any]]:
    """List tenant-scoped account identities without loading their credentials."""
    if user_id <= 0:
        raise ValueError("Invalid position inventory user")
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(
                "SELECT id, exchange_id FROM qd_exchange_credentials WHERE user_id = %s ORDER BY id",
                (user_id,),
            )
            return [dict(row) for row in cur.fetchall()]
        finally:
            cur.close()


def read_user_position_inventory(*, user_id: int) -> list[Dict[str, Any]]:
    """Read each account independently through the position page's snapshot service."""
    inventories = []
    for account in list_position_inventory_accounts(user_id=user_id):
        credential_id = int(account["id"])
        try:
            inventory = read_account_position_inventory(
                user_id=user_id, credential_id=credential_id, market_type="swap",
            )
            if not inventory["exchange_id"]:
                inventory["exchange_id"] = account["exchange_id"]
        except Exception:
            inventory = {
                "user_id": user_id, "credential_id": credential_id, "market_type": "swap",
                "exchange_id": account["exchange_id"], "status": "unavailable",
                "issues": ["position_inventory_failed"], "fetched_at": None, "positions": [],
            }
        inventories.append(inventory)
    return inventories


def read_account_position_inventory(
    *, user_id: int, credential_id: int, market_type: str = "swap", sync: bool = False,
) -> Dict[str, Any]:
    """仅定时观察显式开启同步。CLI 和执行前复核仍直接读取交易所，不写快照。"""
    if user_id <= 0 or credential_id <= 0 or market_type not in {"swap", "spot", "all"}:
        raise ValueError("Invalid position inventory scope")

    result: Dict[str, Any] = {
        "user_id": user_id,
        "credential_id": credential_id,
        "market_type": market_type,
        "source": "position_snapshot",
        "status": "unavailable",
        "exchange_id": "",
        "fetched_at": None,
        "issues": [],
        "positions": [],
    }
    try:
        if sync:
            from app.services.live_trading.position_snapshot_store import sync_position_snapshot

            # 保存完整市场后再按数据库结果关联管理归属，不能先按纪律品种过滤掉其他持仓。
            snapshot = sync_position_snapshot(user_id=user_id, credential_id=credential_id,
                                              market_type=None if market_type == "all" else market_type)
        elif market_type == "all":
            snapshot = fetch_managed_positions_snapshot(user_id=user_id, credential_id=credential_id)
        else:
            snapshot = fetch_target_position_snapshot(
                user_id=user_id, credential_id=credential_id, market_type=market_type,
                request_timeout_sec=6.0,
            )
    except Exception as exc:
        # 同步失败不查旧快照兜底，防止旧仓位触发本轮管理或退出。
        if sync:
            logger.warning("position_snapshot failed user=%s credential=%s error=%s",
                           user_id, credential_id, type(exc).__name__)
        result["issues"].append("position_snapshot_unavailable")
        return result

    result["exchange_id"] = snapshot.get("exchange_id") or ""
    result["environment"] = snapshot.get("environment") or ""
    result["fetched_at"] = snapshot.get("fetched_at")
    if snapshot.get("error") or not result["exchange_id"]:
        result["issues"].append("position_snapshot_unavailable")
        return result

    if snapshot.get("partial") or snapshot.get("warnings"):
        result["issues"].append("position_snapshot_partial")

    markets = ("swap", "spot") if market_type == "all" else (market_type,)
    positions = [
        dict(row, market_type=market)
        for market in markets
        for row in snapshot[f"{market}_positions"]
    ]
    management_rows = []
    management_available = True
    if positions:
        try:
            management_rows = list_managed_positions_for_account(user_id=user_id, credential_id=credential_id)
        except Exception:
            management_available = False
            result["issues"].append("management_registrations_unavailable")

    for position in positions:
        inst_id = str(position.get("inst_id") or "").strip()
        registrations = [
            row for row in management_rows
            if _same_leg(row, position)
            and (not inst_id or not row["inst_id"] or row["inst_id"].strip() == inst_id)
        ]
        position["management_status"] = (
            "unknown" if not management_available else "registered" if registrations else "unregistered"
        )
        position["registrations"] = registrations

    result["positions"] = positions
    result["status"] = "partial" if result["issues"] else "ok"
    return result


def _fresh_position(snapshot: Dict[str, Any], position_ref: Dict[str, Any]) -> Dict[str, Any]:
    market_type = _market_type(position_ref.get("market_type"))
    rows = snapshot.get("swap_positions") if market_type == "swap" else snapshot.get("spot_positions")
    rows = rows if isinstance(rows, list) else []
    requested_inst_id = str(position_ref.get("inst_id") or "").strip()
    requested_side = str(position_ref.get("side") or "").strip().lower()

    # When the caller supplied an exchange instrument id, prefer it across the
    # whole target-market bucket before falling back to canonical leg matching.
    # This prevents an earlier same-symbol row from hiding a later exact match.
    if requested_inst_id:
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            row = dict(raw)
            row["market_type"] = _market_type(row.get("market_type") or market_type)
            if (
                str(row.get("side") or "").strip().lower() == requested_side
                and str(row.get("inst_id") or "").strip() == requested_inst_id
            ):
                return row

    for raw in rows:
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        row["market_type"] = _market_type(row.get("market_type") or market_type)
        if str(row.get("side") or "").strip().lower() != requested_side:
            continue
        if _same_leg(row, position_ref):
            return row

    # A warning from another market bucket must not invalidate a successfully
    # refreshed target position. Only surface the snapshot error when the target
    # leg itself could not be found.
    if snapshot.get("partial") is True or snapshot.get("error"):
        detail = str(snapshot.get("error") or "交易所目标市场仓位快照不完整")
        raise PositionManagementError(f"交易所仓位同步失败：{detail}", status_code=409)
    raise PositionManagementError("交易所中已找不到该仓位，请先同步持仓", status_code=409)


def _number_or_zero(value: Any) -> float:
    try:
        return max(0.0, float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _spot_last_price(*, user_id: int, credential_id: int, symbol: str) -> float:
    """Read one fresh spot ticker without expanding the whole account snapshot."""
    if _symbol(symbol) == "USDT":
        return 1.0
    try:
        from app.services.exchange_execution import resolve_exchange_config
        from app.services.live_trading.factory import create_client
        from app.services.live_trading.spot_sizing import fetch_spot_last_price

        exchange_config = resolve_exchange_config(
            {"credential_id": int(credential_id)},
            user_id=int(user_id),
        )
        client = create_client(exchange_config, market_type="spot")
        return _number_or_zero(fetch_spot_last_price(client, symbol=_symbol(symbol)))
    except Exception as exc:
        logger.warning("读取现货最新价格失败 credential=%s symbol=%s: %s", credential_id, symbol, exc)
        return 0.0


def _management_lease_key(value: str) -> str:
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]
    return f"position-management:{digest}"


@contextmanager
def _management_leg_lock(
    *,
    credential_id: int,
    market_type: str,
    symbol: str,
    side: str,
) -> Iterator[None]:
    """Serialize adoption without holding a pooled DB connection while creating the strategy."""
    leg = "|".join((
        str(int(credential_id)),
        _market_type(market_type),
        _symbol(symbol),
        str(side or "").strip().lower(),
    ))
    lease_key = _management_lease_key(leg)
    owner_id = uuid.uuid4().hex
    repository = StrategyCommandRepository()
    acquired = repository.acquire_process_lease(
        lease_key=lease_key,
        owner_id=owner_id,
        lease_seconds=120,
    )
    if not acquired:
        raise PositionManagementError("该仓位正在被接管，请稍后重试", status_code=409)
    try:
        yield
    finally:
        try:
            repository.release_process_lease(lease_key=lease_key, owner_id=owner_id)
        except Exception as exc:
            # The lease expires automatically; cleanup failure must not hide the
            # adoption result or hold a database connection open.
            logger.warning("释放持仓接管租约失败 lease=%s: %s", lease_key, exc)


def _complete_fresh_position_price(
    *,
    user_id: int,
    credential_id: int,
    fresh: Dict[str, Any],
) -> Dict[str, Any]:
    """Complete spot takeover prices before entering the database-only critical section."""
    resolved = dict(fresh)
    if _market_type(resolved.get("market_type")) != "spot":
        return resolved
    symbol = _symbol(resolved.get("symbol"))
    mark_price = _number_or_zero(resolved.get("mark_price"))
    if mark_price <= 0:
        mark_price = _spot_last_price(
            user_id=int(user_id),
            credential_id=int(credential_id),
            symbol=symbol,
        )
    if mark_price <= 0:
        mark_price = _number_or_zero(resolved.get("entry_price"))
    if _number_or_zero(resolved.get("entry_price")) <= 0 and mark_price > 0:
        # Spot wallet APIs usually do not expose cost basis. Management PnL
        # therefore starts from the fresh takeover price.
        resolved["entry_price"] = mark_price
    resolved["mark_price"] = mark_price
    return resolved


def _delete_created_strategy(
    service: Any,
    *,
    strategy_id: int,
    user_id: int,
    reason: str,
) -> bool:
    """Best-effort compensation that never hides the original creation error."""
    try:
        deleted = bool(service.delete_strategy(int(strategy_id), user_id=int(user_id)))
    except Exception as exc:
        logger.error(
            "清理创建失败的持仓管理策略异常 strategy=%s reason=%s: %s",
            strategy_id,
            reason,
            exc,
            exc_info=True,
        )
        return False
    if not deleted:
        logger.error(
            "清理创建失败的持仓管理策略未删除任何记录 strategy=%s reason=%s",
            strategy_id,
            reason,
        )
        return False
    return True


def _cleanup_failure_suffix(*, cleaned: bool, strategy_id: int) -> str:
    if cleaned:
        return ""
    return f"；自动清理失败，残留策略 ID：{int(strategy_id)}，请在策略列表中删除"


def _positive_number(value: Any, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise PositionManagementError(f"交易所返回的{label}无效，请先同步持仓", status_code=409) from exc
    if number <= 0:
        raise PositionManagementError(f"交易所返回的{label}无效，请先同步持仓", status_code=409)
    return number


def _object(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


def _strategy_has_open_positions(strategy_id: int) -> bool:
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "SELECT 1 FROM qd_strategy_positions WHERE strategy_id = %s AND size > 0 LIMIT 1",
            (int(strategy_id),),
        )
        row = cur.fetchone()
        cur.close()
    return bool(row)


def maybe_stop_position_management_strategy(strategy_id: int) -> bool:
    """最后一笔仓位消失后，通过原有持久化命令停止管理实例。"""
    sid = int(strategy_id or 0)
    if sid <= 0:
        return False
    service = get_strategy_service()
    strategy = service.get_strategy(sid) or {}
    config = _object(strategy.get("trading_config"))
    marker = _object(config.get("position_management"))
    if marker.get("enabled") is not True or marker.get("auto_stop_when_flat") is not True:
        return False
    if str(strategy.get("status") or "").strip().lower() != "running":
        return False
    if _strategy_has_open_positions(sid):
        return False

    user_id = int(strategy.get("user_id") or 0)
    if not service.update_strategy_status(sid, "stopped", user_id=user_id):
        return False

    # 仓位同步可能发生在非运行租约持有者进程，因此使用原有持久化停止命令，
    # 由真正持有租约的 Trading Worker 完成执行器清理并释放租约。
    try:
        StrategyCommandRepository().enqueue(
            strategy_id=sid,
            user_id=user_id,
            command_type="stop",
            payload={"close_positions": False},
        )
    except Exception as exc:
        logger.error(
            "Failed to queue position-management stop command for strategy %s: %s",
            sid,
            exc,
            exc_info=True,
        )
        append_strategy_log(sid, "error", f"持仓已平仓，但自动停止命令创建失败：{exc}")
        return False

    append_strategy_log(sid, "info", "持仓已全部平仓，管理策略已自动停止")
    return True


def check_position_management_lifecycle(strategy_id: int, *, source: str) -> bool:
    """在仓位变化后安全检查生命周期，不让附加检查破坏成交或同步主流程。"""
    try:
        return maybe_stop_position_management_strategy(strategy_id)
    except Exception as exc:
        logger.warning(
            "Position-management lifecycle check failed after %s for strategy %s: %s",
            source,
            strategy_id,
            exc,
        )
        return False


def _strategy_monitors_position(
    strategy: Dict[str, Any],
    symbol: str,
    market_type: str,
    side: str,
) -> bool:
    config = _object(strategy.get("trading_config"))
    manifest = _object(config.get("strategy_manifest"))
    metadata = _object(manifest.get("metadata"))
    if metadata.get("position_management_generic") is True:
        direction_mode = str(
            config.get("direction_mode") or manifest.get("directionMode") or ""
        ).strip().lower()
        expected = "long_only" if str(side).strip().lower() == "long" else "short_only"
        return direction_mode == expected and _market_type(strategy.get("market_type")) == market_type
    universe = _object(manifest.get("universe"))
    if universe.get("reference"):
        return True
    instruments = universe.get("instruments")
    if not isinstance(instruments, list) or not instruments:
        return True
    for item in instruments:
        if not isinstance(item, dict):
            continue
        item_market_type = _market_type(item.get("market_type"))
        if _symbol(item.get("symbol")) == symbol and item_market_type == market_type:
            return True
    return False


def find_discipline_adoption(*, user_id: int, adoption_key: str) -> Dict[str, Any] | None:
    """Find the original instance even if it never reached position registration."""
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(
                """
                SELECT s.id AS strategy_id, s.status, command.status AS start_command_status
                FROM qd_strategies_trading s
                LEFT JOIN LATERAL (
                    SELECT status FROM qd_strategy_commands
                    WHERE strategy_id=s.id AND user_id=s.user_id AND command_type='start'
                    ORDER BY id DESC LIMIT 1
                ) command ON TRUE
                WHERE s.user_id=%s AND s.trading_config->'position_management'->>'discipline_adoption_key'=%s
                LIMIT 2
                """,
                (user_id, adoption_key),
            )
            rows = cur.fetchall()
        finally:
            cur.close()
    if len(rows) > 1:
        raise PositionManagementError("持仓接管标识对应多个策略，请核查", status_code=409)
    return dict(rows[0], recovered=True) if rows else None


def create_managed_strategy(
    *,
    user_id: int,
    position_ref: Dict[str, Any],
    strategy_payload: Dict[str, Any],
    authorize_position: Callable[[Dict[str, Any]], None] | None = None,
    verify_snapshot: Callable[[Dict[str, Any], Dict[str, Any]], None] | None = None,
    discipline_adoption_key: str = "",
    expected_source_version_id: int | None = None,
) -> Dict[str, Any]:
    """重新读取交易所仓位，创建标准停止策略实例并登记整笔仓位。"""
    uid = int(user_id or 0)
    position_ref = dict(position_ref or {})
    strategy_payload = dict(strategy_payload or {})
    credential_id = int(position_ref.get("credential_id") or 0)
    if uid <= 0 or credential_id <= 0:
        raise PositionManagementError("缺少有效的账户凭证")

    if discipline_adoption_key:
        existing = find_discipline_adoption(user_id=uid, adoption_key=discipline_adoption_key)
        if existing:
            return existing

    # Refresh exchange state before taking a DB-backed adoption lock. Network
    # latency must never occupy a connection from the application DB pool.
    snapshot = fetch_target_position_snapshot(
        user_id=uid,
        credential_id=credential_id,
        market_type=_market_type(position_ref.get("market_type")),
    )
    fresh = _fresh_position(snapshot, position_ref)
    fresh = _complete_fresh_position_price(
        user_id=uid,
        credential_id=credential_id,
        fresh=fresh,
    )

    with _management_leg_lock(
        credential_id=credential_id,
        market_type=_market_type(fresh.get("market_type") or position_ref.get("market_type")),
        symbol=_symbol(fresh.get("symbol") or fresh.get("symbol_canonical")),
        side=str(fresh.get("side") or "").strip().lower(),
    ):
        if discipline_adoption_key:
            existing = find_discipline_adoption(user_id=uid, adoption_key=discipline_adoption_key)
            if existing:
                return existing

        def authorize_fresh(position):
            if verify_snapshot is not None:
                verify_snapshot(snapshot, position)
            if authorize_position is not None:
                authorize_position(position)

        return _create_managed_strategy_locked(
            user_id=uid,
            credential_id=credential_id,
            position_ref=position_ref,
            strategy_payload=strategy_payload,
            fresh=fresh,
            authorize_position=authorize_fresh if verify_snapshot is not None else authorize_position,
            discipline_adoption_key=discipline_adoption_key,
            expected_source_version_id=expected_source_version_id,
        )


def _create_managed_strategy_locked(
    *,
    user_id: int,
    credential_id: int,
    position_ref: Dict[str, Any],
    strategy_payload: Dict[str, Any],
    fresh: Dict[str, Any],
    authorize_position: Callable[[Dict[str, Any]], None] | None = None,
    discipline_adoption_key: str = "",
    expected_source_version_id: int | None = None,
) -> Dict[str, Any]:
    uid = int(user_id)
    existing = list_managed_positions_for_account(user_id=uid, credential_id=credential_id)
    if any(_same_leg(row, fresh) for row in existing):
        raise PositionManagementError("该仓位已经由策略管理，请先同步持仓", status_code=409)

    market_type = _market_type(fresh.get("market_type") or position_ref.get("market_type"))
    symbol = _symbol(fresh.get("symbol"))
    size = _positive_number(fresh.get("size"), "持仓数量")
    entry_price = _positive_number(fresh.get("entry_price"), "开仓价")
    mark_price = _positive_number(fresh.get("mark_price"), "最新价格")
    leverage = _positive_number(fresh.get("leverage") or 1, "杠杆倍数")
    side = str(fresh.get("side") or "").strip().lower()
    inst_id = str(fresh.get("inst_id") or position_ref.get("inst_id") or "").strip()

    payload = dict(strategy_payload)
    entry_reason = payload.pop("entryReason", "")
    if not isinstance(entry_reason, str) or len(entry_reason) > 500:
        raise PositionManagementError("开仓原因必须是最多500字的文字")
    requested_timeframe = payload.pop("timeframe", None)
    managed_timeframe = (
        normalize_position_management_timeframe(requested_timeframe)
        if requested_timeframe is not None and str(requested_timeframe).strip()
        else ""
    )
    params = _object(payload.get("params"))
    if "fixed_stop_price" in params:
        try:
            fixed_stop = float(params["fixed_stop_price"])
        except (TypeError, ValueError) as exc:
            raise PositionManagementError("固定止损价必须是正数") from exc
        if not math.isfinite(fixed_stop) or fixed_stop <= 0:
            raise PositionManagementError("固定止损价必须是正数")
        if side == "long" and fixed_stop >= mark_price:
            raise PositionManagementError("多单固定止损价必须低于当前价格")
        if side == "short" and fixed_stop <= mark_price:
            raise PositionManagementError("空单固定止损价必须高于当前价格")
        params["fixed_stop_price"] = fixed_stop
    params["leverage"] = leverage
    managed_instrument = f"Crypto:{symbol}@{market_type}"
    params["managed_instrument"] = managed_instrument
    payload.update({
        "user_id": uid,
        "executionMode": "live",
        "credentialId": credential_id,
        "leverageEnabled": leverage > 1,
        "leverage": leverage,
        "params": params,
        "positionManagement": {
            "enabled": True,
            "auto_stop_when_flat": True,
            "instrument": managed_instrument,
            "side": side,
            **({"entry_reason": entry_reason.strip()} if entry_reason.strip() else {}),
            **({"timeframe": managed_timeframe} if managed_timeframe else {}),
            **({"discipline_adoption_key": discipline_adoption_key} if discipline_adoption_key else {}),
        },
    })
    service = get_strategy_service()
    # Run optional adapter policy immediately before the first mutation. Web
    # callers omit it; Agent callers can conservatively track creation attempts.
    if authorize_position is not None:
        authorize_position(fresh)
    strategy_id = int(service.create_strategy(payload))
    strategy = service.get_strategy(strategy_id, user_id=uid) or {}
    if expected_source_version_id is not None and int(strategy.get("source_version_id") or 0) != expected_source_version_id:
        cleaned = _delete_created_strategy(service, strategy_id=strategy_id, user_id=uid, reason="source_version_changed")
        suffix = _cleanup_failure_suffix(cleaned=cleaned, strategy_id=strategy_id)
        raise PositionManagementError(f"接管策略源码版本已变更{suffix}", status_code=409 if cleaned else 500)
    if not _strategy_monitors_position(strategy, symbol, market_type, side):
        cleaned = _delete_created_strategy(
            service,
            strategy_id=strategy_id,
            user_id=uid,
            reason="strategy_source_mismatch",
        )
        suffix = _cleanup_failure_suffix(cleaned=cleaned, strategy_id=strategy_id)
        raise PositionManagementError(
            f"策略源码没有订阅当前仓位品种，请选择对应品种的源码{suffix}",
            status_code=409 if cleaned else 500,
        )
    try:
        upsert_position(
            strategy_id=strategy_id,
            symbol=symbol,
            side=side,
            size=size,
            entry_price=entry_price,
            current_price=mark_price,
            highest_price=mark_price,
            lowest_price=mark_price,
            user_id=uid,
            market_type=market_type,
            credential_id=credential_id,
            inst_id=inst_id,
        )
    except Exception as exc:
        cleaned = _delete_created_strategy(
            service,
            strategy_id=strategy_id,
            user_id=uid,
            reason="position_registration_failed",
        )
        suffix = _cleanup_failure_suffix(cleaned=cleaned, strategy_id=strategy_id)
        raise PositionManagementError(f"创建策略后登记仓位失败{suffix}", status_code=500) from exc

    status = "stopped"
    warning = ""
    try:
        if not service.update_strategy_status(strategy_id, "running", user_id=uid):
            warning = "策略已创建并登记仓位，但自动启动失败，请手动启动"
        else:
            StrategyCommandRepository().enqueue(
                strategy_id=strategy_id,
                user_id=uid,
                command_type="start",
                idempotency_key=f"position-management:start:{strategy_id}",
            )
            status = "starting"
    except Exception as exc:
        logger.error(
            "Failed to auto-start managed strategy %s: %s",
            strategy_id,
            exc,
            exc_info=True,
        )
        try:
            service.update_strategy_status(strategy_id, "stopped", user_id=uid)
        except Exception:
            logger.error(
                "Failed to restore managed strategy %s to stopped state",
                strategy_id,
                exc_info=True,
            )
        warning = "策略已创建并登记仓位，但自动启动失败，请手动启动"

    try:
        if status == "starting":
            append_strategy_log(strategy_id, "info", "持仓管理策略已创建，等待 Trading Worker 启动")
        elif warning:
            append_strategy_log(strategy_id, "error", warning)
    except Exception:
        logger.warning("Failed to append managed strategy startup log: strategy=%s", strategy_id)

    result = {
        "strategy_id": strategy_id,
        "strategy_name": str(strategy.get("strategy_name") or payload.get("name") or ""),
        "status": status,
        "timeframe": str(strategy.get("timeframe") or ""),
        "symbol": symbol,
        "side": side,
        "size": str(fresh.get("size") or "0"),
        "entry_price": str(fresh.get("entry_price") or "0"),
        "mark_price": str(fresh.get("mark_price") or "0"),
        "leverage": str(fresh.get("leverage") or "1"),
    }
    if warning:
        result["warning"] = warning
    return result
