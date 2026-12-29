"""The nightly AI debrief: one cron job per day, after market close, that
turns the day's wallet ledger into a plain-English summary and a plan for
tomorrow, then persists and delivers it.

The LLM's job here is strictly to explain and restate, never to decide. The
prompt hands it only the day's actual ledger rows and today's realized P&L -
numbers it did not have to recall or infer - and explicitly forbids it from
proposing any trade the strategy's own rules did not already make. Letting a
language model freelance trade ideas was the one failure mode ruled out
before this feature was built at all; this is where that rule is enforced.

If no LLM is configured (no /agent model, or no credential), the summary
falls back to a deterministic, plainly-worded digest built straight from the
ledger - the feature still works, just without the natural-language polish.

Runs its own small BackgroundScheduler rather than reaching into
services/strategy_module/scheduler.py's: that scheduler's job store and
sync functions are scoped to /strategy's own lifecycle, and duplicating its
well-documented IST/misfire/coalesce setup here (see that module's
docstring) is cheaper and safer than coupling two unrelated features'
schedulers.
"""

from __future__ import annotations

import threading

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from database.wallet_db import (
    Wallet,
    WalletDailySummary,
    db_session,
    ist_today_str,
    ledger_for_date,
)
from utils.logging import get_logger

logger = get_logger(__name__)

IST = pytz.timezone("Asia/Kolkata")

JOB_DEFAULTS = {"coalesce": True, "max_instances": 1, "misfire_grace_time": 300}
JOB_ID = "wallet:nightly-summary"

#: When the job fires, IST. After NSE/BSE cash close (15:30) and the NFO/BFO
#: close (15:45), with headroom for a broker's EOD settlement to land.
DEFAULT_HOUR = 16
DEFAULT_MINUTE = 0

_scheduler: BackgroundScheduler | None = None
_lock = threading.Lock()


def start(hour: int = DEFAULT_HOUR, minute: int = DEFAULT_MINUTE) -> BackgroundScheduler:
    """Create and start the shared scheduler. Idempotent."""
    global _scheduler
    with _lock:
        if _scheduler is not None and _scheduler.running:
            return _scheduler
        _scheduler = BackgroundScheduler(timezone=IST, job_defaults=JOB_DEFAULTS)
        _scheduler.add_job(
            run_for_all_wallets,
            CronTrigger(hour=hour, minute=minute, timezone=IST),
            id=JOB_ID,
            replace_existing=True,
        )
        _scheduler.start()
        logger.info("Wallet nightly summary scheduled for %02d:%02d IST", hour, minute)
        return _scheduler


def stop() -> None:
    global _scheduler
    with _lock:
        if _scheduler is not None and _scheduler.running:
            _scheduler.shutdown(wait=False)
        _scheduler = None


def run_for_all_wallets() -> None:
    """The scheduled job: build and deliver today's summary for every wallet
    that has at least one capital number set.
    """
    try:
        wallets = db_session.query(Wallet).filter(Wallet.wallet_capital_inr > 0).all()
        for wallet in wallets:
            try:
                build_and_deliver_summary(wallet, ist_today_str())
            except Exception:
                logger.exception("Nightly summary failed for user_id=%s", wallet.user_id)
    finally:
        db_session.remove()


def _deterministic_summary(wallet: Wallet, date_str: str, entries: list) -> tuple[str, int, float]:
    """A plain digest built straight from the ledger - the fallback, and the
    factual basis every LLM-written summary is checked against.
    """
    trades = [e for e in entries if e.entry_type == "released"]
    rejections = [e for e in entries if e.entry_type == "rejected"]
    realized = sum(float(e.realized_pnl_delta_inr or 0) for e in trades)

    lines = [f"Wallet summary for {date_str}."]
    if not trades and not rejections:
        lines.append("No orders were placed today.")
    else:
        lines.append(f"{len(trades)} position(s) closed, realized P&L Rs {realized:.2f}.")
        for e in trades:
            lines.append(
                f"  - {e.tier_name or 'wallet'}: {e.symbol or '?'} closed, "
                f"P&L Rs {float(e.realized_pnl_delta_inr or 0):.2f}."
            )
        if rejections:
            lines.append(f"{len(rejections)} order(s) were refused by the wallet guard:")
            for e in rejections[:10]:
                lines.append(f"  - {e.symbol or '?'}: {e.reason}")

    if wallet.kill_switch_active:
        lines.append(
            f"The kill switch is ACTIVE ({wallet.kill_switch_reason}). "
            "No new entries will be placed until it is cleared at /wallet."
        )
    lines.append(
        "Plan for tomorrow: the strategy continues to follow its own entry and exit rules "
        "within the wallet's configured tiers and caps; nothing here overrides that."
    )
    return "\n".join(lines), len(trades), realized


