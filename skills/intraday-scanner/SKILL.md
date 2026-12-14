---
name: intraday-scanner
description: |
  Intraday scanner for an NSE watchlist on 5-minute bars. Ranks a short list on relative volume,
  strength against NIFTY, VWAP position, 5- and 15-minute EMA alignment and liquidity, with every
  feature shown, the data time stamped and stale or forming bars left out. Shows each stock's
  VWAP breakout-retest setup state from the same code as the intraday backtest: watching a level,
  broken out, retested, or READY with buy-stop, stop, target, quantity and R:R after costs. NIFTY
  and sector direction are checked or marked "not checked". paper.py journals every valid setup
  (taken, skipped or missed), paper and live trades with each charge and rule breaks, and reports
  pilot readiness. Stdlib only; optional read-only Kite refresh. Never places orders.

  Use when the user asks: "scan my intraday watchlist", "which stocks have a setup now", "any VWAP
  retest setups", "top 5 intraday candidates", "is INFY near a breakout", "log this paper trade",
  "am I ready for the live pilot" or "how did my skipped setups do".
---

# Intraday Scanner (NSE, 5-minute)

A shortlist and a setup state, never an order. The scanner refuses to guess: a stock whose data is
stale, missing today or still forming is excluded and listed with the reason, not scored.

## Commands

```bash
python3 scripts/scan.py --dir ~/.kite/data --watchlist watchlist.csv
python3 scripts/scan.py --dir ~/.kite/data --watchlist watchlist.csv --refresh   # today's bars + quotes from Kite
python3 scripts/scan.py --dir data --watchlist watchlist.csv --now "2026-12-10 10:36" --all --json
python3 scripts/scan.py --dir data --watchlist watchlist.csv --exclude asm-gsm.txt --min-traded-cr 50
```

- **Watchlist** (required): a CSV with `symbol`, `sector` (the index name, e.g. `NIFTY IT`) and
  `note`. `references/watchlist-example.csv` is an example to edit, not a recommendation.
- **Data**: `SYMBOL-5minute.csv` files as `../broker-integration/scripts/kite_data.py history`
  writes them, plus `NIFTY 50-5minute.csv` and one file per sector index. Download at least 20
  sessions first so relative volume and traded value have a baseline.
- **`--refresh`** fetches today's 5-minute bars for the watchlist, NIFTY 50 and the sector indexes,
  and a market quote for the bid-ask spread. It is read-only and needs the Kite Connect environment
  variables (`docs/kite-setup.md` at the repo root). A quote older than 2 minutes is not used.
- **`--now`** scans as of a past time (bars after it are ignored), for review and testing.

## What it checks

| Step | Rule |
|---|---|
| Freshness | Only bars closed by now count. No closed bar today, a stale feed (over 2 bars old while the market is open), or bad data → excluded |
| Filters | Average daily traded value ≥ ₹25 crore (20 sessions), price ≥ ₹50, spread ≤ 0.10% when quoted, `--exclude` list |
| Score (0-100) | 30% relative volume, 25% move from today's open minus NIFTY's, 15% distance above VWAP, 15% EMA 9 > 20 on 5 and 15 minutes, 15% traded value. Ranks inside this scan only |
| NIFTY / sector | Last completed 15-minute close above its EMA 20 and above the day's open. Missing or stale = "not checked", and READY setups are held back unless `--no-market` / `--no-sector` |
| Setup state | The `vwap-retest` rules of `backtest-lab` (`../backtest-lab/scripts/intraday.py`), replayed over today's bars |

Setup states: **WATCH** (levels above price), **SETUP** (broken out and waiting for the retest, or
retested and waiting for a green confirmation candle), **READY** (buy-stop valid for the next bar
only, stop under the retest low, target, quantity for ₹100 risk with costs, R:R after costs), and
**HELD** (a confirmed setup that fails a rule: below 2:1 after costs, outside 09:30-14:45, a filter,
NIFTY/sector not checked, or a quote older than 2 minutes), and **DONE** (the setup's buy-stop would
already have filled today; the scanner simulates fills as the backtest does, so there is one entry
per stock per day).

## Before acting on READY

1. Run `trading-discipline` gate with your journal: loss limits, trades today, open positions.
2. Check news, results and corporate actions for the stock today.
3. Confirm the price and spread on the broker screen. Place the order yourself; nothing here does.

