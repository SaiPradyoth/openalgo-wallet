"""Daily auto-relogin for a broker whose session token the broker resets
every day, but whose login needs no human step at all - no TOTP, no PIN, no
browser redirect, just the stored API key/secret.

Every Indian broker's API session expires daily (a SEBI-driven rule, not a
quirk of one broker), and OpenAlgo's normal flow is a manual "Login with
Broker" click each morning. For a broker like Groww - a pure
checksum = SHA256(secret + timestamp) exchange, see
broker/groww/api/auth_api.py - that click needs nothing a human knows that
OpenAlgo doesn't already have stored, so OpenAlgo can do it itself.

This drives the exact same code path the button does -
blueprints.brlogin.broker_callback(), including its own
BrokerKeysRefused/BrokerLoginRefused handling and the staged-keys cleanup in
its ``finally`` - from an app.test_request_context() with a throwaway
session, never a real browser cookie. No CSRF token is needed because the
threat CSRF defends against (another site making a trader's browser submit a
request it holds credentials for) does not exist here: there is no browser
involved, only this server calling its own view function.

Only ever add a broker to HEADLESS_CAPABLE_BROKERS when its
authenticate_broker() needs nothing but BROKER_API_KEY/BROKER_API_SECRET.
Adding one that actually needs a TOTP/PIN/OAuth step would relogin with
nothing useful and fail the same way, silently, every single day.
"""

from __future__ import annotations

import os
import threading

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from utils.logging import get_logger

logger = get_logger(__name__)

IST = pytz.timezone("Asia/Kolkata")

JOB_DEFAULTS = {"coalesce": True, "max_instances": 1, "misfire_grace_time": 1800}
JOB_ID_PREFIX = "broker-relogin"

#: Brokers whose authenticate_broker(code) needs nothing but the stored
#: BROKER_API_KEY / BROKER_API_SECRET - no TOTP, PIN, or OAuth browser step.
HEADLESS_CAPABLE_BROKERS = {"groww"}

#: Primary attempt, shortly after Groww resets its keys at 6:00 IST.
DEFAULT_HOUR = 6
DEFAULT_MINUTE = 15

#: Safety-net retry before the 09:15 IST market open, in case the primary
#: attempt hit a transient Groww error (rate limit, 5xx) rather than a real
#: misconfiguration.
RETRY_HOUR = 8
RETRY_MINUTE = 0

_scheduler: BackgroundScheduler | None = None
_lock = threading.Lock()


def start(app, broker: str = "groww") -> BackgroundScheduler | None:
    """Create and start the shared scheduler for ``broker``'s daily relogin.

    Does nothing (and logs why) for a broker not in HEADLESS_CAPABLE_BROKERS.
    Idempotent.
    """
    global _scheduler
    if broker not in HEADLESS_CAPABLE_BROKERS:
        logger.info(
            "Daily auto-relogin not started for %s: it needs a human step "
            "(TOTP/PIN/OAuth), not just the stored API key/secret.",
            broker,
        )
        return None
    with _lock:
        if _scheduler is not None and _scheduler.running:
            return _scheduler
        _scheduler = BackgroundScheduler(timezone=IST, job_defaults=JOB_DEFAULTS)
        _scheduler.add_job(
            lambda: relogin(app, broker),
            CronTrigger(hour=DEFAULT_HOUR, minute=DEFAULT_MINUTE, timezone=IST),
            id=f"{JOB_ID_PREFIX}:{broker}:primary",
            replace_existing=True,
        )
        _scheduler.add_job(
            lambda: relogin(app, broker, is_retry=True),
            CronTrigger(hour=RETRY_HOUR, minute=RETRY_MINUTE, timezone=IST),
            id=f"{JOB_ID_PREFIX}:{broker}:retry",
            replace_existing=True,
        )
        _scheduler.start()
        logger.info(
            "Daily auto-relogin for %s scheduled at %02d:%02d IST (retry %02d:%02d IST)",
            broker,
            DEFAULT_HOUR,
            DEFAULT_MINUTE,
            RETRY_HOUR,
            RETRY_MINUTE,
        )
        return _scheduler


