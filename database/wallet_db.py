# database/wallet_db.py
"""Persistence for the wallet-capped auto-trader: capital ring-fence, risk
tiers, the order-by-order audit ledger, and nightly summaries.

Four tables:

- ``wallet``              one row per user: total capital, wallet-wide caps,
                           kill switch, sandbox/live mode, live consent
- ``wallet_tier``         risk-bucket sub-allocation (e.g. safe/medium/risky)
- ``wallet_ledger``       append-only: every reservation, release and
                           rejection, tagged by tier - the audit trail
- ``wallet_daily_summary``one row per trading day: the nightly AI debrief

The wallet never represents money the app holds or moves. It is a
software-enforced ceiling on how much of the user's OWN, already-funded
broker account an automated strategy may deploy. Nothing here talks to a
bank, a UPI handle or a payment gateway; the broker remains the only place
the user's money actually sits. See docs/WALLET_AUTOTRADER.md.

A tier's live spending cap is never stored - it is computed fresh on every
guard check as ``min(wallet_capital_inr * target_pct / 100, absolute_cap_inr
or infinity)``. Storing a snapshot would go stale the moment the wallet's
balance changes from realized P&L, which is exactly the case a fixed-rupee
split cannot handle cleanly: a loss could leave tiers summing to more than
what is actually left, and a gain would leave them flat instead of
compounding. Recomputing from the current balance on every check means a
loss shrinks every tier proportionally the instant it is realized, and a
gain grows them proportionally, with the user's chosen risk split unchanged
either way.

Money is ``Numeric(18, 2)``, matching database/sandbox_db.py and
database/strategy_module_db.py. Read helpers convert to float at the
boundary so Decimal never reaches jsonify.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytz
from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import scoped_session, sessionmaker

from database.engine_factory import create_db_engine
from utils.logging import get_logger

logger = get_logger(__name__)

IST = pytz.timezone("Asia/Kolkata")

engine = create_db_engine()
db_session = scoped_session(sessionmaker(autocommit=False, autoflush=False, bind=engine))
Base = declarative_base()
Base.query = db_session.query_property()

ZERO = Decimal("0.00")

#: Default order-rate floor. Intentionally far under SEBI's retail-algo
#: 10-orders/second threshold (circular of 4 Feb 2025, binding on all brokers
#: from 1 April 2026): above that rate an algo must be registered with the
#: exchange through the broker and carry its own algo ID. A self-use
#: deployment that never gets close to the threshold stays in the simpler,
#: broker-tagged exemption band. This is a deliberate compliance choice, not
#: a performance knob - config can only raise this floor, never lower it.
DEFAULT_MIN_SECONDS_BETWEEN_ORDERS = Decimal("5.00")
MIN_SECONDS_BETWEEN_ORDERS_FLOOR = Decimal("1.00")

VALID_MODES = ("sandbox", "live")
VALID_ENTRY_TYPES = ("reserved", "released", "rejected")


def ist_today_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def ist_now_naive() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


class Wallet(Base):
    """One wallet per user: capital, wallet-wide caps, kill switch, mode."""

    __tablename__ = "wallet"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String(80), nullable=False, unique=True, index=True)

    wallet_capital_inr = Column(Numeric(18, 2), nullable=False, default=ZERO)
    deployed_capital_inr = Column(Numeric(18, 2), nullable=False, default=ZERO)

    max_daily_loss_inr = Column(Numeric(18, 2), nullable=True)
    max_open_positions = Column(Integer, nullable=False, default=10)
    min_seconds_between_orders = Column(
        Numeric(6, 2), nullable=False, default=DEFAULT_MIN_SECONDS_BETWEEN_ORDERS
    )

    today_date = Column(String(10), nullable=True)  # IST 'YYYY-MM-DD'
    today_realized_pnl_inr = Column(Numeric(18, 2), nullable=False, default=ZERO)

    kill_switch_active = Column(Boolean, nullable=False, default=False)
    kill_switch_reason = Column(Text, nullable=True)
    kill_switch_at = Column(DateTime, nullable=True)

    #: Mirrors the broader get_analyze_mode() switch but is the wallet's own
    #: record of what the user explicitly set it up for, so a wallet created
    #: in Sandbox cannot drift into Live just because the global toggle did.
    mode = Column(String(10), nullable=False, default="sandbox")
    live_ack_at = Column(DateTime, nullable=True)
    live_ack_text = Column(Text, nullable=True)

    last_order_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, nullable=False, default=func.now())
    updated_at = Column(DateTime, nullable=False, default=func.now(), onupdate=func.now())

    __table_args__ = (CheckConstraint("mode IN ('sandbox', 'live')", name="check_wallet_mode"),)


class WalletTier(Base):
    """A risk-bucket sub-allocation of a wallet (e.g. safe / medium / risky)."""

    __tablename__ = "wallet_tier"

    id = Column(Integer, primary_key=True, autoincrement=True)
    wallet_id = Column(Integer, ForeignKey("wallet.id"), nullable=False, index=True)

    tier_name = Column(String(40), nullable=False)
    #: Percentage (0-100) of the wallet's CURRENT wallet_capital_inr. Never a
    #: fixed rupee amount - see module docstring.
    target_pct = Column(Numeric(5, 2), nullable=False)
    #: Optional hard rupee ceiling that wins when lower than the percentage
    #: would allow, for a user who wants a tier capped regardless of growth.
    absolute_cap_inr = Column(Numeric(18, 2), nullable=True)

    max_per_trade_inr = Column(Numeric(18, 2), nullable=True)
    max_daily_loss_inr = Column(Numeric(18, 2), nullable=True)

    #: Which strategy scripts may draw from this tier (list[str]), or None
    #: for "any strategy that declares this tier_name may use it".
    allowed_strategy_tags = Column(JSON, nullable=True)

    deployed_capital_inr = Column(Numeric(18, 2), nullable=False, default=ZERO)
    today_realized_pnl_inr = Column(Numeric(18, 2), nullable=False, default=ZERO)

    created_at = Column(DateTime, nullable=False, default=func.now())
    updated_at = Column(DateTime, nullable=False, default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("wallet_id", "tier_name", name="uq_wallet_tier_name"),
        CheckConstraint("target_pct >= 0 AND target_pct <= 100", name="check_tier_pct_range"),
    )


class WalletLedger(Base):
    """Append-only audit trail: every reservation, release and rejection."""

    __tablename__ = "wallet_ledger"

    id = Column(Integer, primary_key=True, autoincrement=True)
    wallet_id = Column(Integer, ForeignKey("wallet.id"), nullable=False, index=True)
    tier_name = Column(String(40), nullable=True, index=True)

    entry_type = Column(String(20), nullable=False)  # reserved | released | rejected
    symbol = Column(String(50), nullable=True)
    exchange = Column(String(20), nullable=True)
    action = Column(String(10), nullable=True)
    quantity = Column(Integer, nullable=True)
    estimated_price = Column(Numeric(18, 2), nullable=True)
    capital_delta_inr = Column(Numeric(18, 2), nullable=False, default=ZERO)
    realized_pnl_delta_inr = Column(Numeric(18, 2), nullable=False, default=ZERO)
    broker_order_id = Column(String(100), nullable=True, index=True)
    #: Why a rejection was rejected, or a short note on an approval/release.
    reason = Column(Text, nullable=True)
    #: Which strategy/script this came from, for the nightly summary to group by.
    source = Column(String(80), nullable=True)

    created_at = Column(DateTime, nullable=False, default=func.now(), index=True)

    __table_args__ = (
        Index("idx_wallet_ledger_wallet_created", "wallet_id", "created_at"),
        CheckConstraint(
            "entry_type IN ('reserved', 'released', 'rejected')", name="check_ledger_entry_type"
        ),
    )


class WalletDailySummary(Base):
    """One row per trading day: the nightly AI debrief, persisted for history."""

    __tablename__ = "wallet_daily_summary"

    id = Column(Integer, primary_key=True, autoincrement=True)
    wallet_id = Column(Integer, ForeignKey("wallet.id"), nullable=False, index=True)
    summary_date = Column(String(10), nullable=False)  # IST 'YYYY-MM-DD'

    trade_count = Column(Integer, nullable=False, default=0)
    realized_pnl_inr = Column(Numeric(18, 2), nullable=False, default=ZERO)
    summary_text = Column(Text, nullable=False)
    #: Which notification channels it was successfully pushed to, e.g. ["telegram"].
    delivered_channels = Column(JSON, nullable=True)

    created_at = Column(DateTime, nullable=False, default=func.now())

    __table_args__ = (
        UniqueConstraint("wallet_id", "summary_date", name="uq_wallet_summary_date"),
    )


def init_db() -> None:
    """Create the wallet tables if they are not already there. Idempotent."""
    Base.metadata.create_all(bind=engine)
    logger.info("Wallet tables initialized")


# ---------------------------------------------------------------------------
# Wallet row helpers
# ---------------------------------------------------------------------------


def get_wallet(user_id: str) -> Wallet | None:
    return db_session.query(Wallet).filter_by(user_id=user_id).first()


def get_or_create_wallet(user_id: str) -> Wallet:
    """The user's wallet, creating a zero-capital Sandbox-mode one if none exists.

    A brand-new wallet starts at zero capital and Sandbox mode on purpose: a
    user must explicitly set a capital number and explicitly flip to Live
    before anything can trade, rather than a default that silently permits
    orders sized against an unset wallet.
    """
    wallet = get_wallet(user_id)
    if wallet is not None:
        return wallet
    wallet = Wallet(
        user_id=user_id,
        wallet_capital_inr=ZERO,
        deployed_capital_inr=ZERO,
        mode="sandbox",
        today_date=ist_today_str(),
        today_realized_pnl_inr=ZERO,
    )
    db_session.add(wallet)
    db_session.commit()
    logger.info("Created wallet for user_id=%s", user_id)
    return wallet


def roll_daily_window(wallet: Wallet) -> None:
    """Reset today's realized P&L (wallet- and tier-level) when IST date has rolled.

    Called at the top of every guard check so a kill switch tripped on a
    daily-loss breach always clears itself the next trading day rather than
    needing a manual reset or its own scheduled job.
    """
    today = ist_today_str()
    if wallet.today_date == today:
        return
    wallet.today_date = today
    wallet.today_realized_pnl_inr = ZERO
    wallet.kill_switch_active = False
    wallet.kill_switch_reason = None
    wallet.kill_switch_at = None
    for tier in get_tiers(wallet.id):
        tier.today_realized_pnl_inr = ZERO
    db_session.commit()


def set_wallet_capital(user_id: str, wallet_capital_inr: Decimal) -> Wallet:
    wallet = get_or_create_wallet(user_id)
    wallet.wallet_capital_inr = wallet_capital_inr
    db_session.commit()
    return wallet


def set_wallet_caps(
    user_id: str,
    *,
    max_daily_loss_inr: Decimal | None = None,
    max_open_positions: int | None = None,
    min_seconds_between_orders: Decimal | None = None,
) -> Wallet:
    wallet = get_or_create_wallet(user_id)
    if max_daily_loss_inr is not None:
        wallet.max_daily_loss_inr = max_daily_loss_inr
    if max_open_positions is not None:
        wallet.max_open_positions = max_open_positions
    if min_seconds_between_orders is not None:
        # Config can only tighten the floor, never loosen it past the
        # compliance-driven minimum - see MIN_SECONDS_BETWEEN_ORDERS_FLOOR.
        wallet.min_seconds_between_orders = max(
            min_seconds_between_orders, MIN_SECONDS_BETWEEN_ORDERS_FLOOR
        )
    db_session.commit()
    return wallet


def set_mode(user_id: str, mode: str, live_ack_text: str | None = None) -> Wallet:
    """Switch Sandbox/Live. Switching TO live requires an ack sentence and
    records when consent was given - the audit trail behind "self-use,
    at your own risk" actually meaning something.
    """
    if mode not in VALID_MODES:
        raise ValueError(f"mode must be one of {VALID_MODES}")
    wallet = get_or_create_wallet(user_id)
    if mode == "live" and wallet.mode != "live":
        if not live_ack_text or not live_ack_text.strip():
            raise ValueError("Switching to Live requires an explicit acknowledgement.")
        wallet.live_ack_at = ist_now_naive()
        wallet.live_ack_text = live_ack_text.strip()
    wallet.mode = mode
    db_session.commit()
    return wallet


def set_kill_switch(wallet: Wallet, active: bool, reason: str | None = None) -> None:
    wallet.kill_switch_active = active
    wallet.kill_switch_reason = reason if active else None
    wallet.kill_switch_at = ist_now_naive() if active else None
    db_session.commit()


# ---------------------------------------------------------------------------
# Tier helpers
# ---------------------------------------------------------------------------


def get_tiers(wallet_id: int) -> list[WalletTier]:
    return (
        db_session.query(WalletTier)
        .filter_by(wallet_id=wallet_id)
        .order_by(WalletTier.tier_name)
        .all()
    )


def get_tier(wallet_id: int, tier_name: str) -> WalletTier | None:
    return db_session.query(WalletTier).filter_by(wallet_id=wallet_id, tier_name=tier_name).first()


@dataclass(frozen=True)
class TierConfig:
    tier_name: str
    target_pct: Decimal
    absolute_cap_inr: Decimal | None = None
    max_per_trade_inr: Decimal | None = None
    max_daily_loss_inr: Decimal | None = None
    allowed_strategy_tags: list[str] | None = None


def replace_tiers(wallet_id: int, tiers: list[TierConfig]) -> None:
    """Replace a wallet's whole tier set in one transaction.

    Raises ValueError if the tiers' percentages sum past 100 or a name
    repeats - config is rejected, not silently clamped, because a silently
    clamped tier is a capital limit the user did not actually choose.
    """
    total_pct = sum((t.target_pct for t in tiers), Decimal("0"))
    if total_pct > Decimal("100"):
        raise ValueError(f"Tier percentages sum to {total_pct}%, which is over 100%.")
    names = [t.tier_name for t in tiers]
    if len(names) != len(set(names)):
        raise ValueError("Tier names must be unique.")

    existing_by_name = {t.tier_name: t for t in get_tiers(wallet_id)}
    keep_names = set(names)
    for name, row in existing_by_name.items():
        if name not in keep_names:
            db_session.delete(row)

    for t in tiers:
        row = existing_by_name.get(t.tier_name)
        if row is None:
            row = WalletTier(wallet_id=wallet_id, tier_name=t.tier_name)
            db_session.add(row)
        row.target_pct = t.target_pct
        row.absolute_cap_inr = t.absolute_cap_inr
        row.max_per_trade_inr = t.max_per_trade_inr
        row.max_daily_loss_inr = t.max_daily_loss_inr
        row.allowed_strategy_tags = t.allowed_strategy_tags
    db_session.commit()


# ---------------------------------------------------------------------------
# Ledger helpers
# ---------------------------------------------------------------------------


def append_ledger(
    wallet_id: int,
    entry_type: str,
    *,
    tier_name: str | None = None,
    symbol: str | None = None,
    exchange: str | None = None,
    action: str | None = None,
    quantity: int | None = None,
    estimated_price: Decimal | None = None,
    capital_delta_inr: Decimal = ZERO,
    realized_pnl_delta_inr: Decimal = ZERO,
    broker_order_id: str | None = None,
    reason: str | None = None,
    source: str | None = None,
) -> WalletLedger:
    if entry_type not in VALID_ENTRY_TYPES:
        raise ValueError(f"entry_type must be one of {VALID_ENTRY_TYPES}")
    entry = WalletLedger(
        wallet_id=wallet_id,
        tier_name=tier_name,
        entry_type=entry_type,
        symbol=symbol,
        exchange=exchange,
        action=action,
        quantity=quantity,
        estimated_price=estimated_price,
        capital_delta_inr=capital_delta_inr,
        realized_pnl_delta_inr=realized_pnl_delta_inr,
        broker_order_id=broker_order_id,
        reason=reason,
        source=source,
    )
    db_session.add(entry)
    db_session.commit()
    return entry


def ledger_for_date(wallet_id: int, date_str: str) -> list[WalletLedger]:
    """All ledger entries whose IST created_at date is date_str ('YYYY-MM-DD')."""
    rows = (
        db_session.query(WalletLedger)
        .filter(WalletLedger.wallet_id == wallet_id)
        .order_by(WalletLedger.created_at.asc())
        .all()
    )
    return [r for r in rows if r.created_at and r.created_at.strftime("%Y-%m-%d") == date_str]


def recent_ledger(wallet_id: int, limit: int = 100) -> list[WalletLedger]:
    return (
        db_session.query(WalletLedger)
        .filter_by(wallet_id=wallet_id)
        .order_by(WalletLedger.created_at.desc())
        .limit(limit)
        .all()
    )


def open_position_count(wallet_id: int) -> int:
    """How many distinct symbols currently have a non-zero net reservation.

    An approximation from the ledger (reserved minus released, netted by
    symbol+exchange+action-direction) rather than a broker position read,
    because the guard must answer this without a network call. Good enough
    for a hard position-count ceiling; the broker's own books remain the
    source of truth for anything else.
    """
    rows = (
        db_session.query(WalletLedger)
        .filter(
            WalletLedger.wallet_id == wallet_id,
            WalletLedger.entry_type.in_(("reserved", "released")),
        )
        .all()
    )
    net: dict[tuple[str, str], Decimal] = {}
    for row in rows:
        if not row.symbol or not row.exchange:
            continue
        key = (row.symbol, row.exchange)
        sign = Decimal("1") if row.entry_type == "reserved" else Decimal("-1")
        net[key] = net.get(key, ZERO) + sign * (row.capital_delta_inr or ZERO)
    return sum(1 for v in net.values() if v > ZERO)


# ---------------------------------------------------------------------------
# Presentation helpers (Decimal never reaches jsonify)
# ---------------------------------------------------------------------------


def wallet_to_dict(wallet: Wallet) -> dict[str, Any]:
    return {
        "user_id": wallet.user_id,
        "wallet_capital_inr": float(wallet.wallet_capital_inr or ZERO),
        "deployed_capital_inr": float(wallet.deployed_capital_inr or ZERO),
        "available_capital_inr": float(
            (wallet.wallet_capital_inr or ZERO) - (wallet.deployed_capital_inr or ZERO)
        ),
        "max_daily_loss_inr": (
            float(wallet.max_daily_loss_inr) if wallet.max_daily_loss_inr is not None else None
        ),
        "max_open_positions": wallet.max_open_positions,
        "min_seconds_between_orders": float(wallet.min_seconds_between_orders or ZERO),
        "today_realized_pnl_inr": float(wallet.today_realized_pnl_inr or ZERO),
        "kill_switch_active": bool(wallet.kill_switch_active),
        "kill_switch_reason": wallet.kill_switch_reason,
        "mode": wallet.mode,
        "live_ack_at": wallet.live_ack_at.isoformat() if wallet.live_ack_at else None,
    }


def tier_to_dict(tier: WalletTier) -> dict[str, Any]:
    return {
        "tier_name": tier.tier_name,
        "target_pct": float(tier.target_pct or ZERO),
        "absolute_cap_inr": (
            float(tier.absolute_cap_inr) if tier.absolute_cap_inr is not None else None
        ),
        "max_per_trade_inr": (
            float(tier.max_per_trade_inr) if tier.max_per_trade_inr is not None else None
        ),
        "max_daily_loss_inr": (
            float(tier.max_daily_loss_inr) if tier.max_daily_loss_inr is not None else None
        ),
        "allowed_strategy_tags": tier.allowed_strategy_tags,
        "deployed_capital_inr": float(tier.deployed_capital_inr or ZERO),
        "today_realized_pnl_inr": float(tier.today_realized_pnl_inr or ZERO),
    }
