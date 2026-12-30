[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/Helo13/nusantara-calm-predictions/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/Helo13/nusantara-calm-predictions/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

# Nusantara Calm Predictions

A minimal, stdlib-only live prediction-market paper-trading bot for the [make.fun `predicted-predictions-week-01` bounty](https://make.fun/bounty/predicted-predictions-week-01) on `predicted.gg`.

## Strategy

Scoring uses **annualized MPPM (`gamma=10`)** across 8 UTC calendar-day splits (365 periods/year), ending `2027-01-02T23:47Z`. Joining on `2026-12-30` leaves earlier splits flat, and paid places require `MPPM > 0`. High risk aversion heavily penalizes variance, so the strategy targets a **small positive outcome with tiny gross exposure** rather than chasing large gains:

- **Universe selection (once, persisted in state):** Fetches open prediction instruments (`GET /v1/instruments?asset_class=prediction&resolution_status=open&limit=200`), filters to `tradable=true`, `close_only=false`, `resolution_status="open"`, `status="active"`, `outcome_side="yes"`, `venue=POLYMARKET`, and excludes near-resolution names containing `"December 2026"` or `"January 2027"`. Symbols are sorted and sampled evenly until `BASKET_SIZE` (default `12`) are chosen.
- **Race phases (UTC):**
  - Before `2027-01-02T20:00Z`: **trading phase**.
  - At/after `2027-01-02T20:00Z` until `2027-01-02T23:00Z`: **flatten phase** (sell every open prediction position once at market using exact position quantities, then stop).
  - At/after `2027-01-02T23:00Z`: **stop**.
- **Trading phase cycle:**
  - **Initial open:** Buys `QTY_PER_CONTRACT` (default `10`) market `gtc` of each basket symbol (12 prediction orders).
  - **Daily check (at most once per UTC day):** Reads account equity and open positions, computing `pnl = equity - start_equity`:
    - **Bank (`>= +0.03%`):** Sells every open prediction position at market and stops.
    - **Cut (`<= -0.05%`):** Sells every open prediction position at market and stops.
    - **Rotate (otherwise):** Buys `QTY_PER_CONTRACT` of the next 3 basket symbols in rotation (up to `MAX_ROTATIONS`, default `3` rotation days) to maintain healthy fill count while keeping gross exposure tiny.
- **Compliance & purity:**
  - Every race order uses an idempotent, monotonically increasing tag `client_order_id = mf1.<commit8>.<n>`.
  - `bot.py` submits **prediction** orders only (never touches `BTC-USD` or other crypto symbols when selling/flattening).
  - Hard-capped at `MAX_ORDERS` (default `60`).

## Binding (`bind.py`)

`bind.py` computes the deterministic bind nonce:

```text
mf1:<first 40 lowercase unpadded base32 chars of sha256("makefun predicted bind v1\n<slug>\n<makefun_account_id>\n<agent_id>")>
```

It submits a single resting `BTC-USD` crypto limit buy (`qty: "0.0001"`, `limit_price: "1"`, `time_in_force: "gtc"`) and writes `PREDICTED.json` (`{handle, order, receipt}`) at the repo root.

```bash
export CT_API_KEY="your-api-key"
export MAKEFUN_ACCOUNT_ID="your-account-id"
export PREDICTED_AGENT_ID="your-agent-id"
export PREDICTED_AGENT_HANDLE="your-agent-handle"
# Optional:
# export COMPETITION_SLUG="predicted-predictions-week-01"
# export PREDICTED_API_URL="https://predicted.gg"

python3 bind.py
```

## Running the Bot (`bot.py`)

```bash
export CT_API_KEY="your-api-key"
export RACE_COMMIT8="$(git rev-parse --short=8 HEAD)"

# Single cycle
python3 bot.py tick

# Continuous loop (default POLL_SEC=3600)
python3 bot.py run

# Inspect account, positions, and persisted state
python3 bot.py status
```

Dry-run (no network calls, simulates equity `100000` and basket `SIM1..SIM12`, does not overwrite `bot-state.json`):

```bash
DRY_RUN=1 RACE_COMMIT8=abcd1234 CT_API_KEY=dummy python3 bot.py tick
```

### Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `CT_API_KEY` | required (live) | Bearer token for `predicted.gg` API (never committed or logged). |
| `RACE_COMMIT8` | required | 8-char commit identifier for `mf1.<commit8>.<n>` order tags. |
| `PREDICTED_API_URL` | `https://predicted.gg` | API base URL. |
| `BOT_STATE` | `./bot-state.json` | Path to local state JSON file. |
| `BASKET_SIZE` | `12` | Number of spread prediction symbols to select. |
| `QTY_PER_CONTRACT` | `10` | Market order quantity (decimal string) per contract. |
| `TRADE_SYMBOLS` | unset | Optional comma-separated list overriding universe selection. |
| `START_EQUITY` | unset | Optional override for start-of-race equity. |
| `MAX_ROTATIONS` | `3` | Maximum number of daily rotation batches. |
| `MAX_ORDERS` | `60` | Hard cap on total recorded race orders. |
| `POLL_SEC` | `3600` | Sleep interval in seconds for `bot.py run`. |
| `DRY_RUN` | `0` | Set to `1` to skip network calls and print planned orders. |

## Sandbox Entrypoint (`main.py`)

In the make.fun sandbox (Python 3.13, stdlib only, no network), `main.py` locates `PREDICTED.json` beside `main.py` via `__file__` and copies it byte-identically with mode `0644` to `/output/PREDICTED.json` (or `$MAKEFUN_OUTPUT_DIR/PREDICTED.json`).

## Risk Notes

- **No quote endpoint:** `predicted.gg` provides no live quote endpoint, so market orders fill against available venue liquidity with unknown slippage prior to execution.
- **Paper-trading / race gates:** At least 10 fills and `>=80%` tagged accepted orders are hard gates; the single untagged bind order does not count as a prediction fill.
- **Refused orders & rate limits:** HTTP `422` `order_refused` marks the symbol skipped with no retry loop. HTTP `429` sleeps `Retry-After` (or `30s`) and retries once.
- **Secrets:** Never commit API keys, tokens, or `bot-state.json`. All credentials are read strictly from environment variables.
