# Intraday pilot preset (₹25,000, NSE cash, long-only, manual orders)

These commands turn one set of pilot rules into flags for the existing calculators. They are
**experimental starting limits, not validated values**. Reassess them after backtesting and at
least 20 paper-trading sessions. Nothing here places an order.

## The rules and where each is enforced

| Rule | Value | Enforced by |
|---|---|---|
| Capital | ₹25,000 | `--capital 25000` everywhere |
| Planned risk per trade, charges included | ₹100 (0.4%) | `risk.py size --risk-amt 100`, gate `--risk-amt-limit 100 --risk-pct-limit 0.4` |
| Daily / weekly / monthly loss limit | ₹200 / ₹600 / ₹1,500 | `--daily-pct 0.8 --weekly-pct 2.4 --monthly-pct 6` |
| Max trades per day | 2 | gate `--max-trades-per-day 2 --journal …` |
| Max open positions | 1 | gate `--max-open-positions 1 --journal …` |
| Minimum reward:risk | 1:2 after costs | gate `--min-rr 2 --rr-after-costs --charges …` |
| Entry window | 09:30 to before 14:45 IST | gate `--no-entries-before 09:30 --no-entries-after 14:45` |
| Max exposure | ₹25,000 | `risk.py size --max-alloc-pct 100` (no leverage) |
| Flat by | 15:15 IST, closed manually | Not automated. Do not rely on broker auto square-off |

Exchange and broker timings change: confirm MIS square-off time and charges with Zerodha.

## Per-trade routine

```bash
# 1. Exact charges for the planned round trip (target leg shown)
python3 skills/trading-costs/scripts/charges.py --segment intraday --broker zerodha \
    --buy 500 --sell 512 --qty 18

# 2. Can I trade now? (GREEN / AMBER / RED and allowed risk)
python3 skills/trading-discipline/scripts/discipline.py breaker journal.csv --capital 25000 \
    --risk-pct 0.4 --daily-pct 0.8 --weekly-pct 2.4 --monthly-pct 6

# 3. Size it: fixed ₹100 risk, costs included
python3 skills/position-sizing/scripts/risk.py size --capital 25000 --risk-amt 100 \
    --entry 500 --stop 495 --max-alloc-pct 100 --cost-pct 0.11

# 4. Gate it with every pilot rule (BLOCK = no order ticket)
python3 skills/trading-discipline/scripts/discipline.py gate --capital 25000 --segment intraday \
    --entry 500 --stop 495 --target 512 --qty 18 --charges 10 --plan-written yes \
    --journal journal.csv --risk-pct-limit 0.4 --daily-pct 0.8 --weekly-pct 2.4 --monthly-pct 6 \
    --min-rr 2 --rr-after-costs --risk-amt-limit 100 \
    --no-entries-before 09:30 --no-entries-after 14:45 \
    --max-trades-per-day 2 --max-open-positions 1
```

Pass `--charges` the larger of the stop-leg and target-leg totals from step 1. Add `--regime`,
`--asm-gsm`, `--event` and `--circuit-locked` whenever you know them: the gate skips what it is not
told.

## Journal

One row per trade in `journal.csv`. An open trade has a blank `exit` and a blank `pnl`:

```csv
date,time,symbol,side,entry,exit,stop,qty,charges,segment,setup,mistake,notes
2026-12-09,10:20,INFY,long,1500,1497,1498,40,25,intraday,vwap-retest,,
2026-12-09,11:05,TCS,long,3200,,3195,15,,intraday,vwap-retest,,still open
```

## Why the costs matter at this size

A trade at full ₹25,000 exposure with a ₹2 stop (0.4%) and a ₹4 target (1:2) costs about ₹27 on
Zerodha. That makes the outcomes +₹173 or −₹127, so the real reward:risk is 1.36:1. The breakeven
win rate rises from 33% to about 42%, and the gate blocks the trade. Charges are about 0.11% of the
position per round trip, so the tighter the stop, the bigger their share of the risk. With a 1%
stop they take about 10%.

## Intraday indicators

Session VWAP, EMA 9 and 20, relative volume and previous-day levels for 5-minute bars, after a data
check (missing, forming or stale bars):

