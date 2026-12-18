"""持仓管理接口。"""

from flask import g, jsonify, request

from app.routes.strategy_blueprint import strategy_blp
from app.utils.auth import login_required
from app.utils.logger import get_logger


logger = get_logger(__name__)


@strategy_blp.route('/position-management/trade-history', methods=['GET'])
@login_required
def get_position_management_trade_history():
    """分页返回当前账户的持仓管理交易历史。"""
    credential_id = request.args.get('credential_id', type=int)
    if not credential_id:
        return jsonify({
            'code': 0,
            'msg': 'Missing credential_id',
            'data': {'items': [], 'total': 0, 'page': 1, 'page_size': 20},
        }), 400

    page = max(1, request.args.get('page', default=1, type=int) or 1)
    page_size = min(100, max(1, request.args.get('page_size', default=20, type=int) or 20))
    try:
        from app.services.live_trading.position_management_history import (
            list_position_management_trade_history,
        )

        result = list_position_management_trade_history(
            user_id=int(g.user_id),
            credential_id=int(credential_id),
            page=page,
            page_size=page_size,
        )
        return jsonify({'code': 1, 'msg': 'success', 'data': result})
    except Exception:
        logger.exception("get_position_management_trade_history failed")
        return jsonify({
            'code': 0,
            'msg': '加载交易历史失败',
            'data': {'items': [], 'total': 0, 'page': page, 'page_size': page_size},
        }), 500


_CREDENTIAL_SCHEMA = {"type": "integer", "minimum": 1}


@strategy_blp.route('/account/position-snapshot', methods=['GET'])
@strategy_blp.doc(security=[{"HumanJWT": []}], parameters=[
    {"in": "query", "name": "credential_id", "required": True, "schema": _CREDENTIAL_SCHEMA},
])
@login_required
def get_managed_position_snapshot():
    """从数据库读取登录用户的现货和合约持仓，不访问交易所。"""
    return _position_snapshot(request.args.get("credential_id"), refresh=False)


@strategy_blp.route('/account/position-snapshot', methods=['POST'])
@strategy_blp.doc(security=[{"HumanJWT": []}], requestBody={
    "required": True, "content": {"application/json": {"schema": {
        "type": "object", "required": ["credential_id"], "properties": {"credential_id": _CREDENTIAL_SCHEMA},
    }}},
})
@login_required
def sync_managed_position_snapshot():
    """主动同步当前账户现货与合约，整批保存后返回数据库回查结果。"""
    body = request.get_json(silent=True)
    return _position_snapshot(body.get("credential_id") if isinstance(body, dict) else None, refresh=True)


def _position_snapshot(value, *, refresh):
    from app.services.live_trading.position_snapshot_store import (
        SnapshotUnavailable, read_position_snapshot, sync_position_snapshot,
    )

    value = str(value)
    if not value.isascii() or not value.isdigit() or len(value) > 10 or int(value) <= 0:
        return jsonify(code=0, msg="invalid_credential_id", data=None), 400
    try:
        # 只使用登录身份，服务层校验凭证归属。失败不回退到旧仓位冒充同步成功。
        operation = sync_position_snapshot if refresh else read_position_snapshot
        snapshot = operation(user_id=int(g.user_id), credential_id=int(value))
        response = jsonify(code=1, msg="success", data=snapshot)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except PermissionError:
        return jsonify(code=0, msg="credential_not_found", data=None), 404
    except SnapshotUnavailable as exc:
        logger.warning("position_snapshot rejected credential=%s reason=%s", value, exc)
        return jsonify(code=0, msg=str(exc), data=None), 409
    except Exception:
        logger.exception("position_snapshot failed credential=%s refresh=%s", value, refresh)
        return jsonify(code=0, msg="position_snapshot_unavailable", data=None), 503


@strategy_blp.route('/account/managed-positions', methods=['GET'])
@login_required
def get_managed_account_positions():
    """只读返回当前凭证已登记在标准策略实例下的持仓。"""
    credential_id = request.args.get('credential_id', type=int)
    if not credential_id:
        return jsonify({
            'code': 0,
            'msg': 'Missing credential_id',
            'data': {'items': []},
        }), 400
    try:
        from app.services.live_trading.position_management import (
            list_managed_positions_for_account,
        )

        rows = list_managed_positions_for_account(
            user_id=int(g.user_id),
            credential_id=int(credential_id),
        )
        return jsonify({'code': 1, 'msg': 'success', 'data': {'items': rows}})
    except Exception:
        logger.exception("get_managed_account_positions failed")
        return jsonify({
            'code': 0,
            'msg': '加载持仓策略归属失败',
            'data': {'items': []},
        }), 500


@strategy_blp.route('/account/managed-strategies', methods=['POST'])
@login_required
def create_managed_account_strategy():
    """用标准策略创建流程接管交易所当前整笔仓位。"""
    payload = request.get_json(silent=True) or {}
    position_ref = payload.get("position")
    strategy_payload = payload.get("strategy")
    if not isinstance(position_ref, dict) or not isinstance(strategy_payload, dict):
        return jsonify({'code': 0, 'msg': '缺少仓位或策略配置', 'data': None}), 400
    try:
        from app.services.live_trading.position_management import (
            PositionManagementError,
            create_managed_strategy,
        )

        result = create_managed_strategy(
            user_id=int(g.user_id),
            position_ref=position_ref,
            strategy_payload=strategy_payload,
        )
        return jsonify({'code': 1, 'msg': '已创建持仓管理策略', 'data': result}), 201
    except PositionManagementError as exc:
        return jsonify({'code': 0, 'msg': str(exc), 'data': None}), exc.status_code
    except Exception:
        logger.exception("create_managed_account_strategy failed")
        return jsonify({'code': 0, 'msg': '创建持仓管理策略失败', 'data': None}), 500


@strategy_blp.route('/position-management/trade-history/<int:history_id>/reasons', methods=['PUT'])
@login_required
def update_managed_history_reasons(history_id):
    from app.services.live_trading.position_management_history import update_position_management_reasons
    payload = request.get_json(silent=True) or {}
    try:
        changed = update_position_management_reasons(user_id=int(g.user_id), history_id=history_id,
            entry_reason=payload.get('entry_reason', ''), exit_reason=payload.get('exit_reason', ''))
        if not changed:
            return jsonify({'code': 0, 'msg': '交易历史不存在'}), 404
        return jsonify({'code': 1, 'msg': '已保存原因'})
    except ValueError as exc:
        return jsonify({'code': 0, 'msg': str(exc)}), 400
    except Exception:
        logger.exception('保存交易原因失败')
        return jsonify({'code': 0, 'msg': '保存原因失败'}), 500
