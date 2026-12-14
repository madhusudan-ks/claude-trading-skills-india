---
name: backtest-lab
description: |
  Backtests rule-based swing ideas on NSE/BSE daily bars with Indian frictions built in: decide on
  the close and fill at the next open, gap-through stops, slippage, exact per-trade charges by
  segment and broker (STT, stamp duty, GST, DP), whole shares or lots, circuit-band no-fills,
  futures-only shorts and an optional STCG/LTCG estimate. Six built-in strategies; CAGR vs
  buy-and-hold, drawdown, Sharpe/Sortino, profit factor, expectancy in ₹ and R; parameter sweeps
  with a plateau-or-spike read, walk-forward and Monte Carlo. backtest.py, stdlib only, offline.
  intraday.py: long-only 5-minute NSE backtests (VWAP breakout-retest) with the pilot rules.

  Use when the user asks: "backtest this strategy", "would a 20/50 crossover have worked on X",
  "is this edge real or curve-fit", "optimise my parameters", "walk-forward test", "Monte Carlo my
  trades", "what drawdown should I expect", "do charges kill this idea", "does a NIFTY 200-DMA
  filter help", or before putting real money behind any mechanical rule.
---

# Backtest Lab

A backtest cannot prove an idea works. It can show quickly that an idea does not. Judge a rule set
by how little it degrades when Indian charges, overnight gaps, unseen years and bad luck are piled
on, and treat a spectacular first run as a reason for suspicion.

## Commands

```bash
python3 scripts/backtest.py strategies                                  # rules and defaults
python3 scripts/backtest.py run --csv tcs.csv --strategy sma-cross --params fast=20 slow=50
python3 scripts/backtest.py run --symbol POLYCAB --strategy 52w-high --risk-pct 1 --tax --trades-csv t.csv
python3 scripts/backtest.py run --csv hdfcbank.csv --strategy donchian-breakout --regime-csv nifty.csv
python3 scripts/backtest.py run --csv nifty.csv --strategy sma-cross --segment futures --lot-size 65 \
    --allow-short --leverage 3 --size-pct 300
python3 scripts/backtest.py sweep --csv tcs.csv --strategy sma-cross --grid fast=10,20,30 slow=50,100,200
python3 scripts/backtest.py walkforward --csv tcs.csv --strategy donchian-breakout \
    --grid entry_n=20,40,55 exit_n=10,20 --is-bars 756 --oos-bars 252
python3 scripts/backtest.py montecarlo --csv tcs.csv --strategy ema-pullback --sims 2000 --seed 7
python3 scripts/backtest.py montecarlo --from-trades t.csv --ruin-dd 25
```
Inputs follow `technical-analysis`: `--csv`, `--candles` (broker-MCP JSON, null candles skipped) or
`--symbol` (yfinance, `--period 10y`). `--start` sets the first trading day while earlier bars still
warm up the indicators. `--grid` also takes ranges (`fast=10:50:10`). Every command takes `--json`.
Bad input exits 2 with one `error:` line.

## Strategies (`--strategy`, override with `--params key=value`)

| Name | Rule (long side; shorts mirror it) | Defaults |
|---|---|---|
| sma-cross | fast SMA crosses above slow; out when back below | fast 20, slow 50, stop 3×ATR |
| ema-pullback | close above a rising trend EMA, low tags the EMA, close back above it | ema 20, trend 100, 2×ATR, target 2R, 20 bars |
| **rsi-reversion** | RSI(period) below buy_below while above the trend SMA; out above sell_above | 2, 10, 70, trend 200, 10 bars |
| donchian-breakout | close above the prior entry_n high; out below the prior exit_n low | 20 / 10, 2×ATR |
| bollinger-reversion | close below the lower band; out at the middle band | 20, k 2, trend 0 (off), 20 bars |
| 52w-high | close above the prior lookback-bar high; out below the exit SMA | 252, exit_ma 50, 2.5×ATR |

Every strategy also takes `stop_atr` (k × ATR14 from the fill), `stop_pct` (overrides it),
`target_r` and `max_hold` (bars), where 0 turns each one off. There is no custom-code hook: new
rules are added to the script as reviewed code.

## How orders and costs are simulated

