# Changelog

## Unreleased (nse-intraday branch)

Opt-in personal rules for a small intraday account. Defaults are unchanged.

- `trading-discipline` gate: `--min-rr`, `--rr-after-costs`, `--risk-amt-limit`,
  `--no-entries-before`, `--no-entries-after`, `--max-trades-per-day` and `--max-open-positions`.
  The last two count journal rows, so they need `--journal`.
- `position-sizing` size: `--risk-amt` sizes to a fixed rupee risk instead of `--risk-pct`, and a note
  flags charges above `--cost-warn-pct` (20%) of the per-share risk. The `--cost-pct` help now says
  that small intraday orders cost about 0.11% round trip, not 0.05%.
- `docs/intraday-pilot.md`: a ₹25,000 NSE intraday pilot preset with the commands for each rule.
- `technical-analysis`: intraday indicators in `ta.py`: session VWAP, time-of-day relative volume
  (cumulative and per bar, earlier sessions only), previous-day high/low/close, 5- to 15-minute
  resampling with a partial-bar flag, and an `intraday` command with a data-quality and freshness
  check (missing, end-stamped, forming and stale bars). The command leaves out a forming last bar.
  Tests prove no look-ahead by truncation and by mutating future bars.
- `broker-integration`: `kite_data.py`, a read-only Kite Connect data adapter (login, instruments,
  chunked and throttled historical candles, a history-depth check). Secrets come only from
  environment variables; the token file and data folder are refused inside the repository; there
  are no order endpoints, and a test enforces that. Setup in `docs/kite-setup.md`.
- `backtest-lab`: `intraday.py`, a long-only intraday backtest on 5-minute bars across a watchlist.
  - Fills at the next open or through a buy-stop level; stop first when one bar touches both; no
    fill on zero-volume bars; flat at the 15:15 bar's open; exact Zerodha intraday charges plus
    slippage.
  - The pilot rules apply across all symbols: ₹ risk with costs, the minimum reward:risk after
    costs, trades per day, open positions, and day, week and month loss limits.
  - The report gives research gates, results by entry time, symbol and month, in-sample /
    validation / out-of-sample periods, a Monte Carlo and the skipped signals. The trades CSV uses
    the journal's columns.
  - Strategies see a guarded view that refuses later bars. Tests check that scrambling later bars
    leaves earlier trades unchanged.
  - `orb` and `random` are reference strategies only. `backtest.py` is unchanged.
- `backtest-lab` `intraday.py`: the `vwap-retest` hypothesis.
  - The levels are previous-day high, opening-range high and intraday swing high.
  - A breakout needs a close above the level, above VWAP, with 9 EMA over 20 EMA and RVOL. Then
    come a retest and a green confirmation candle, and a buy-stop with a structural stop.
  - Filters cover the 15-minute context and NIFTY and sector direction, aligned so that only
    completed bars count. Filtered setups are logged with their reason.
  - New `sweep` command: it scores on in-sample data only, checks validation once and keeps
    out-of-sample data hidden until `--reveal-oos`.
  - `--baseline N` adds a beats-random gate. `--watchlist`, `--market-csv` and `--sector-dir` are
    new.
- New skill `intraday-scanner` (`scan.py`).
  - A ranked shortlist with every feature shown and timestamped data.
  - Stale or forming data is excluded, and NIFTY or sector "not checked" holds a setup back.
  - The setup state comes from the backtest's own rules. A READY plan shows the buy-stop, stop,
    target, quantity and R:R after costs.
  - An optional read-only Kite refresh fetches today's bars and quotes.
- `broker-integration` `kite_data.py`: a read-only `quote` command that reads the bid-ask spread
  from market depth.