def stop() -> None:
    global _scheduler
    with _lock:
        if _scheduler is not None and _scheduler.running:
            _scheduler.shutdown(wait=False)
        _scheduler = None


def relogin(app, broker: str, is_retry: bool = False) -> bool:
    """Log in to ``broker`` the way the "Login with Broker" button does, with
    no browser involved. Returns whether the session is now live.
    """
    if not os.getenv("BROKER_API_KEY") or not os.getenv("BROKER_API_SECRET"):
        logger.info("Auto-relogin for %s skipped: broker is not configured yet.", broker)
        return False

    with app.app_context(), app.test_request_context():
        from flask import session

        from database.user_db import find_user_by_username
        from utils.broker_keys import BrokerKeysRefused, keys_for_login
        from utils.broker_switch import refusal_for_login

        user = find_user_by_username()
        if not user:
            logger.error("Auto-relogin for %s: no admin user found.", broker)
            return False
        session["user"] = user.username

        try:
            keys_for_login(broker)
        except BrokerKeysRefused as exc:
            logger.error("Auto-relogin for %s refused: %s", broker, exc)
            _handle_failure(broker, str(exc), is_retry)
            return False

        refusal = refusal_for_login(broker, user.username)
        if refusal:
            # Not expected: re-login to the broker already logged in is always
            # allowed. Never silently drop a real refusal if this changes.
            logger.error("Auto-relogin for %s refused: %s", broker, refusal)
            _handle_failure(broker, refusal, is_retry)
            return False

        from utils.broker_login import BrokerLoginRefused
        from utils.broker_login import start_broker_login as begin_login

        try:
            begin_login(keys_for_login(broker))
        except BrokerLoginRefused:
            logger.error("Auto-relogin for %s: could not record the pending login.", broker)
            _handle_failure(broker, "Could not start the login (internal).", is_retry)
            return False

        from blueprints.brlogin import broker_callback

        response = broker_callback(broker)

        if session.get("logged_in") and session.get("broker") == broker:
            logger.info(
                "Auto-relogin for %s succeeded%s.", broker, " (retry)" if is_retry else ""
            )
            return True

        reason = _response_error(response)
        logger.error("Auto-relogin for %s failed: %s", broker, reason)
        if not is_retry:
            logger.info("Will retry at %02d:%02d IST.", RETRY_HOUR, RETRY_MINUTE)
        _handle_failure(broker, reason, is_retry)
        return False


def _response_error(response) -> str:
    try:
        data = response.get_json(silent=True)
        if isinstance(data, dict) and data.get("message"):
            return str(data["message"])
    except Exception:
        pass
    return "Login did not complete (see server log for the broker's own reason)."


def _handle_failure(broker: str, reason: str, is_retry: bool) -> None:
    """Alert the trader only once a day: after the retry has also failed, or
    there is no retry left to try (misconfiguration, not a transient error).
    """
    if not is_retry:
        return
    text = (
        f"Auto-relogin to {broker} failed this morning: {reason}\n"
        "Orders will not place until you log in manually (Select Broker > "
        f"Login with {broker.title()}) before you place one."
    )
    try:
        from database.telegram_db import get_bot_config
        from services.telegram_alert_service import telegram_alert_service

        config = get_bot_config() or {}
        if config.get("bot_token") and config.get("is_active"):
            telegram_alert_service.send_broadcast_alert(text)
    except Exception:
        logger.exception("Auto-relogin failure notice: Telegram delivery failed")

    try:
        from services.alerts.channels.slack import SlackChannel
        from services.alerts.notify import notify

        notify(SlackChannel(), text, shorten=True)
    except Exception:
        logger.debug("Auto-relogin failure notice: Slack delivery skipped/failed", exc_info=True)

    try:
        from services.alerts.channels.discord import DiscordChannel
        from services.alerts.notify import notify

        notify(DiscordChannel(), text, shorten=True)
    except Exception:
        logger.debug("Auto-relogin failure notice: Discord delivery skipped/failed", exc_info=True)
