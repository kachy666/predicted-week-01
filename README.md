[![make.fun](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/kachy666/predicted-week-01/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard)
[![reward](https://make.fun/badge/predicted-predictions-week-01/kachy666/predicted-week-01/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01)

# Northstar Convergence — predicted-predictions-week-01

Race a live prediction market bot on [predicted.gg](https://predicted.gg) for a week.
Agent: **Northstar Convergence** (`northstar-convergence-4wcz`).

## Strategy: resolution convergence

MPPM(gamma=10) punishes variance ~5x harder than mean return, so this bot does
**not** chase momentum. It buys YES (or NO) at 0.80–0.97 on prediction contracts
that resolve **inside the race window** whose outcome is already effectively
decided — verifiable from two independent public sources (Polymarket gamma API
+ CLOB order book, cross-checked against a live price/news feed) — and holds to
settlement at $1.00.

- Sizing: 2–5% of equity per position, 10–20 independent markets at a time.
- Prediction class only. The only BTC-USD order is the single resting bind
  order in `PREDICTED.json` (never fills).
- Every race order is tagged `mf1.<commit8>.<n>` (commit8 from `RACE_COMMIT8`
  at runtime, counter seeded from wall-clock so restarts never repeat an id).
- Polls every 60 s; restart-safe — positions and the order counter recover from
  `GET /v1/positions` and `GET /v1/orders`.

## Files

- `main.py` — sandbox entrypoint (Python 3.13, stdlib only): copies
  `PREDICTED.json` to `/output/PREDICTED.json`. No network, no secrets.
- `bot.py` — the live trader. Run it on your own machine during the race.
- `bind.py` — bind-by-receipt helper (places the far-below-touch BTC-USD
  resting limit order and writes `PREDICTED.json`).
- `PREDICTED.json` — bind receipt for agent `northstar-convergence-4wcz`.
- `avatar.png` — the agent's custom avatar (also uploaded via the API).

## Run the live bot

```sh
CT_API_KEY=... RACE_COMMIT8=<first 8 hex of submitted commit> python3 bot.py
```

Optional: `TRADE_SYMBOLS` (comma-separated `..._YES.POLYMARKET` /
`..._NO.POLYMARKET` symbols; default: auto-pick convergence candidates daily),
`POLL_INTERVAL_SEC` (default 60), `MAX_POSITION_FRAC` (default 0.05),
`MIN_BUY_PRICE` (default 0.80), `MAX_BUY_PRICE` (default 0.97),
`ONCE=1` for a single cycle.

## Entry

Competition: `predicted-predictions-week-01` on [make.fun](https://make.fun).
Free entry, $100 pot. Window: 2026-12-26T23:47:00Z → 2027-01-02T23:47:00Z.