The setup itself is a hypothesis until `backtest-lab` shows it beats the random baseline after costs
out of sample, and paper trading agrees.

## Paper-trading journal (`scripts/paper.py`)

The journal records every valid setup, including the ones you skip, not just the winners. It
records what you did after you did it, in paper or live mode, and never places an order.

```bash
python3 scripts/scan.py --dir ~/.kite/data --watchlist watchlist.csv --refresh --log   # log READY/HELD setups
python3 scripts/paper.py setups --date 2026-12-10
python3 scripts/paper.py take 20261210-INFY-orh-1035 --fill 1523.60 --time 10:41      # gate first
python3 scripts/paper.py skip 20261210-TCS-pdh-1110 --reason "results tomorrow"       # or --missed
python3 scripts/paper.py close T20261210-01 --exit 1541.20 --time 12:05 --reason target
python3 scripts/paper.py status                                                        # breaker room, 15:15 check
python3 scripts/paper.py report --bars-dir ~/.kite/data --backtest bt-vwap.json        # dashboard + readiness
```

- **Files.** `setups.csv`, `journal.csv` and `sessions.csv` live in `INTRADAY_JOURNAL_DIR`
  (default `~/.intraday-desk`). A folder inside the repository is refused, so trading records are
  never committed.
- **Compatible with your other tools.** `journal.csv` uses the journal columns, so
  `trading-discipline` `review` and `breaker` read it unchanged.
- **What a setup row records.** Data source and timestamp, strategy version (name plus a parameter
  fingerprint), scanner rank and score, VWAP, EMA 9 and 20, RVOL, ATR and RSI. Also the level, the
  breakout, retest and confirmation times, the planned entry, stop, target, quantity and ₹ risk, the
  R:R after costs, READY or HELD with the reason, and your decision.
- **`take`.** It runs the `trading-discipline` gate with the pilot rules and the journal: loss
  limits, trades today, open positions, entry window and R:R after costs. The charges it gives the
  gate include a 5 bps exit-slippage allowance, so a tight stop is judged the same way as in the
  backtest and the scanner. A BLOCK is refused unless you pass `--override "reason"`, which is
  logged as a rule break.
- **Automatic rule-break tags.**
  - At entry: `gate-override`, `held-setup` (a HELD setup taken anyway), `chased` (fill more than
    0.1% above the buy-stop), `oversize`, `window` and `late-entry` (after the bar the buy-stop was
    valid for).
  - At exit: `late-stop-exit` (more than 0.1% under the stop on a `stop` exit; record a real gap
    with `--reason stop-gap`) and `not-flat` (after 15:15 or overnight).
  - Add your own with `--mistake`. Rule adherence is the share of trades with no tags at all.
- **`close`.** It records each charge from `trading-costs` (brokerage, STT, exchange, SEBI, IPFT,
  stamp duty, GST), gross and net P&L, slippage against the plan, and R on the planned risk.
- **`report`.**
  - Win rate, average win and loss, expectancy after costs, profit factor, ₹ drawdown and
    cumulative R.
  - Breakdowns by entry time, symbol, sector, setup, strategy version, and paper against live.
  - Rule breaks, and the skip reasons with how often each was used.
  - `--bars-dir` replays each skipped or missed setup on its own bars with the backtest's fill
    rules, to show whether skipping helped.
  - `--backtest` (from `intraday.py run --json`) compares paper and backtest expectancy for the
    same strategy version.
  - **Pilot readiness gates:** 20+ sessions, 30+ setups, 50+ paper trades, positive expectancy,
    profit factor above 1.3, drawdown within ₹1,500, rule adherence of at least 90%. Passing them
    is a reason to decide, not proof of future profit.

## Output

```
INTRADAY SCAN | data as of HH:MM (last closed 5-minute bar) | checked <date time> IST
NIFTY 50: up / not up / NOT CHECKED (15m close, EMA20, open)
# Symbol Score Price %prev %open vsNIF VWAP% RVOL EMA5/15 ATR% ₹cr/d Spread Sector
Setups: SYMBOL STATUS text | Excluded (not scored): SYMBOL reason | Score weights | Notes
```

_Educational analysis, not investment advice. Nothing here places an order._
