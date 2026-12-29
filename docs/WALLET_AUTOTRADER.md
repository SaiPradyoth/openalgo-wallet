# Wallet-Capped Auto-Trading

This page is written for someone who just cloned this repository and has
never seen it before. If that is you, read this before you connect a broker
or set a wallet amount.

## The one thing to understand before anything else

**This software never holds, moves, or has custody of your money.** When you
"set a wallet" here, you are not depositing money into this application, a
company, or anyone else. You are typing a number — say ₹5,000 — that tells
*your own, already-connected broker account* the maximum amount an automated
strategy running on *your own computer or server* is allowed to use. Your
money stays at your broker (Zerodha, Groww, AngelOne, or any of the other 39
supported brokers) the entire time. This repository, its author, and anyone
who gave you this link never touch your funds, never see your broker
credentials in plaintext, and never receive a payment of any kind from you.

If any version of this software ever asked you to transfer money to an
account, a UPI handle, or anything other than your own broker, that would not
be this feature — it would be a scam wearing this feature's name. Don't do
it.

## What this actually is

Three pieces, built on top of OpenAlgo's existing broker connections and
Python Strategy Host:

1. **A wallet** — a capital ceiling you set, enforced in software
   (`services/wallet/guard.py`) before any order from an opted-in strategy
   reaches the Sandbox or your broker.
2. **Risk tiers** — you can split the wallet into named buckets (e.g.
   "safe", "medium", "risky"), each capped at a percentage of the wallet's
   *current* balance (not a fixed rupee amount — see below), with its own
   optional per-trade and daily-loss limits.
3. **A nightly summary** — after market close, a short report of what
   traded, the day's P&L, and a one-line restatement of the strategy's own
   plan for tomorrow, saved at `/wallet` and pushed to Telegram/Slack/Discord
   if you already have one of those configured.

## Why percentages, not fixed rupee splits

If you split a ₹5,000 wallet into ₹1,000 / ₹2,000 / ₹2,000 buckets, two
things go wrong the first time P&L moves the wallet: after a loss, the three
buckets can add up to more than what's actually left, and after a gain they
just sit flat instead of compounding. Setting each tier as a **percentage of
the wallet's current balance** instead — recalculated on every order — means
a loss shrinks every tier proportionally the instant it's realized (automatic
de-risking) and a gain grows them proportionally (controlled compounding),
while your chosen split between tiers never changes on its own. If you want a
tier pinned at a hard rupee ceiling regardless of how much the wallet grows,
set its optional absolute cap too — the lower of the two always wins.

## Setting it up

1. Connect your broker as you normally would in OpenAlgo (Broker
   Configuration), and confirm you can place a test order through the UI.
2. Open **Wallet** in the side menu (`/wallet`).
3. Set your wallet capital and, optionally, a wallet-wide max daily loss, max
   open positions, and the minimum seconds between orders.
4. Add at least one tier (name, percentage of the wallet, optional absolute
   cap, optional per-trade and per-tier daily-loss limits). Percentages
   across all tiers must total 100% or less.
5. Host a strategy at `/python` using
   `.claude/skills/python-strategy/templates/wallet_managed_ema.py` as a
   starting point, with `WALLET_TIER` set to a tier name you just configured.
6. Leave the wallet in **Sandbox** mode first. Watch it trade against
   simulated capital and check the ledger and nightly summary make sense
   before you go anywhere near Live.
7. Only once you're satisfied, switch to **Live** at `/wallet`. This requires
   typing an explicit acknowledgement sentence — on purpose, so flipping this
   switch is never an accident.

## Why this stays inside India's retail-algo rules

SEBI's retail algo-trading framework (circular of 4 February 2025, binding on
every broker from 1 April 2026) requires that above roughly 10 orders per
second, an algo must be registered with the exchange through the broker and
carry its own algo ID. Below that, a broker tags your orders with a standard
identifier and self-use trading of your own capital needs no separate
registration.

This feature is built to stay inside that second, simpler bucket:

- **Single user, self-hosted, no SaaS.** Every instance you or anyone else
  runs talks to one broker session for one person. Nothing here is a
  multi-user service, and nothing centralizes anyone's orders.
- **An order-rate ceiling that can only be tightened, never loosened past a
  safe default** (`min_seconds_between_orders`, default 5 seconds — far
  under the 10-orders/second threshold). This exists specifically so a
  self-use deployment never gets close to needing exchange algo-ID
  registration, not just as a performance safeguard.
- **A full audit trail.** Every order the wallet guard approves, rejects, or
  releases is written to the ledger (`wallet_ledger`), and every day gets a
  permanent, readable summary. If you are ever asked what your automation did
  and why, the answer is already written down.

None of this is a substitute for your own judgment about whether your
specific use is within the rules that apply to you, and it is not legal or
investment advice. If your trading grows past personal/family use, or past
the order-rate threshold, read SEBI's actual circular and talk to your
broker about registration — this software does not do that for you.

## What it does not do (yet)

- It gates single orders and smart orders (what the shipped strategy
  template uses). It does **not** currently gate basket, split, or GTT
  orders — those code paths call the broker directly and were out of scope
  for this first version. Don't rely on the wallet cap if you route trades
  through those.
- It does not know about positions you open manually or through a different,
  non-opted-in strategy. The wallet only sees orders that explicitly name a
  `wallet_tier`.
- The open-position-count cap only blocks new BUY orders once the limit is
  hit; it does not distinguish an opening SELL from a closing one. If you
  trade both directions heavily, watch this in the ledger.

## If something looks wrong

Everything the guard did is in the ledger at `/wallet` → History → Ledger,
including every rejection and why. If a trade you expected to happen didn't,
that's the first place to look before assuming anything is broken.