- **No look-ahead.** Signals use bars up to and including the signal bar's close. The order fills at
  the next bar's open, never at the close that produced it.
- **Stops and targets** rest in the market. A gap through the level fills at the open (a stop at ₹101
  after a ₹96 open books ₹96). If one bar touches both, the stop is assumed to have filled first.
- **Slippage** `--slippage-bps` (default 5) on every fill. Use 15–30 for small caps.
- **Charges** come from `trading-costs` (charges.py) for each round trip, by `--segment
  delivery|intraday|futures` and `--broker`. A delivery buy sold the same day is charged as intraday.
- **Sizing**: `--size-pct` (default 100% of equity), `--risk-pct` (risk to the initial stop, the
  `position-sizing` method) or `--fixed-inr`. The size is set on the signal close, capped by the cash
  available at the fill, and rounded down to whole shares or whole `--lot-size` lots (futures, SME).
- **Intraday** turns each signal into a next-session open-to-close MIS trade.
- **Shorts** need `--segment futures --allow-short`. An Indian cash-market short has to be bought
  back the same session (SLB aside), so a multi-day short only exists as futures. Futures notional ≤
  equity × `--leverage`. Rollover, basis and margin calls are not modelled.
- **Circuits**: with `--circuit-band 2|5|10|20`, an open at the band limit gets no fill. The entry is
  skipped; an exit or stop waits for the next unlocked open. Each case is listed under order events.
- **Regime filter**: `--regime-csv nifty.csv` (or `--regime-symbol NIFTY`) allows longs only while the
  benchmark closes above its `--regime-ma` (200) SMA on the signal day, and shorts only below it.
- **Cash** earns nothing. Sharpe and Sortino subtract `--rf` (default 6.5% a year, about a liquid
  fund or T-bill; change it).
- **`--tax`** applies `indian-tax-for-traders` rates for a rough post-tax view: STCG 20% (held ≤12
  months), LTCG 12.5% above ₹1.25 lakh per FY, intraday and futures at `--slab-pct`, plus 4% cess.
  It is approximate: losses are not carried forward and STT is treated as deductible, which it is not.

## Reading the output

- **Versus buy-and-hold** (delivery, one round trip). A rule earns its keep with a better Sharpe or
  Calmar, or a much smaller drawdown, not just a higher return in a bull market.
- **Max drawdown and longest underwater stretch**: would you have kept following the rules through it?
- **Profit factor** (after charges) below 1.2 is thin. Above 2 on fewer than 30 trades is suspicious.
- **Expectancy**: about +0.2R or more after costs is worth a closer look. Breakeven trades (net ₹0)
  count as neither wins nor losses and do not end a losing streak.
- **Charges as % of gross profit** above 25% means costs, not the market, own the result.
- **Yearly table**: one great year carrying the whole test is regime luck.
- **Sweep**: *plateau* (neighbours keep ≥75% of the best score) is what you want. *Slope* means pick
  the middle of the good zone. *Spike* means curve-fit. The luck hurdle is the Sharpe the best of N
  zero-edge variants would show by chance; the best cell should clear it comfortably.
- **Walk-forward**: efficiency = out-of-sample CAGR ÷ mean in-sample CAGR. ≥0.5 holds up; below 0
  fails. Frequent parameter changes mean the "optimum" is noise.
- **Monte Carlo**: size for the 95th-percentile drawdown, not the backtest's one path. *bootstrap*
  varies the outcome; *shuffle* only reorders the trades (final equity is fixed, the path is not).

## Checklist: try to break the idea before it breaks your account

1. **Look-ahead**: can every input be known before the order? Today's high/low or close cannot
   trigger an entry today. Dividend-adjusted closes are not prices anyone traded at.
2. **Survivorship**: today's NIFTY 50 or a current screener list are winners by construction. Ten
   years on them flatters every long strategy. Add names that were dropped, delisted or merged, or
   test the index itself.
3. **Overfitting**: each extra grid cell is another lottery ticket. Keep grids coarse, insist on a
   plateau, walk forward, and leave the last 1–2 years untouched until the very end.