```bash
python3 skills/technical-analysis/scripts/ta.py intraday --csv infy-5m.csv
python3 skills/technical-analysis/scripts/ta.py intraday --csv infy-5m.csv --resample 15
```

Data source for history and live bars: Kite Connect (₹500/month), through the read-only
`kite_data.py` adapter. Setup, environment variables and the history-depth check are in
[kite-setup.md](kite-setup.md).

## Backtest

The pilot rules are the defaults of the intraday backtest, so a plain run tests them:

```bash
python3 skills/backtest-lab/scripts/intraday.py run --dir ~/.kite/data --strategy random     --trades-csv bt-random.csv
python3 skills/trading-discipline/scripts/discipline.py review bt-random.csv
```

`random` is the baseline: random entries under the same risk rules and costs. A setup has no edge
unless it beats it after costs, in every time period of `--split 60/20/20`, not just in-sample.
Passing the research gates is a reason to start paper trading, not to trade with real money.

## Testing the VWAP breakout-retest hypothesis

```bash
# Data: 5-minute history for the watchlist, NIFTY 50 and each sector index (kite_data.py history)
python3 skills/backtest-lab/scripts/intraday.py run --dir ~/.kite/data --watchlist watchlist.csv     --strategy vwap-retest --baseline 20 --trades-csv bt-vwap.csv --skipped-csv bt-vwap-skipped.csv
python3 skills/backtest-lab/scripts/intraday.py sweep --dir ~/.kite/data --watchlist watchlist.csv     --strategy vwap-retest --grid rvol_min=1.2,1.5,2 retest_bars=4,6,8
```

Choose on in-sample, check validation once and run `--reveal-oos` only at the end. If the setup
does not beat `beats-random` and stay positive out of sample, it has no edge: change the idea, not
the parameters.

## Daily routine (IST)

| Time | Do | Command |
|---|---|---|
| 09:00-09:15 | Kite login, news and corporate actions, update `--exclude` (ASM/GSM, results today) | `kite_data.py login-url`, `session` |
| 09:15-09:30 | Watch the open. No entries | |
| 09:30-10:00 | Scan, shortlist and log setups | `scan.py --dir ~/.kite/data --watchlist watchlist.csv --refresh --log --exclude today.txt` |
| 10:00-12:00 | Main setup window: rescan after each 5-minute close | same scan; READY → `paper.py take` (runs the gate), or `paper.py skip --reason` |
| 12:00-13:30 | Be selective; skip marginal setups | |
| 13:30-14:45 | Second setup window | |
| 14:45 on | No new entries | |
| By 15:15 | Close open positions by hand and confirm flat | `paper.py close …`, then `paper.py status` |
| After close | Decide every setup still undecided, review | `paper.py status`, `paper.py report --bars-dir ~/.kite/data` |

## Paper trading

Paper-trade until `paper.py report` shows **PILOT READINESS** passing: 20+ sessions, 30+ valid
setups, 50+ paper trades, positive expectancy, profit factor above 1.3, drawdown within ₹1,500 and
rule adherence of at least 90%.

- **Paper fills.** Record the price you would have got, read from the screen when the buy-stop
  triggers, not the price you hoped for.
- **What counts as a session.** A day you scanned with `--log` counts, even with no setup. Sitting
  out a bad day is part of the test.
- **Skipped setups matter.** `report --bars-dir` shows what each skipped setup would have done. If
  skips often turn out to be winners, the problem is hesitation, not the strategy.
- **Compare with the backtest.** Pass `--backtest` with the output of
  `intraday.py run --json > bt-vwap.json`. A paper result well below the backtest for the same
  strategy version points to execution or rule-following, so fix that before changing parameters.
- **Change one thing at a time.** A parameter change creates a new strategy version, so its results
  are reported separately.

After readiness passes, the live pilot still needs your explicit decision. Use `--mode live` and
place every order yourself. Do not scale up after a short winning streak.

## Not covered yet

- Importing fills from Kite's trade book. It could be read-only, and would only be added if you ask.
- Screenshots: add a chart path or link with `--chart`.
- Yearly income tax on intraday income, which `indian-tax-for-traders` covers.
NSE's 2027 holiday list is added once the official circular is published.
