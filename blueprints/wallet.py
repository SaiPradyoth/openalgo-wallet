# blueprints/wallet.py
#
# Session-authenticated control surface for the wallet-capped auto-trader:
# setting capital and risk tiers, switching Sandbox/Live, the manual kill
# switch, the ledger, and nightly-summary history. This never takes custody
# of money - it only ever declares a software ceiling on the user's own,
# already-connected broker account. See docs/WALLET_AUTOTRADER.md.
#
# The apikey-authenticated counterpart a strategy script calls is
# restx_api/wallet.py (/api/v1/wallet/*) - that one is read/release/
# killswitch only; capital and tier configuration stays here, session-only,
# because a leaked apikey must never be able to change how much money an
# automated strategy is allowed to risk.

from decimal import Decimal, InvalidOperation

from flask import Blueprint, jsonify, request, session

from database.wallet_db import (
    TierConfig,
    append_ledger,
    get_or_create_wallet,
    get_tiers,
    recent_ledger,
    replace_tiers,
    roll_daily_window,
    set_kill_switch,
    set_mode,
    set_wallet_capital,
    set_wallet_caps,
    tier_to_dict,
    wallet_to_dict,
)
from database.wallet_db import WalletDailySummary, db_session
from utils.logging import get_logger
from utils.session import check_session_validity

logger = get_logger(__name__)

wallet_bp = Blueprint("wallet_bp", __name__, url_prefix="/wallet")


def _decimal(value, field):
    if value is None:
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"'{field}' must be a number.") from exc
    if d < 0:
        raise ValueError(f"'{field}' cannot be negative.")
    return d


@wallet_bp.route("/api/config", methods=["GET"])
@check_session_validity
def get_config():
    user_id = session.get("user")
    wallet = get_or_create_wallet(user_id)
    roll_daily_window(wallet)
    data = wallet_to_dict(wallet)
    data["tiers"] = [tier_to_dict(t) for t in get_tiers(wallet.id)]
    return jsonify({"status": "success", **data})


@wallet_bp.route("/api/config", methods=["POST"])
@check_session_validity
def update_config():
    """Set wallet capital, wallet-wide caps, and the tier split.

    Expects JSON:
        {
          "wallet_capital_inr": 5000,
          "max_daily_loss_inr": 500,
          "max_open_positions": 3,
          "min_seconds_between_orders": 5,
          "tiers": [
            {"tier_name": "safe", "target_pct": 40, "absolute_cap_inr": null,
             "max_per_trade_inr": 500, "max_daily_loss_inr": 100},
            ...
          ]
        }
    Any field may be omitted to leave it unchanged; "tiers", if present,
    replaces the whole tier set in one transaction.
    """
    user_id = session.get("user")
    data = request.get_json(silent=True) or {}

    try:
        wallet = get_or_create_wallet(user_id)

        if "wallet_capital_inr" in data:
            set_wallet_capital(user_id, _decimal(data["wallet_capital_inr"], "wallet_capital_inr"))

        set_wallet_caps(
            user_id,
            max_daily_loss_inr=_decimal(data.get("max_daily_loss_inr"), "max_daily_loss_inr"),
            max_open_positions=(
                int(data["max_open_positions"]) if "max_open_positions" in data else None
            ),
            min_seconds_between_orders=_decimal(
                data.get("min_seconds_between_orders"), "min_seconds_between_orders"
            ),
        )

        if "tiers" in data:
            tiers = [
                TierConfig(
                    tier_name=str(t["tier_name"]).strip().lower(),
                    target_pct=_decimal(t["target_pct"], "target_pct"),
                    absolute_cap_inr=_decimal(t.get("absolute_cap_inr"), "absolute_cap_inr"),
                    max_per_trade_inr=_decimal(t.get("max_per_trade_inr"), "max_per_trade_inr"),
                    max_daily_loss_inr=_decimal(t.get("max_daily_loss_inr"), "max_daily_loss_inr"),
                    allowed_strategy_tags=t.get("allowed_strategy_tags"),
                )
                for t in data["tiers"]
            ]
            replace_tiers(wallet.id, tiers)

    except (ValueError, KeyError) as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except Exception:
        logger.exception("Error updating wallet config for user_id=%s", user_id)
        return jsonify({"status": "error", "message": "Could not update wallet configuration."}), 500

    wallet = get_or_create_wallet(user_id)
    response = wallet_to_dict(wallet)
    response["tiers"] = [tier_to_dict(t) for t in get_tiers(wallet.id)]
    response["status"] = "success"
    response["message"] = "Wallet configuration updated."
    return jsonify(response)


