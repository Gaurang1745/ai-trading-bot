# AI Trading Bot

An autonomous equity-trading experiment on Indian markets (NSE/BSE), running **v2 on Antigravity CLI (`agy`) + Gemini 4 Neon + in-process MCP**, with a Next.js dashboard streaming trades, structured position theses, bounded playbook rules, Gemini quota telemetry, and full agent tool trajectories.

> **Experiment 1 Archive (Claude Opus 4.7, Apr 22 → May 11, 2026):** **https://ai-trading-bot-archive.vercel.app**
>
> Experiment 1 (14 sessions, −2.28% cumulative, $170.85 API spend) is preserved on `master` / `experiment-archive`. Branch `feat/agentic-agy-v2` implements the v2 agentic redesign below.

---

## v2 Architecture (Agentic on Antigravity CLI + Gemini 4 Neon)

```
                         ┌──────────────────────────┐
                         │   Dhan HQ (broker API)   │
                         │  market data + LTPs      │
                         └────────────┬─────────────┘
                                      │
   ┌──────────────────────────────────▼──────────────────────────────────┐
   │  ai-trading-bot/main.py  (Python 3.11 + APScheduler)                │
   │                                                                     │
   │  Deterministic Engine (every 5m, 0 quota):                          │
   │    • DataWarehouse + Dhan TOTP auth                                 │
   │    • PaperBroker (realistic LTP fills, CNC+MIS auto SL/target)      │
   │    • Hardened GuardrailEngine (LTP sanity, R:R, 0.5% risk budget,   │
   │      binary-event gate, duplicate/average-down/trail-gap blocks)    │
   │    • EventDetector (SL/target/fill/±2.5% held/±1% Nifty wakeups)    │
   │    • QuotaGuard (`agy usage --json` + SMTP Email & Telegram alerts) │
   │                                                                     │
   │  In-Process Streamable HTTP MCP Server (127.0.0.1:8765/mcp)         │
   │    • 21 typed, mode-blind tools + per-boot Bearer token             │
   │    • Shared warm DataWarehouse & unbypassable GuardrailEngine       │
   │                                                                     │
   │  Antigravity CLI (`agy`) Agent Roster — 100% Gemini 4 Neon:         │
   │    • 07:45  premarket-analyst   (neon-high) -> macro + events DB    │
   │    • 09:20–14:35 (45m + events) portfolio-manager (neon-high,       │
   │             persistent daily stream-json session w/ warm KV cache)  │
   │    • On-demand stock-researcher (neon-high, 3h SQLite cache)        │
   │    • Threshold risk-critic      (neon-high, fires only on triggers) │
   │    • 16:00 / Sat strategy-reviewer (neon-high / neon-xhigh)         │
   │             -> counterfactuals + bounded playbook (max 12 rules)    │
   │                                                                     │
   │  SQLite WAL DB + Per-Run Tool Trajectories (`logs/<date>/trajectories/`)
   └──────────────────────────────────┬──────────────────────────────────┘
                                      │  reads (read-only)
                       ┌──────────────▼──────────────────┐
                       │  dashboard/  (Next.js 16)       │
                       │  Positions + Theses, Quota,     │
                       │  Playbook, Tool Trajectories    │
                       └─────────────────────────────────┘
```

---

## Key v2 Improvements Over Experiment 1

1. **Truly agentic pull-based trading via MCP**: Instead of stuffing 40 KB of static text into blind one-shot API calls, agents pull live quotes, screen the 510-stock universe, inspect structured theses, check a 3h research cache, search the web, dry-run orders via `simulate_order`, and execute via guardrail-gated MCP tools.
2. **Stateful intraday continuity**: The Portfolio Manager runs in a persistent daily `agy --input-format stream-json --output-format stream-json` session for intraday memory and high KV-cache hit rates.
3. **Critical mechanical bug fixes from Experiment 1**:
   - Marketable LIMIT orders now fill at inside LTP (fixes the MCX ₹8,400 fill on a ₹3,193 stock).
   - CNC stop-losses and targets now auto-execute in `PaperBroker` every 5 minutes (not only MIS).
   - `GuardrailEngine` now enforces LTP ±5% sanity, `SL != entry` / direction / range, min 1.5:1 R:R, 0.5% per-position risk budget, duplicate working orders, same-session average-down bans, same-day binary-event calendar blocks, 1% MODIFY trail-gap floor, and both nested + flat `risk_config.yaml` overrides with expiry.
   - Real `days_held` tracking, `paper_reserved_cash` for OPEN LIMITs, `cancel_order`, and 15:25 IST daily order expiry.
4. **Bounded autonomous strategy evolution**: `strategy-reviewer` uses counterfactual post-exit/post-decline analytics to evolve `config/playbook.yaml` (hard cap: 12 concise rules with `review_by` auto-expiry) instead of unbounded appending to `system_prompt.py`.
5. **Subscription quota visibility & alerts**: `QuotaGuard` monitors `agy usage --json`, logs snapshots to the dashboard, and sends deduplicated **SMTP Email + Telegram alerts** at `<25%` and `<10%` remaining (without silently downgrading models).

---

## Deployment on Remote Ubuntu EC2

See [`ai-trading-bot/docs/DEPLOY_AGY_V2.md`](ai-trading-bot/docs/DEPLOY_AGY_V2.md) for full step-by-step instructions (Remote SSH `agy` OAuth login, `.env` SMTP/Dhan/Telegram config, fresh Experiment 2 DB init, and systemd services).

---

## Disclaimer

This is a research experiment. The bot trades **paper money only** — no real positions are taken on any broker. Nothing produced by the agents is financial advice.