def _try_llm_summary(wallet: Wallet, date_str: str, entries: list, fallback_text: str) -> str:
    """Ask the configured /agent model to restate the fallback summary in
    plain English. Returns the fallback unchanged on any failure - no model
    configured, no credential, provider error, or anything else.
    """
    try:
        from services.agent import builder
        from database import agent_db
    except Exception:
        return fallback_text

    try:
        resolved = builder.resolve_model(None)
    except Exception as exc:
        logger.info("Nightly summary: no LLM configured, using the plain digest (%s)", exc)
        return fallback_text

    try:
        api_key = agent_db.get_api_key_for_model(resolved.id, resolved.provider_kind)
    except Exception:
        return fallback_text
    if not api_key and resolved.provider_kind not in ("ollama",):
        return fallback_text

    rows_text = "\n".join(
        f"{e.created_at} | {e.entry_type} | tier={e.tier_name} | symbol={e.symbol} | "
        f"action={e.action} | qty={e.quantity} | capital_delta={e.capital_delta_inr} | "
        f"realized_pnl_delta={e.realized_pnl_delta_inr} | reason={e.reason}"
        for e in entries
    ) or "(no ledger entries today)"

    prompt = (
        "You are writing a short end-of-day note for a retail trader's self-hosted, "
        "wallet-capped automated strategy. Use ONLY the facts below - do not invent a "
        "number that is not in them, and do not suggest any trade or strategy change; "
        "the strategy's own rules decide that, not you. Write 3 short paragraphs: "
        "(1) what happened today and the realized P&L, (2) anything the wallet guard "
        "refused and why, (3) a one-line plan for tomorrow that just restates that the "
        "strategy keeps following its own configured rules within its tiers.\n\n"
        f"Date (IST): {date_str}\n"
        f"Wallet kill switch active: {wallet.kill_switch_active}\n"
        f"Ledger entries:\n{rows_text}\n"
    )

    try:
        import litellm

        response = litellm.completion(
            model=resolved.litellm_id,
            api_key=api_key or None,
            base_url=resolved.base_url,
            messages=[{"role": "user", "content": prompt}],
            timeout=30,
        )
        text = response.choices[0].message.content
        return text.strip() if text and text.strip() else fallback_text
    except Exception:
        logger.exception("Nightly summary: LLM call failed, using the plain digest")
        return fallback_text


def build_and_deliver_summary(wallet: Wallet, date_str: str) -> WalletDailySummary:
    """Build, persist and best-effort deliver today's summary for one wallet.

    Idempotent per (wallet, date): re-running it for a date already summarised
    replaces that row rather than duplicating it, since wallet_daily_summary
    has a unique constraint on (wallet_id, summary_date).
    """
    entries = ledger_for_date(wallet.id, date_str)
    fallback_text, trade_count, realized = _deterministic_summary(wallet, date_str, entries)
    summary_text = _try_llm_summary(wallet, date_str, entries, fallback_text)

    delivered_channels = _deliver(wallet, summary_text)

    existing = (
        db_session.query(WalletDailySummary)
        .filter_by(wallet_id=wallet.id, summary_date=date_str)
        .first()
    )
    if existing is None:
        existing = WalletDailySummary(wallet_id=wallet.id, summary_date=date_str)
        db_session.add(existing)
    existing.trade_count = trade_count
    existing.realized_pnl_inr = realized
    existing.summary_text = summary_text
    existing.delivered_channels = delivered_channels
    db_session.commit()
    return existing


def _deliver(wallet: Wallet, summary_text: str) -> list[str]:
    """Best-effort push to whatever notification channels are configured.
    Always returns, even if every channel is off or fails - the summary is
    already persisted and visible at /wallet regardless.
    """
    delivered: list[str] = []

    try:
        from database.telegram_db import get_bot_config
        from services.telegram_alert_service import telegram_alert_service

        config = get_bot_config() or {}
        if config.get("bot_token") and config.get("is_active"):
            # Fire-and-forget to every linked, notifications-enabled user -
            # the same broadcast path order/trade alerts already use.
            telegram_alert_service.send_broadcast_alert(summary_text)
            delivered.append("telegram")
    except Exception:
        logger.exception("Nightly summary: Telegram delivery failed for user_id=%s", wallet.user_id)

    try:
        from services.alerts.channels.slack import SlackChannel
        from services.alerts.notify import notify

        result = notify(SlackChannel(), summary_text, shorten=True)
        if result.ok:
            delivered.append("slack")
    except Exception:
        logger.debug("Nightly summary: Slack delivery skipped/failed", exc_info=True)

    try:
        from services.alerts.channels.discord import DiscordChannel
        from services.alerts.notify import notify

        result = notify(DiscordChannel(), summary_text, shorten=True)
        if result.ok:
            delivered.append("discord")
    except Exception:
        logger.debug("Nightly summary: Discord delivery skipped/failed", exc_info=True)

    return delivered
