"""The wallet guard: the one gate every auto-placed order must clear.

``decide()`` is the pure core - plain values in, a plain decision out, no
database or broker I/O - so its rules can be unit tested without a database
and so the arithmetic in CLAUDE.md's "pure core" convention
(``services/risk/``) is not duplicated with a different bug in each copy.
``enforce_wallet_guard()`` is the one function callers actually use: it reads
the wallet and tier rows, calls ``decide()``, and persists the result
(a reservation on approval, an audit-only row on rejection).

Checks, in order: kill switch, live/sandbox consent, the tier's live
percentage cap (recomputed from the wallet's CURRENT capital - see
database/wallet_db.py), the tier's own per-trade and daily-loss caps, the
wallet-wide capital and daily-loss caps, open-position count, and the
order-rate ceiling. The order-rate ceiling is a deliberate compliance
mechanism (see database/wallet_db.DEFAULT_MIN_SECONDS_BETWEEN_ORDERS), not
only a safety margin.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from database import wallet_db
from utils.logging import get_logger

logger = get_logger(__name__)

ZERO = Decimal("0.00")


@dataclass(frozen=True)
class WalletSnapshot:
    """Plain values read off the Wallet row, for the pure decision core."""

    wallet_capital_inr: Decimal
    deployed_capital_inr: Decimal
    max_daily_loss_inr: Decimal | None
    max_open_positions: int
    min_seconds_between_orders: Decimal
    today_realized_pnl_inr: Decimal
    kill_switch_active: bool
    mode: str
    last_order_at: datetime | None
    open_position_count: int


@dataclass(frozen=True)
class TierSnapshot:
    """Plain values read off the WalletTier row."""

    tier_name: str
    target_pct: Decimal
    absolute_cap_inr: Decimal | None
    max_per_trade_inr: Decimal | None
    max_daily_loss_inr: Decimal | None
    deployed_capital_inr: Decimal
    today_realized_pnl_inr: Decimal
    allowed_strategy_tags: list[str] | None


@dataclass(frozen=True)
class GuardResult:
    allowed: bool
    reason: str
    order_value_inr: Decimal
    tier_available_inr: Decimal | None = None
    wallet_available_inr: Decimal | None = None


def tier_live_cap(wallet_capital_inr: Decimal, tier: TierSnapshot) -> Decimal:
    """The tier's spending ceiling right now: a percentage of CURRENT wallet
    capital, capped by the optional absolute ceiling if that is lower.
    """
    pct_cap = (wallet_capital_inr * tier.target_pct) / Decimal("100")
    if tier.absolute_cap_inr is not None:
        return min(pct_cap, tier.absolute_cap_inr)
    return pct_cap


def decide(
    wallet: WalletSnapshot,
    tier: TierSnapshot,
    *,
    action: str,
    quantity: int,
    estimated_price: Decimal,
    source_tag: str | None,
    is_live: bool,
    now: datetime,
) -> GuardResult:
    """Approve or reject one order. No I/O - every input is a plain value."""
    order_value = (Decimal(quantity) * estimated_price).quantize(Decimal("0.01"))

    if wallet.kill_switch_active:
        return GuardResult(False, "Kill switch is active for today. No new entries.", order_value)

    if is_live and wallet.mode != "live":
        return GuardResult(
            False,
            "This wallet has not been switched to Live. Confirm Live mode on the "
            "/wallet page before this strategy can place real orders.",
            order_value,
        )

    if (
        tier.allowed_strategy_tags
        and source_tag
        and source_tag not in tier.allowed_strategy_tags
    ):
        return GuardResult(
            False, f"Strategy '{source_tag}' is not permitted to trade the '{tier.tier_name}' tier.", order_value
        )

    tier_cap = tier_live_cap(wallet.wallet_capital_inr, tier)
    tier_available = tier_cap - tier.deployed_capital_inr
    if order_value > tier_available:
        return GuardResult(
            False,
            f"Order value Rs {order_value} exceeds the '{tier.tier_name}' tier's remaining "
            f"headroom of Rs {tier_available}.",
            order_value,
            tier_available_inr=tier_available,
        )

    if tier.max_per_trade_inr is not None and order_value > tier.max_per_trade_inr:
        return GuardResult(
            False,
            f"Order value Rs {order_value} exceeds the '{tier.tier_name}' tier's per-trade cap "
            f"of Rs {tier.max_per_trade_inr}.",
            order_value,
        )

    if tier.max_daily_loss_inr is not None and tier.today_realized_pnl_inr <= -tier.max_daily_loss_inr:
        return GuardResult(
            False,
            f"The '{tier.tier_name}' tier has hit its daily loss limit of Rs "
            f"{tier.max_daily_loss_inr}. No new entries from this tier today.",
            order_value,
        )

    wallet_available = wallet.wallet_capital_inr - wallet.deployed_capital_inr
    if order_value > wallet_available:
        return GuardResult(
            False,
            f"Order value Rs {order_value} exceeds the wallet's remaining headroom of "
            f"Rs {wallet_available}.",
            order_value,
            wallet_available_inr=wallet_available,
        )

    if (
        wallet.max_daily_loss_inr is not None
        and wallet.today_realized_pnl_inr <= -wallet.max_daily_loss_inr
    ):
        return GuardResult(
            False,
            f"The wallet has hit its daily loss limit of Rs {wallet.max_daily_loss_inr}. "
            "No new entries today.",
            order_value,
        )

    if action.upper() == "BUY" and wallet.open_position_count >= wallet.max_open_positions:
        return GuardResult(
            False,
            f"Already at the maximum of {wallet.max_open_positions} open position(s).",
            order_value,
        )

    if wallet.last_order_at is not None:
        elapsed = (now - wallet.last_order_at).total_seconds()
        if elapsed < float(wallet.min_seconds_between_orders):
            return GuardResult(
                False,
                f"Order rate ceiling: wait {float(wallet.min_seconds_between_orders) - elapsed:.1f}"
                " more second(s) before the next order.",
                order_value,
            )

    return GuardResult(
        True,
        "Approved.",
        order_value,
        tier_available_inr=tier_available,
        wallet_available_inr=wallet_available,
    )


def _wallet_snapshot(wallet: wallet_db.Wallet) -> WalletSnapshot:
    return WalletSnapshot(
        wallet_capital_inr=wallet.wallet_capital_inr or ZERO,
        deployed_capital_inr=wallet.deployed_capital_inr or ZERO,
        max_daily_loss_inr=wallet.max_daily_loss_inr,
        max_open_positions=wallet.max_open_positions,
        min_seconds_between_orders=wallet.min_seconds_between_orders or ZERO,
        today_realized_pnl_inr=wallet.today_realized_pnl_inr or ZERO,
        kill_switch_active=bool(wallet.kill_switch_active),
        mode=wallet.mode,
        last_order_at=wallet.last_order_at,
        open_position_count=wallet_db.open_position_count(wallet.id),
    )


def _tier_snapshot(tier: wallet_db.WalletTier) -> TierSnapshot:
    return TierSnapshot(
        tier_name=tier.tier_name,
        target_pct=tier.target_pct,
        absolute_cap_inr=tier.absolute_cap_inr,
        max_per_trade_inr=tier.max_per_trade_inr,
        max_daily_loss_inr=tier.max_daily_loss_inr,
        deployed_capital_inr=tier.deployed_capital_inr or ZERO,
        today_realized_pnl_inr=tier.today_realized_pnl_inr or ZERO,
        allowed_strategy_tags=tier.allowed_strategy_tags,
    )


def enforce_wallet_guard(
    user_id: str,
    tier_name: str,
    *,
    symbol: str,
    exchange: str,
    action: str,
    quantity: int,
    estimated_price: Decimal,
    is_live: bool,
    source: str | None = None,
) -> GuardResult:
    """Check and, on approval, reserve capital for one order.

    Callers: services/place_order_service.py::place_order_with_auth and
    services/place_smart_order_service.py, immediately after a strategy's
    own ``tier_name`` is known and before the order reaches sandbox or the
    broker. Both record a 'rejected' ledger row even on refusal, because a
    refusal the strategy never saw is exactly the kind of silent gap that
    makes a system impossible to audit after the fact.
    """
    wallet = wallet_db.get_or_create_wallet(user_id)
    wallet_db.roll_daily_window(wallet)

    tier = wallet_db.get_tier(wallet.id, tier_name)
    if tier is None:
        result = GuardResult(False, f"No wallet tier named '{tier_name}' is configured.", ZERO)
        wallet_db.append_ledger(
            wallet.id,
            "rejected",
            tier_name=tier_name,
            symbol=symbol,
            exchange=exchange,
            action=action,
            quantity=quantity,
            estimated_price=estimated_price,
            reason=result.reason,
            source=source,
        )
        return result

    result = decide(
        _wallet_snapshot(wallet),
        _tier_snapshot(tier),
        action=action,
        quantity=quantity,
        estimated_price=estimated_price,
        source_tag=source,
        is_live=is_live,
        now=wallet_db.ist_now_naive(),
    )

    if not result.allowed:
        wallet_db.append_ledger(
            wallet.id,
            "rejected",
            tier_name=tier_name,
            symbol=symbol,
            exchange=exchange,
            action=action,
            quantity=quantity,
            estimated_price=estimated_price,
            reason=result.reason,
            source=source,
        )
        logger.info("Wallet guard rejected order for user_id=%s: %s", user_id, result.reason)
        return result

    wallet.deployed_capital_inr = (wallet.deployed_capital_inr or ZERO) + result.order_value_inr
    wallet.last_order_at = wallet_db.ist_now_naive()
    tier.deployed_capital_inr = (tier.deployed_capital_inr or ZERO) + result.order_value_inr
    wallet_db.db_session.commit()

    wallet_db.append_ledger(
        wallet.id,
        "reserved",
        tier_name=tier_name,
        symbol=symbol,
        exchange=exchange,
        action=action,
        quantity=quantity,
        estimated_price=estimated_price,
        capital_delta_inr=result.order_value_inr,
        reason="Approved and reserved.",
        source=source,
    )
    return result


def maybe_enforce_from_order_data(
    order_data: dict[str, Any], api_key: str, *, is_live: bool
) -> tuple[bool, dict[str, Any], int] | None:
    """Gate one order if, and only if, it opts in with a ``wallet_tier`` field.

    Returns None when the order does not name a ``wallet_tier`` - every
    existing order flow in OpenAlgo is unaffected, since this feature is new
    and must not change behaviour for orders that never asked for it.
    Returns an ``(ok, response, status_code)`` tuple, the exact shape
    ``place_order_with_auth``/``place_smart_order`` already return to their
    own callers, when the order DOES name a tier - so the call site is a
    single early return.
    """
    tier_name = order_data.get("wallet_tier")
    if not tier_name:
        return None

    if not api_key:
        return False, {
            "status": "error",
            "message": "wallet_tier was set but no apikey was provided to resolve the wallet.",
        }, 400

    from database.auth_db import get_username_by_apikey

    user_id = get_username_by_apikey(api_key)
    if not user_id:
        return False, {"status": "error", "message": "Invalid apikey for wallet lookup."}, 403

    quantity = int(order_data.get("quantity") or 0)
    symbol = str(order_data.get("symbol", ""))
    exchange = str(order_data.get("exchange", ""))
    action = str(order_data.get("action", ""))

    estimated_price = _resolve_estimated_price(order_data, symbol, exchange)
    if estimated_price is None:
        return False, {
            "status": "error",
            "message": (
                "Could not determine a price to size this order against the wallet "
                "(no price on the order and no live quote available). Refusing rather "
                "than risking an unbounded market order against the wallet cap."
            ),
        }, 422

    result = enforce_wallet_guard(
        user_id,
        str(tier_name),
        symbol=symbol,
        exchange=exchange,
        action=action,
        quantity=quantity,
        estimated_price=estimated_price,
        is_live=is_live,
        source=order_data.get("strategy") or None,
    )
    if result.allowed:
        return None
    return False, {"status": "error", "message": result.reason, "mode": "wallet"}, 403


def _resolve_estimated_price(order_data: dict[str, Any], symbol: str, exchange: str) -> Decimal | None:
    price = order_data.get("price")
    try:
        price_val = Decimal(str(price)) if price not in (None, "", "0") else None
    except Exception:
        price_val = None
    if price_val and price_val > ZERO:
        return price_val

    try:
        from services.market_data_service import get_ltp_value

        ltp = get_ltp_value(symbol, exchange)
    except Exception:
        logger.exception("Could not fetch LTP for wallet sizing on %s:%s", exchange, symbol)
        return None
    if ltp is None or ltp <= 0:
        return None
    return Decimal(str(ltp))


def release_wallet_reservation(
    user_id: str,
    tier_name: str,
    *,
    capital_amount_inr: Decimal,
    realized_pnl_delta_inr: Decimal = ZERO,
    symbol: str | None = None,
    exchange: str | None = None,
    broker_order_id: str | None = None,
    reason: str | None = None,
    source: str | None = None,
) -> None:
    """Release a reservation on fill/exit and true up realized P&L.

    Called once a fill or an exit is confirmed. If the release pushes
    today's realized loss past either cap, the kill switch trips immediately
    - the same halt a breach discovered at the next guard check would cause,
    just not deferred until the next order attempt.
    """
    wallet = wallet_db.get_or_create_wallet(user_id)
    tier = wallet_db.get_tier(wallet.id, tier_name)

    wallet.deployed_capital_inr = max(
        ZERO, (wallet.deployed_capital_inr or ZERO) - capital_amount_inr
    )
    wallet.today_realized_pnl_inr = (wallet.today_realized_pnl_inr or ZERO) + realized_pnl_delta_inr
    if tier is not None:
        tier.deployed_capital_inr = max(ZERO, (tier.deployed_capital_inr or ZERO) - capital_amount_inr)
        tier.today_realized_pnl_inr = (
            tier.today_realized_pnl_inr or ZERO
        ) + realized_pnl_delta_inr

    breached_wallet = (
        wallet.max_daily_loss_inr is not None
        and wallet.today_realized_pnl_inr <= -wallet.max_daily_loss_inr
    )
    breached_tier = (
        tier is not None
        and tier.max_daily_loss_inr is not None
        and tier.today_realized_pnl_inr <= -tier.max_daily_loss_inr
    )
    if (breached_wallet or breached_tier) and not wallet.kill_switch_active:
        wallet.kill_switch_active = True
        wallet.kill_switch_reason = (
            f"Daily loss limit breached (wallet realized P&L Rs {wallet.today_realized_pnl_inr})."
        )
        wallet.kill_switch_at = wallet_db.ist_now_naive()

    wallet_db.db_session.commit()

    wallet_db.append_ledger(
        wallet.id,
        "released",
        tier_name=tier_name,
        symbol=symbol,
        exchange=exchange,
        capital_delta_inr=capital_amount_inr,
        realized_pnl_delta_inr=realized_pnl_delta_inr,
        broker_order_id=broker_order_id,
        reason=reason or "Position released.",
        source=source,
    )