@wallet_bp.route("/api/mode", methods=["POST"])
@check_session_validity
def update_mode():
    """Switch Sandbox/Live. Switching to Live requires an explicit ack sentence.

    Expects JSON: {"mode": "live", "ack": "I understand ..."}
    """
    user_id = session.get("user")
    data = request.get_json(silent=True) or {}
    mode = data.get("mode")
    if mode not in ("sandbox", "live"):
        return jsonify({"status": "error", "message": "mode must be 'sandbox' or 'live'"}), 400
    try:
        wallet = set_mode(user_id, mode, live_ack_text=data.get("ack"))
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    return jsonify({"status": "success", "message": f"Wallet mode set to {mode}.", **wallet_to_dict(wallet)})


@wallet_bp.route("/api/killswitch", methods=["POST"])
@check_session_validity
def update_killswitch():
    """Manual kill switch. Expects JSON: {"active": true, "reason": "..."}."""
    user_id = session.get("user")
    data = request.get_json(silent=True) or {}
    if "active" not in data:
        return jsonify({"status": "error", "message": "Missing 'active' field"}), 400
    wallet = get_or_create_wallet(user_id)
    active = bool(data["active"])
    set_kill_switch(wallet, active, data.get("reason") or "Manually stopped from /wallet.")
    if not active:
        append_ledger(wallet.id, "released", capital_delta_inr=Decimal("0.00"), reason="Kill switch cleared.")
    state = "activated" if active else "cleared"
    return jsonify({"status": "success", "message": f"Kill switch {state}."})


@wallet_bp.route("/api/ledger", methods=["GET"])
@check_session_validity
def get_ledger():
    user_id = session.get("user")
    wallet = get_or_create_wallet(user_id)
    limit = min(int(request.args.get("limit", 100)), 500)
    rows = recent_ledger(wallet.id, limit=limit)
    return jsonify({
        "status": "success",
        "entries": [
            {
                "id": r.id,
                "tier_name": r.tier_name,
                "entry_type": r.entry_type,
                "symbol": r.symbol,
                "exchange": r.exchange,
                "action": r.action,
                "quantity": r.quantity,
                "estimated_price": float(r.estimated_price) if r.estimated_price is not None else None,
                "capital_delta_inr": float(r.capital_delta_inr or 0),
                "realized_pnl_delta_inr": float(r.realized_pnl_delta_inr or 0),
                "reason": r.reason,
                "source": r.source,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    })


@wallet_bp.route("/api/summaries", methods=["GET"])
@check_session_validity
def get_summaries():
    user_id = session.get("user")
    wallet = get_or_create_wallet(user_id)
    limit = min(int(request.args.get("limit", 30)), 180)
    rows = (
        db_session.query(WalletDailySummary)
        .filter_by(wallet_id=wallet.id)
        .order_by(WalletDailySummary.summary_date.desc())
        .limit(limit)
        .all()
    )
    return jsonify({
        "status": "success",
        "summaries": [
            {
                "summary_date": r.summary_date,
                "trade_count": r.trade_count,
                "realized_pnl_inr": float(r.realized_pnl_inr or 0),
                "summary_text": r.summary_text,
                "delivered_channels": r.delivered_channels,
            }
            for r in rows
        ],
    })
