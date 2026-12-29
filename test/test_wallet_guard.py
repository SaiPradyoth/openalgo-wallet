"""Tests for the wallet guard's pure decision core, services/wallet/guard.py.

decide() takes plain values and returns a plain decision, no database or
broker I/O, so every rule below is checked without a database. The
rebalancing tests are the ones that matter most: they are what proves a
percentage-of-current-balance tier cap shrinks after a loss and grows after
a gain, instead of staying a stale fixed number (see database/wallet_db.py's
module docstring for why that distinction is the whole point of this design).

Run: uv run pytest test/test_wallet_guard.py -v
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.wallet.guard import (  # noqa: E402
    TierSnapshot,
    WalletSnapshot,
    decide,
    tier_live_cap,
)

NOW = datetime(2026, 1, 15, 10, 0, 0)


def wallet(**overrides) -> WalletSnapshot:
    base = dict(
        wallet_capital_inr=Decimal("5000.00"),
        deployed_capital_inr=Decimal("0.00"),
        max_daily_loss_inr=Decimal("500.00"),
        max_open_positions=3,
        min_seconds_between_orders=Decimal("5.00"),
        today_realized_pnl_inr=Decimal("0.00"),
        kill_switch_active=False,
        mode="sandbox",
        last_order_at=None,
        open_position_count=0,
    )
    base.update(overrides)
    return WalletSnapshot(**base)


def tier(**overrides) -> TierSnapshot:
    base = dict(
        tier_name="safe",
        target_pct=Decimal("40.00"),
        absolute_cap_inr=None,
        max_per_trade_inr=None,
        max_daily_loss_inr=None,
        deployed_capital_inr=Decimal("0.00"),
        today_realized_pnl_inr=Decimal("0.00"),
        allowed_strategy_tags=None,
    )
    base.update(overrides)
    return TierSnapshot(**base)


class TestTierLiveCap:
    def test_percentage_of_current_balance(self):
        assert tier_live_cap(Decimal("5000"), tier(target_pct=Decimal("40"))) == Decimal("2000")

    def test_absolute_cap_wins_when_lower(self):
        cap = tier_live_cap(Decimal("5000"), tier(target_pct=Decimal("40"), absolute_cap_inr=Decimal("500")))
        assert cap == Decimal("500")

    def test_absolute_cap_ignored_when_higher_than_percentage(self):
        cap = tier_live_cap(Decimal("5000"), tier(target_pct=Decimal("40"), absolute_cap_inr=Decimal("9000")))
        assert cap == Decimal("2000")

    def test_cap_shrinks_after_a_loss(self):
        """The tier cap must be recomputed off the post-loss balance, not a
        stale number from before the loss - see module docstring.
        """
        before = tier_live_cap(Decimal("5000"), tier(target_pct=Decimal("40")))
        after_loss = tier_live_cap(Decimal("4000"), tier(target_pct=Decimal("40")))
        assert after_loss < before
        assert after_loss == Decimal("1600")

    def test_cap_grows_after_a_gain(self):
        before = tier_live_cap(Decimal("5000"), tier(target_pct=Decimal("40")))
        after_gain = tier_live_cap(Decimal("6000"), tier(target_pct=Decimal("40")))
        assert after_gain > before
        assert after_gain == Decimal("2400")

    def test_absolute_cap_still_wins_after_a_gain(self):
        """The one case a user's rupee ceiling exists for: wallet grows, but
        the tier stays pinned."""
        cap = tier_live_cap(
            Decimal("50000"), tier(target_pct=Decimal("40"), absolute_cap_inr=Decimal("1000"))
        )
        assert cap == Decimal("1000")


class TestDecideApproval:
    def test_approves_within_every_cap(self):
        result = decide(
            wallet(), tier(), action="BUY", quantity=1, estimated_price=Decimal("100.00"),
            source_tag=None, is_live=False, now=NOW,
        )
        assert result.allowed is True
        assert result.order_value_inr == Decimal("100.00")


class TestDecideRejections:
    def test_kill_switch_blocks_everything(self):
        result = decide(
            wallet(kill_switch_active=True), tier(), action="BUY", quantity=1,
            estimated_price=Decimal("10"), source_tag=None, is_live=False, now=NOW,
        )
        assert result.allowed is False
        assert "kill switch" in result.reason.lower()

    def test_live_order_refused_when_wallet_not_switched_to_live(self):
        result = decide(
            wallet(mode="sandbox"), tier(), action="BUY", quantity=1,
            estimated_price=Decimal("10"), source_tag=None, is_live=True, now=NOW,
        )
        assert result.allowed is False
        assert "live" in result.reason.lower()

    def test_live_order_allowed_when_wallet_is_live(self):
        result = decide(
            wallet(mode="live"), tier(), action="BUY", quantity=1,
            estimated_price=Decimal("10"), source_tag=None, is_live=True, now=NOW,
        )
        assert result.allowed is True

    def test_disallowed_strategy_tag_is_refused(self):
        result = decide(
            wallet(), tier(allowed_strategy_tags=["ema_crossover"]), action="BUY", quantity=1,
            estimated_price=Decimal("10"), source_tag="some_other_strategy", is_live=False, now=NOW,
        )
        assert result.allowed is False

    def test_order_exceeding_tier_headroom_is_refused(self):
        # Tier cap: 40% of 5000 = 2000. Order value 2500 exceeds it.
        result = decide(
            wallet(), tier(target_pct=Decimal("40")), action="BUY", quantity=25,
            estimated_price=Decimal("100"), source_tag=None, is_live=False, now=NOW,
        )
        assert result.allowed is False
        assert "tier" in result.reason.lower()

    def test_order_exceeding_tier_per_trade_cap_is_refused(self):
        result = decide(
            wallet(), tier(max_per_trade_inr=Decimal("50")), action="BUY", quantity=1,
            estimated_price=Decimal("100"), source_tag=None, is_live=False, now=NOW,
        )
        assert result.allowed is False
        assert "per-trade" in result.reason.lower()

    def test_tier_daily_loss_breach_blocks_new_entries(self):
        result = decide(
            wallet(),
            tier(max_daily_loss_inr=Decimal("100"), today_realized_pnl_inr=Decimal("-150")),
            action="BUY", quantity=1, estimated_price=Decimal("10"),
            source_tag=None, is_live=False, now=NOW,
        )
        assert result.allowed is False
        assert "daily loss" in result.reason.lower()

    def test_order_exceeding_wallet_headroom_is_refused_even_within_tier_cap(self):
        # Tier cap is generous (90%), but the wallet itself has little left.
        result = decide(
            wallet(wallet_capital_inr=Decimal("5000"), deployed_capital_inr=Decimal("4950")),
            tier(target_pct=Decimal("90")),
            action="BUY", quantity=1, estimated_price=Decimal("100"),
            source_tag=None, is_live=False, now=NOW,
        )
        assert result.allowed is False
        assert "wallet" in result.reason.lower()

    def test_wallet_daily_loss_breach_blocks_new_entries(self):
        result = decide(
            wallet(max_daily_loss_inr=Decimal("500"), today_realized_pnl_inr=Decimal("-600")),
            tier(), action="BUY", quantity=1, estimated_price=Decimal("10"),
            source_tag=None, is_live=False, now=NOW,
        )
        assert result.allowed is False
        assert "daily loss" in result.reason.lower()

    def test_max_open_positions_blocks_a_new_buy(self):
        result = decide(
            wallet(max_open_positions=2, open_position_count=2), tier(), action="BUY",
            quantity=1, estimated_price=Decimal("10"), source_tag=None, is_live=False, now=NOW,
        )
        assert result.allowed is False
        assert "open position" in result.reason.lower()

    def test_max_open_positions_does_not_block_a_sell(self):
        """A SELL is treated as potentially closing, not opening, so the
        position-count ceiling does not apply to it. A known simplification:
        see services/wallet/guard.py's module docstring.
        """
        result = decide(
            wallet(max_open_positions=2, open_position_count=2), tier(), action="SELL",
            quantity=1, estimated_price=Decimal("10"), source_tag=None, is_live=False, now=NOW,
        )
        assert result.allowed is True

    def test_order_rate_ceiling_blocks_a_too_soon_order(self):
        result = decide(
            wallet(min_seconds_between_orders=Decimal("5"), last_order_at=NOW - timedelta(seconds=2)),
            tier(), action="BUY", quantity=1, estimated_price=Decimal("10"),
            source_tag=None, is_live=False, now=NOW,
        )
        assert result.allowed is False
        assert "rate" in result.reason.lower()

    def test_order_rate_ceiling_allows_after_the_window(self):
        result = decide(
            wallet(min_seconds_between_orders=Decimal("5"), last_order_at=NOW - timedelta(seconds=6)),
            tier(), action="BUY", quantity=1, estimated_price=Decimal("10"),
            source_tag=None, is_live=False, now=NOW,
        )
        assert result.allowed is True


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