- `intraday-scanner` `paper.py`, a paper-trading journal.
  - `scan.py --log` records every valid setup, READY or HELD, with its features, plan, data
    timestamp and strategy version. It also counts the session.
  - `take` runs the `trading-discipline` gate first. Its charges include an exit-slippage allowance,
    and an override is logged as a rule break.
  - `skip` (or `--missed`) needs a reason.
  - `close` records each charge, P&L, R and slippage against the plan, and adds rule-break tags
    automatically.
  - `status` shows breaker room and gives the 15:15 open-trade warning.
  - `report` gives the dashboard, the skipped-setup replay on real bars, the paper-against-backtest
    comparison and the pilot readiness gates.
  - The journal folder is refused inside the repository, and `.intraday-desk/` is ignored by git.
- `backtest-lab` `intraday.py`: reports carry a `strategy_version` (name plus a parameter
  fingerprint). The engine's `snapshot` sizes a plan even when a filter holds the setup back.
- Fixes from the branch review:
  - **Gate.**
    - The 15:00 MIS cut-off now applies only to intraday. A delivery or F&O window with only
      `--no-entries-before` no longer blocks from 15:00.
    - `--charges 0` is a real value. Not passing `--charges` now means "unknown".
    - `--max-open-positions` with a past `--as-of` ignores trades opened later.
  - **`kite_data.py`.**
    - A 403 `PermissionException` now says the app lacks access, not "token expired".
    - "Today" is the IST date.
  - **`ta.py`.** The data check counts bars per session correctly for 10- and 60-minute data.
  - **Scanner.**
    - The snapshot simulates fills, so a stock whose buy-stop would already have filled is DONE,
      never a second READY.
    - A quote older than 2 minutes holds the setup back. It no longer skips the spread filter.
  - **`intraday.py`.**
    - Whole-number strategy parameters reject values such as 4.5 instead of truncating them.
    - A CSV named with a space and passed with `--csv` is loaded.

## 1.3.0 — 2026-11-13

Six new skills, each with a standard-library calculator and tests (35 skills, 560 tests).

- `stock-screener` (`screen.py`): CANSLIM-India, value-dividend, dividend-growth-pullback, GARP and
  quality-compounder screens on a Screener.in export, a safe `--where` filter language, near-misses,
  pledge/small-cap/negative-net-worth gates, bank and NBFC handling, and Screener.in query text.
- `macro-regime` (`macro.py`): a 6–24 month backdrop from crude, USD/INR, G-sec yields and curve,
  US 10-year, India VIX, smallcap and bank leadership, cyclicals vs defensives and equity vs gold,
  with regime labels (inflationary squeeze, easing tailwind, broadening, narrow, risk-off).
- `market-valuation` (`valuation.py`): NIFTY P/E, P/B and dividend-yield percentiles with the 2021
  consolidated-earnings break handled, yield gap vs the 10-year G-sec, market cap to GDP, and a 0–100
  froth score (valuation, retail activity, IPOs, complacency, MTF leverage) with a posture.
- `event-calendar` (`events.py`): holiday-adjusted expiries, exchange holidays, verified RBI MPC,
  FOMC, US CPI/jobs and MSCI dates, rule-based India macro releases, tax dates, results windows,
  a holding-window event-risk answer for `trading-discipline`, .ics export and a staleness check.
- `thesis-tracker` (`thesis.py`): trade-idea lifecycle with an enforced state machine, written kill
  criteria, review dates, catalysts and the LTCG countdown, post-mortems with luck-vs-skill
  quadrants, stats, and export to the trading journal. Crash-safe JSON store with a backup.
- `exhaustion-reversal` (`exhaustion.py`): parabolic-top score with upper-circuit streaks, holder
  scale-out plans, F&O-only short plans in whole lots, washout bottoms and news-reaction failures.

## 1.2.0 — 2026-11-02

Six new skills, each with a standard-library calculator and tests (29 skills, 378 tests).

- `fii-dii-flows` (`flows.py`): FII/DII cash-flow streaks and DII absorption, the FII index-futures
  long/short ratio from NSE's participant-wise OI files (format checked against NSE's archive),
  quarterly shareholding changes and pledge flags, bulk/block deal aggregation.