4. **Costs**: a delivery round trip at Zerodha costs about 0.24% of the position (STT 0.1% a side,
   stamp duty, DP charge). 100 full-size round trips a year is about 24% of capital before any edge.
   High-turnover ideas die here. Rerun at 2–3× slippage and on a costlier broker.
5. **Regime**: does it only work in 2020–21-style rallies? Check the yearly rows, add `--regime-csv`,
   and include a bad phase (2008, 2015–16, 2018 small caps, March 2020, late 2024–early 2025).
6. **Data**: Yahoo history usually adjusts splits and bonuses, but not always. Moves of 25% or more
   overnight are flagged; check them. Dividends are left out for both the strategy and buy-and-hold.
7. **Small samples**: under 30 trades is an anecdote. Run the same rules on several stocks and look
   at the spread of results, not the best one.
8. **Execution**: thin names lock at circuits and slip more (`--circuit-band`, higher slippage). Stop
   orders are DAY-only on exchanges, so a real system needs GTTs (see `breakout-planner`).

## Intraday backtest (5-minute NSE bars, long only)

`scripts/intraday.py` tests a long-only intraday strategy on a watchlist of 5-minute CSVs, such as
the files `../broker-integration/scripts/kite_data.py history` writes (`INFY-5minute.csv`). The defaults
are the ₹25,000 pilot rules (see `docs/intraday-pilot.md` in the repository).

```bash
python3 scripts/intraday.py strategies
python3 scripts/intraday.py run --dir ~/.kite/data --strategy random --trades-csv t.csv
python3 scripts/intraday.py run --dir ~/.kite/data --strategy orb --params target_r=3 --split 60/20/20
python3 scripts/intraday.py run --csv INFY-5minute.csv TCS-5minute.csv --strategy orb --slippage-bps 10
python3 scripts/intraday.py run --dir ~/.kite/data --watchlist watchlist.csv --strategy vwap-retest --baseline 20
python3 scripts/intraday.py sweep --dir ~/.kite/data --watchlist watchlist.csv --strategy vwap-retest     --grid rvol_min=1.2,1.5,2 retest_bars=4,6,8
```

**`vwap-retest`, the pilot hypothesis.** Each rule is exact, so the backtest and
`intraday-scanner` read a setup the same way:

- **Levels.** Resistance is the previous-day high, the opening-range high (09:15 + `or_min`) or the
  latest intraday swing high (a high above `swing_k` bars each side).
- **Breakout.** A bar starting at 09:30 or later closes above a level by `break_atr` ATRs. The
  previous close must not already be clear of it, and a wick doesn't count. The breakout bar also
  needs a close above VWAP, 9 EMA above 20 EMA, and RVOL at least `rvol_min` (1.5).
- **Retest.** Within `retest_bars` (6) bars, a bar dips to within `retest_tol_atr` (0.25 ATR) of the
  level without closing more than that below it. A close `fail_atr` (0.5 ATR) under the level
  cancels the setup.
- **Confirmation.** A green bar closes in the upper half of its range, above the level and VWAP.
- **Order.** A buy-stop at that bar's high, for the next bar only. The stop is `stop_atr` (0.1 ATR)
  under the retest low, and the target is `target_r` (3) times the risk.
- **Filters.**
  - The last *completed* 15-minute bar must have 9 EMA above 20 EMA.
  - NIFTY 50 (`--market-csv`, or `NIFTY 50-5minute.csv` in `--dir`) and the stock's sector index
    (watchlist `sector` column) must each be above their 15-minute EMA 20 and the day's open.
  - A confirmed setup that a filter rejects is logged in `--skipped-csv` with the reason.
  - When the index data is missing, the report says the filter was NOT applied.
- **Optional variants, off by default.** `vwap_exit=1` exits after a close below VWAP; `be_at_r=1`
  moves the stop to entry at +1R.
- **Trade notes.** Each trade's `notes` column records the level, breakout, retest and confirmation
  times.

**Tuning without fooling yourself.**

- **`sweep`.** It scores at most 64 grid cells on the first 60% of sessions. Data after that is cut
  off, not just ignored.
- **Robustness.** It gives the same plateau-or-spike verdict as `backtest.py sweep`.
- **Validation.** The best cell runs once on the next 20%.
- **Out-of-sample.** The last 20% stays hidden until `--reveal-oos`. Look once, at the end.
- **`--baseline 20`.** This runs the random baseline with 20 seeds under the same rules. The
  `beats-random` gate passes only above their 90th percentile.

