"""M01 行情摘要的只读 Agent Gateway 入口。"""

from datetime import datetime, timezone

from flask import request

from app.market.summary import build_summary, validate_request
from app.utils.agent_auth import SCOPE_R, agent_required, instrument_allowed, market_allowed

from . import agent_v1_bp
from ._helpers import envelope, error


@agent_v1_bp.route("/market-summary", methods=["POST"])
@agent_required(SCOPE_R)
def market_summary():
    # POST 承载批次结构，沿用 R 权限；只读公开行情，不进入分析队列或交易流程。
    if not market_allowed("Crypto"):
        return error(403, "market_forbidden", http=403)
    if request.content_length and request.content_length > 32768:
        return error(413, "request_too_large", http=413)
    try:
        options = validate_request(request.get_json(silent=True), datetime.now(timezone.utc))
    except ValueError as exc:
        return error(400, str(exc))
    return envelope(build_summary(options, instrument_allowed))