- `market-breadth` (`breadth.py`): % of stocks above 20/50/200 DMA, A/D line with index divergence,
  new 52-week highs/lows, McClellan oscillator and summation index, Zweig breadth thrust, uptrend
  ratio, sector participation and a 0–100 health score. Also works from an exchange A/D file.
- `momentum-scanner` (`momentum.py`): 4% momentum bursts, episodic-pivot gaps on 3× volume, a 1–99
  relative-strength rating, upper-circuit and surveillance-band flags, liquidity filter, and a
  hand-off to `breakout-planner`.
- `results-season` (`results.py`): results-day reaction session from announcement timing and the
  NSE holiday list, a 0–100 reaction score (A–D), post-results weekly drift setups, and a check for
  results inside a holding window.
- `pair-trading` (`pairs.py`): Engle–Granger cointegration with MacKinnon critical values, hedge
  ratio stability, half-life, z-score signals, and a stock-futures execution plan with whole-lot
  rounding, rollover and F&O-ban checks.
- `backtest-lab` (`backtest.py`): six built-in strategies, next-bar-open fills, gap-through stops,
  exact Indian charges per trade, parameter sweeps with plateau checks, walk-forward and Monte Carlo.

## 1.1.0 — 2026-11-01

Five new skills, each with a standard-library calculator and tests (23 skills, 200 tests).

- `market-regime` (`regime.py`): NIFTY/BANKNIFTY/SENSEX distribution days, follow-through days with
  an India-calibrated threshold, top-risk score, exposure ceiling. Falls back to NIFTYBEES/BANKBEES
  volume, or a price-only mode, because Yahoo index volume is unreliable.
- `sector-rotation` (`sectors.py`): NSE sectoral indices vs NIFTY with RRG quadrants, risk-on vs
  defensive tilt, midcap/smallcap size read, member breadth. Works offline from NSE index CSVs.
- `breakout-planner` (`breakout.py`): Stage 2 trend template, VCP and flat-base detection, pivot,
  GTT breakout plan with NSE tick sizes, circuit-band and liquidity checks, multi-stock scan.
- `trading-discipline` (`discipline.py`): daily/weekly/monthly loss circuit breaker, losing-streak
  cooldown, pre-trade gate with India checks (F&O ban, ASM/GSM, expiry day, auto square-off),
  performance review by setup and weekday, decision log.
- `portfolio-review` (`portfolio.py`): concentration, sector, group and market-cap limits, LTCG
  countdown, beta/volatility/drawdown, correlation clusters, portfolio heat, tax-aware rebalance.
  Reads Zerodha Console XLSX exports.
- README demo: `tools/make_demo.py` renders `docs/assets/demo.svg`, an animated terminal recording
  built from real calculator output.
- `ta.py`: added NIFTYMIDCAP150 and NIFTYSMALLCAP250 tickers; noted that Yahoo has no history for
  NIFTY MEDIA and MIDCAP 100.

## 1.0.0 — 2026-10-31

First public release.

- 18 skills: orchestrator, market pulse, technical analysis, multi-timeframe, RSI divergence,
  Fibonacci, position sizing, stop-loss, trailing stops, risk-reward, F&O analysis, options
  strategies, trading costs, Indian tax, market structure, broker integration, fundamental
  screening, IPO analysis.
- 5 standard-library calculators: `charges.py`, `tax.py`, `options.py`, `ta.py`, `risk.py`.
- Rates verified on 31 Oct 2026: F&O STT from 1 Apr 2026, NSE transaction charges from 1 Mar 2026,
  index lot sizes from the Jan 2026 series, the 2026 holiday calendar including the 15 Jan closure.
- Official broker MCP setup for Groww, Zerodha Kite, Dhan, Upstox, Fyers and Kotak Neo, with an
  order-confirmation protocol.
- 80 unit tests (including regression tests from an independent review), CI on Python 3.10–3.14,
  and a monthly data-freshness check.
