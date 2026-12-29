"""Wallet API: read-only status, releasing a reservation, and the manual
kill switch - for a strategy script (the Python Strategy Host client) and
for the /wallet page's own calls that need an apikey-authenticated path
rather than a session.

Setting the wallet's capital, caps and tiers is a session-authenticated
concern, not this public API - see blueprints/wallet.py.
"""

import os

from flask import jsonify, make_response, request
from flask_restx import Namespace, Resource
from marshmallow import ValidationError

from database.auth_db import get_username_by_apikey
from database.wallet_db import (
    get_or_create_wallet,
    get_tiers,
    roll_daily_window,
    set_kill_switch,
    tier_to_dict,
    wallet_to_dict,
)
from decimal import Decimal
from limiter import limiter
from services.wallet.guard import release_wallet_reservation
from utils.logging import get_logger

from .wallet_schema import WalletKillSwitchSchema, WalletReleaseSchema, WalletViewSchema

API_RATE_LIMIT = os.getenv("API_RATE_LIMIT", "10 per second")
api = Namespace("wallet", description="Wallet-capped auto-trading API")

logger = get_logger(__name__)

view_schema = WalletViewSchema()
release_schema = WalletReleaseSchema()
killswitch_schema = WalletKillSwitchSchema()


def _resolve_user(apikey: str):
    user_id = get_username_by_apikey(apikey)
    if not user_id:
        return None
    return user_id


@api.route("/view", strict_slashes=False)
class WalletView(Resource):
    @limiter.limit(API_RATE_LIMIT)
    def post(self):
        """Current wallet capital, caps, kill switch and tiers."""
        try:
            data = view_schema.load(request.json)
        except ValidationError as err:
            return make_response(jsonify({"status": "error", "message": err.messages}), 400)

        user_id = _resolve_user(data["apikey"])
        if not user_id:
            return make_response(jsonify({"status": "error", "message": "Invalid apikey"}), 403)

        try:
            wallet = get_or_create_wallet(user_id)
            roll_daily_window(wallet)
            response = wallet_to_dict(wallet)
            response["tiers"] = [tier_to_dict(t) for t in get_tiers(wallet.id)]
            response["status"] = "success"
            return make_response(jsonify(response), 200)
        except Exception:
            logger.exception("Unexpected error in wallet view endpoint")
            return make_response(
                jsonify({"status": "error", "message": "An unexpected error occurred"}), 500
            )


@api.route("/release", strict_slashes=False)
class WalletRelease(Resource):
    @limiter.limit(API_RATE_LIMIT)
    def post(self):
        """Release a capital reservation after a confirmed exit fill."""
        try:
            data = release_schema.load(request.json)
        except ValidationError as err:
            return make_response(jsonify({"status": "error", "message": err.messages}), 400)

        user_id = _resolve_user(data["apikey"])
        if not user_id:
            return make_response(jsonify({"status": "error", "message": "Invalid apikey"}), 403)

        try:
            release_wallet_reservation(
                user_id,
                data["wallet_tier"],
                capital_amount_inr=Decimal(str(data["capital_amount"])),
                realized_pnl_delta_inr=Decimal(str(data.get("realized_pnl", 0.0))),
                symbol=data.get("symbol"),
                exchange=data.get("exchange"),
                broker_order_id=data.get("broker_order_id"),
                reason=data.get("reason"),
                source=data.get("strategy"),
            )
            return make_response(jsonify({"status": "success", "message": "Reservation released."}), 200)
        except Exception:
            logger.exception("Unexpected error in wallet release endpoint")
            return make_response(
                jsonify({"status": "error", "message": "An unexpected error occurred"}), 500
            )


@api.route("/killswitch", strict_slashes=False)
class WalletKillSwitch(Resource):
    @limiter.limit(API_RATE_LIMIT)
    def post(self):
        """Manually activate or deactivate the kill switch."""
        try:
            data = killswitch_schema.load(request.json)
        except ValidationError as err:
            return make_response(jsonify({"status": "error", "message": err.messages}), 400)

        user_id = _resolve_user(data["apikey"])
        if not user_id:
            return make_response(jsonify({"status": "error", "message": "Invalid apikey"}), 403)

        try:
            wallet = get_or_create_wallet(user_id)
            set_kill_switch(wallet, data["active"], data.get("reason") or "Manually stopped.")
            state = "activated" if data["active"] else "cleared"
            return make_response(
                jsonify({"status": "success", "message": f"Kill switch {state}."}), 200
            )
        except Exception:
            logger.exception("Unexpected error in wallet killswitch endpoint")
            return make_response(
                jsonify({"status": "error", "message": "An unexpected error occurred"}), 500
            )