- **Decisions and fills.** Bars are stamped by start time. A strategy decides on a bar's close and
  only sees that bar and earlier ones (asking for a later one raises an error). Market orders fill
  at the next open. A buy-stop works for the next bar only: it fills at its level, or at the open
  if the bar opens above it.
- **Exits.** Stop and target rest in the market. A gap through the stop fills at the open. If one
  bar touches both, the stop fills first, including on the entry bar. Nothing fills on a zero-volume
  bar.
- **Session rules.** There are no signals or fills before 09:30 or from 14:45. Positions exit at
  the open of the 15:15 bar, or at the last close if a session's data ends early, so nothing is held
  overnight.
- **Pilot rules, across the whole watchlist.**
  - ₹100 risk per trade, costs included, with exposure capped at ₹25,000.
  - At least 2:1 reward:risk after costs.
  - At most 2 trades a day and 1 position.
  - Loss limits of ₹200 a day, ₹600 a week (Mon–Sun) and ₹1,500 a calendar month. A trade is
    skipped if a full stop-out could breach one, the same rule as the `trading-discipline` breaker.
  - When several stocks signal on the same bar, the strategy's score decides which is taken.
- **Costs.** Exact Zerodha intraday charges (`--broker` to change), plus 5 bps slippage per fill.
- **Report.**
  - Win rate, expectancy in ₹ and R after costs, profit factor, ₹ and % drawdown, and the worst
    day, week and month.
  - Charges as a share of gross profit.
  - Results by entry time, symbol and month, and in-sample / validation / out-of-sample periods in
    date order (`--split`).
  - A shuffle Monte Carlo of the drawdown, the skipped signals with their reasons, and four research
    gates (30+ trades, positive expectancy, profit factor above 1.3, drawdown within the monthly
    limit).
- **Trades CSV.** `--trades-csv` uses the journal's columns, so `trading-discipline` can review it.
- **Strategies.** `orb` (opening-range breakout) and `random` are reference strategies for checking
  the engine, not trading candidates. A real setup has to beat `random` after costs.
- **Tight stops and costs.** A 1-ATR stop on 5-minute bars is usually too tight to clear 2:1 after
  costs. Charges take too large a share of the risk.
- **Watchlist bias.** A watchlist picked today has survivorship bias.

## Workflow with other skills

1. `market-regime` (../market-regime/scripts/regime.py): test whether a NIFTY trend filter
   (`--regime-csv`) cuts drawdown more than it cuts return before using it live.
2. Run `run` → `sweep` → `walkforward` → `montecarlo`, and stop at the first red flag.
3. `position-sizing` (../position-sizing/scripts/risk.py): choose a `--risk-pct` that keeps the Monte
   Carlo 95th-percentile drawdown survivable.
4. `trading-discipline`: `--trades-csv` writes journal columns, so
   `python3 ../trading-discipline/scripts/discipline.py review t.csv` breaks the backtest down by
   weekday and setup. Compare it with your live journal later; a large gap is a warning.
5. `breakout-planner`: 52w-high and donchian-breakout are rough stand-ins for its Stage-2 entries.
   They tell you whether breakout buying pays on a stock at all, not whether a given VCP will work.

Limits of `backtest.py`: one symbol and one position at a time (no portfolio rotation), daily or
weekly bars, no options, no tick rounding. `intraday.py`: long-only cash equities, no tick rounding,
no partial exits, one setup per stock per day, 15-minute context only.

## Output

```
NAME: strategy (params) | segment on NSE via broker | capital | sizing | slippage
start → end | bars (years) | signal on close, fill next open | charges as of <date>
Strategy vs Buy & hold: total return, CAGR, max DD, volatility, Sharpe (rf), Sortino, Calmar
Trades N: W / L / BE | win rate | avg win / loss | PF | expectancy ₹ (R) | payoff | losing streak
Exposure | avg hold | max DD dates | longest underwater | charges (% of gross profit) | slippage
Year table | last trades | order events | red flags | data notes
```

_Educational analysis, not investment advice. A backtest describes the past, not your next trade._
