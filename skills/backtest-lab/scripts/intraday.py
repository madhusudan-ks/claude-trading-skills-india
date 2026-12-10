#!/usr/bin/env python3
"""Intraday backtest for NSE cash equities on 5-minute bars: long only, with the pilot's rules.

Zero dependencies (Python 3.10+ stdlib). Re-uses backtest.py (trade metrics, drawdown, Monte Carlo),
technical-analysis/ta.py (intraday indicators and data checks) and trading-costs/charges.py
(exact intraday charges per round trip).

How orders are simulated
  * Bars are stamped by START time: the 10:00 bar is known at 10:05. A strategy decides on a bar's
    CLOSE and sees only that bar and earlier ones (reading a later bar raises LookAheadError).
  * A market order fills at the NEXT bar's open. A buy-stop order works on the next bar only: it
    fills at its level when the bar trades through it, or at the open if the bar opens above it.
  * Stop and target rest in the market. A gap through the stop fills at the open. When one bar
    touches both, the stop is assumed to have filled first (also on the entry bar).
  * Nothing fills on a zero-volume bar. Every fill gives up --slippage-bps. Every round trip pays
    the exact Zerodha (or --broker) intraday charges.
  * No signal or fill before --no-entries-before (09:30) or from --no-entries-after (14:45).
    Open positions exit at the open of the first bar at or after --flat-at (15:15); if a session's
    data ends earlier, at that session's last close. Nothing is held overnight.
  * Pilot rules: risk per trade (--risk-amt, costs included) sets the share count, exposure is capped,
    a trade below --min-rr reward:risk AFTER costs is skipped, at most --max-trades-per-day entries
    and --max-positions open at once across the whole watchlist, and a trade is skipped if a full
    stop-out could breach the daily, weekly (Mon-Sun) or calendar-month loss limit (the same rule as
    trading-discipline's circuit breaker).

Sub-commands
  run         backtest a strategy on a watchlist of intraday CSVs
  strategies  list the built-in reference strategies and their parameters

Examples
  python3 intraday.py run --dir ~/.kite/data --strategy orb
  python3 intraday.py run --csv INFY-5minute.csv TCS-5minute.csv --strategy random --params seed=3
  python3 intraday.py run --dir data --strategy orb --params target_r=3 --split 60/20/20 --trades-csv t.csv
"""
from __future__ import annotations

import argparse
import bisect
import csv
import hashlib
import importlib.util
import json
import itertools
import math
import random
import re
import statistics
import sys
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
EPS = 1e-9


def _load_backtest():
    name = "_backtest_lab_backtest_for_intraday"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, HERE / "backtest.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bt = _load_backtest()
ta = bt.ta
charges = bt.charges

NOT_A_CANDIDATE = ("Reference strategy for checking the engine, not a trading candidate. "
                   "Your own setup has to beat the random baseline after costs.")
SURVIVORSHIP = ("A watchlist chosen today has survivorship bias: it leaves out stocks that were not "
                "liquid, or not listed, during the test period. Results look better than they would have.")
NOT_PROOF = "A backtest describes the past. Passing these gates is not proof of future profit."
HYPOTHESIS = ("vwap-retest is the pilot's hypothesis, not a proven edge. Tune it with `sweep` on in-sample "
              "data, check validation once, and look at out-of-sample data only at the very end.")
FATAL_ISSUES = {"not-intraday", "end-stamped", "unsorted-or-duplicate", "bad-ohlc", "off-grid"}


class IntradayError(ValueError):
    pass


class LookAheadError(RuntimeError):
    """A strategy asked for a bar after the one it is deciding on."""


def hhmm(text, what: str = "time") -> dtime:
    if isinstance(text, dtime):
        return text
    try:
        return datetime.strptime(str(text).strip(), "%H:%M").time()
    except ValueError:
        raise IntradayError(f"{what} {text!r} is not HH:MM (24-hour, IST)") from None


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
class Config:
    def __init__(self, capital: float = 25_000.0, risk_amt: float = 100.0, max_exposure: float | None = None,
                 min_rr: float | None = 2.0, max_trades_per_day: int = 2, max_positions: int = 1,
                 daily_loss: float | None = 200.0, weekly_loss: float | None = 600.0,
                 monthly_loss: float | None = 1500.0, no_entries_before="09:30", no_entries_after="14:45",
                 flat_at="15:15", slippage_bps: float = 5.0, broker: str = "zerodha", exchange: str = "NSE"):
        self.capital = float(capital)
        self.risk_amt = float(risk_amt)
        self.max_exposure = float(max_exposure) if max_exposure is not None else self.capital
        self.min_rr = None if not min_rr else float(min_rr)
        self.max_trades_per_day = int(max_trades_per_day)
        self.max_positions = int(max_positions)
        self.daily_loss = float(daily_loss) if daily_loss else None
        self.weekly_loss = float(weekly_loss) if weekly_loss else None
        self.monthly_loss = float(monthly_loss) if monthly_loss else None
        self.no_entries_before = hhmm(no_entries_before, "--no-entries-before")
        self.no_entries_after = hhmm(no_entries_after, "--no-entries-after")
        self.flat_at = hhmm(flat_at, "--flat-at")
        self.slippage_bps = float(slippage_bps)
        self.broker = broker
        self.exchange = exchange.upper()
        if self.capital <= 0 or self.risk_amt <= 0 or self.max_exposure <= 0:
            raise IntradayError("capital, risk amount and max exposure must be positive")
        if self.max_trades_per_day < 1 or self.max_positions < 1:
            raise IntradayError("max trades per day and max positions must be at least 1")
        if self.min_rr is not None and self.min_rr < 0:
            raise IntradayError("--min-rr cannot be negative")
        if any(x is not None and x < 0 for x in (self.daily_loss, self.weekly_loss, self.monthly_loss)):
            raise IntradayError("loss limits cannot be negative (0 turns a limit off)")
        if not 0 <= self.slippage_bps < 1000:
            raise IntradayError("--slippage-bps must be between 0 and 1000")
        if not (ta.SESSION_OPEN <= self.no_entries_before < self.no_entries_after <= self.flat_at <= ta.SESSION_CLOSE):
            raise IntradayError("need 09:15 <= no-entries-before < no-entries-after <= flat-at <= 15:30")
        if broker not in charges.BROKERS:
            raise IntradayError(f"unknown broker {broker!r}; known: {', '.join(charges.BROKERS)}")

    @property
    def slip(self) -> float:
        return self.slippage_bps / 1e4

    def cost(self, buy: float, sell: float, qty: int) -> float:
        return charges.calculate("intraday", buy, sell, qty, broker=self.broker,
                                 exchange=self.exchange)["total_charges"]

    def describe(self) -> dict:
        t = lambda x: x.strftime("%H:%M")
        return {"capital": self.capital, "risk_amt": self.risk_amt, "max_exposure": self.max_exposure,
                "min_rr_after_costs": self.min_rr, "max_trades_per_day": self.max_trades_per_day,
                "max_positions": self.max_positions, "daily_loss": self.daily_loss,
                "weekly_loss": self.weekly_loss, "monthly_loss": self.monthly_loss,
                "no_entries_before": t(self.no_entries_before), "no_entries_after": t(self.no_entries_after),
                "flat_at": t(self.flat_at), "slippage_bps": self.slippage_bps, "broker": self.broker,
                "exchange": self.exchange, "segment": "intraday", "side": "long only",
                "charges_as_of": charges.RATES_AS_OF}


# ---------------------------------------------------------------------------
# What a strategy sees
# ---------------------------------------------------------------------------
class View:
    """Read-only window on one symbol up to and including the bar being decided on.

    v("close") is this bar, v("close", 1) the bar before; a negative `back` raises LookAheadError.
    v.today("high") lists this session's values so far. Keys: date open high low close volume vwap
    ema9 ema20 rsi atr rvol bar_rvol pdh pdl pdc above_vwap; the last COMPLETED 15-minute bar as
    c15_close c15_ema9 c15_ema20 c15_vwap c15_end; NIFTY direction as mkt_ok mkt_close mkt_ema20
    mkt_open and the sector index as sec_ok sec_close sec_ema20 sec_open (None = unknown).
    """
    __slots__ = ("__ind", "__i", "__day0", "symbol", "interval")

    def __init__(self, ind: dict, i: int, day0: int, symbol: str, interval: int):
        self.__ind, self.__i, self.__day0 = ind, i, day0
        self.symbol, self.interval = symbol, interval

    def _col(self, key: str) -> list:
        try:
            return self.__ind[key]
        except KeyError:
            raise KeyError(f"unknown field {key!r}; known: {', '.join(self.__ind)}") from None

    def __call__(self, key: str, back: int = 0):
        if back < 0:
            raise LookAheadError(f"{self.symbol}: asked for {key!r} {-back} bar(s) after the decision bar")
        k = self.__i - back
        return self._col(key)[k] if k >= 0 else None

    def today(self, key: str) -> list:
        return list(self._col(key)[self.__day0:self.__i + 1])

    def last(self, key: str, n: int) -> list:
        if n < 0:
            raise LookAheadError("last() needs n >= 0")
        return list(self._col(key)[max(0, self.__i - n + 1):self.__i + 1])

    @property
    def ts(self) -> datetime:
        return self.__ind["date"][self.__i]

    @property
    def closes_at(self) -> datetime:
        return self.ts + timedelta(minutes=self.interval)

    @property
    def bars_today(self) -> int:
        return self.__i - self.__day0 + 1


class Context:
    def __init__(self, engine):
        self._e = engine

    def entries_today(self, symbol: str | None = None) -> int:
        return self._e.entries_on(self._e.today, symbol)

    def has_market(self) -> bool:
        return self._e.has_market

    def has_sector(self, symbol: str) -> bool:
        return symbol in self._e.sector_syms


# ---------------------------------------------------------------------------
# Reference strategies (NOT candidates)
# ---------------------------------------------------------------------------
class Strategy:
    name = "base"
    DEFAULTS: dict = {}
    HELP: dict = {}
    summary = ""
    candidate = False

    def __init__(self, params: dict | None = None):
        p = dict(self.DEFAULTS)
        for k, v in (params or {}).items():
            if k not in self.DEFAULTS:
                raise IntradayError(f"{self.name}: unknown parameter {k!r}; known: {', '.join(self.DEFAULTS)}")
            try:
                x = float(v)
            except (TypeError, ValueError):
                raise IntradayError(f"{self.name}: {k}={v!r} is not a number") from None
            if isinstance(self.DEFAULTS[k], int):
                if not x.is_integer():
                    raise IntradayError(f"{self.name}: {k} takes whole numbers; got {v!r}")
                x = int(x)
            p[k] = x
        self.p = p
        self.check()

    def check(self) -> None:
        pass

    def reset(self, interval: int) -> None:
        self.interval = interval

    def observe(self, symbol: str, v: View, ctx: Context) -> None:
        """Called on EVERY bar close of every symbol (also outside the entry window), before on_bar."""

    def on_bar(self, symbol: str, v: View, ctx: Context):
        """Return None or {"kind": "market"|"stop", "level": (stop orders), "stop", "target",
        "score" (higher ranks first), "setup", "info" (dict, kept with the trade)}. Add
        "blocked": reason to log a valid setup that a filter rejected."""
        return None

    def state(self, symbol: str) -> dict:
        return {}

    def manage(self, symbol: str, v: View, pos: dict):
        """Optional, on each bar close while in a trade: None, {"exit": True} (sell at the next open)
        or {"stop": price} (the stop can only be raised)."""
        return None


class OpeningRangeBreakout(Strategy):
    name = "orb"
    summary = ("Buy-stop at the opening-range high (09:15 + range_min), stop at the range low, target "
               "target_r x range. First break only, one try per stock per day.")
    DEFAULTS = {"range_min": 15, "target_r": 3.0}
    HELP = {"range_min": "opening-range length in minutes from 09:15",
            "target_r": "target as a multiple of the range (3 leaves about 2:1 after costs)"}

    def check(self):
        if self.p["range_min"] <= 0 or self.p["target_r"] <= 0:
            raise IntradayError("orb: range_min and target_r must be positive")

    def reset(self, interval):
        super().reset(interval)
        if self.p["range_min"] % interval:
            raise IntradayError(f"orb: range_min={self.p['range_min']} is not a multiple of the "
                                f"{interval}-minute bars")
        m = 9 * 60 + 15 + self.p["range_min"]
        self.range_end = dtime(m // 60, m % 60)
        self.range_bars = self.p["range_min"] // interval

    def on_bar(self, symbol, v, ctx):
        if ctx.entries_today(symbol) or v.closes_at.time() < self.range_end:
            return None
        times, hi, lo = v.today("date"), v.today("high"), v.today("low")
        inside = [k for k, t in enumerate(times) if t.time() < self.range_end]
        if len(inside) != self.range_bars:
            return None                                   # range incomplete in the data
        orh, orl = max(hi[k] for k in inside), min(lo[k] for k in inside)
        if orh <= orl or any(hi[k] > orh for k in range(len(times)) if k not in inside):
            return None                                   # flat range, or the first break has passed
        if v("close") >= orh:
            return None
        return {"kind": "stop", "level": orh, "stop": orl, "target": orh + self.p["target_r"] * (orh - orl),
                "score": v("rvol") or 0.0, "setup": "orb"}


class RandomEntry(Strategy):
    name = "random"
    summary = ("Market buy on a random bar (probability prob per eligible bar), stop atr_mult x ATR "
               "below, target target_r x risk. The baseline a real setup must beat.")
    DEFAULTS = {"prob": 0.03, "atr_mult": 2.0, "target_r": 3.0, "seed": 1}
    HELP = {"prob": "chance of a signal on each eligible bar", "atr_mult": "stop distance in 5-minute ATRs (1 ATR is too tight to clear 2:1 after costs)",
            "target_r": "target as a multiple of the stop distance", "seed": "random seed (same seed, same trades)"}

    def check(self):
        if not 0 < self.p["prob"] <= 1 or self.p["atr_mult"] <= 0 or self.p["target_r"] <= 0:
            raise IntradayError("random: need 0 < prob <= 1, atr_mult > 0 and target_r > 0")

    def reset(self, interval):
        super().reset(interval)
        self.rng = random.Random(int(self.p["seed"]))

    def on_bar(self, symbol, v, ctx):
        x, score = self.rng.random(), self.rng.random()   # two draws every call: data never shifts the stream
        a, c = v("atr"), v("close")
        if x >= self.p["prob"] or not a or ctx.entries_today(symbol):
            return None
        stop = c - self.p["atr_mult"] * a
        return {"kind": "market", "stop": stop, "target": c + self.p["target_r"] * (c - stop),
                "score": score, "setup": "random"}


def swing_high_at(highs: list, j: int, k: int) -> bool:
    """Bar j is a swing high when its high beats the k bars on each side (known only k bars later)."""
    if j - k < 0 or j + k >= len(highs):
        return False
    h = highs[j]
    return all(h > highs[x] for x in range(j - k, j)) and all(h > highs[x] for x in range(j + 1, j + k + 1))


class VwapRetest(Strategy):
    name = "vwap-retest"
    candidate = True
    summary = ("The pilot hypothesis, untested: a 5-minute close above resistance (previous-day high, "
               "opening-range high or the latest intraday swing high) above VWAP, 9 EMA > 20 EMA, RVOL >= "
               "rvol_min; a retest of the level within retest_bars; a green confirmation candle closing in "
               "its upper half above the level and VWAP. Buy-stop above that candle, stop under the retest "
               "low, target target_r x risk. Filters: last completed 15-minute bar 9 > 20 EMA, NIFTY and "
               "sector index above their 15-minute EMA 20 and the day's open.")
    DEFAULTS = {"rvol_min": 1.5, "break_atr": 0.1, "retest_bars": 6, "retest_tol_atr": 0.25, "fail_atr": 0.5,
                "stop_atr": 0.1, "target_r": 3.0, "swing_k": 2, "or_min": 15, "use_pdh": 1, "use_orh": 1,
                "use_swing": 1, "ctx15": 1, "market": 1, "sector": 1, "vwap_exit": 0, "be_at_r": 0.0}
    HELP = {"rvol_min": "minimum time-of-day relative volume on the breakout bar",
            "break_atr": "the breakout close must clear the level by this many ATRs (a wick is not a break)",
            "retest_bars": "bars allowed for the retest, and then for the confirmation",
            "retest_tol_atr": "a retest dips to within this many ATRs of the level",
            "fail_atr": "a close this many ATRs below the level cancels the setup",
            "stop_atr": "stop this many ATRs under the retest low",
            "target_r": "target as a multiple of the risk (3 leaves about 2:1 after costs)",
            "swing_k": "bars each side that define an intraday swing high",
            "or_min": "opening range in minutes; no breakout counts before it ends",
            "use_pdh": "1 = previous-day high is a level", "use_orh": "1 = opening-range high is a level",
            "use_swing": "1 = latest intraday swing high is a level",
            "ctx15": "1 = last completed 15-minute bar must have 9 EMA > 20 EMA",
            "market": "1 = NIFTY must be up (needs --market-csv)", "sector": "1 = sector index must be up",
            "vwap_exit": "1 = exit at the next open after a close below VWAP",
            "be_at_r": "move the stop to entry once price reaches this many R (0 = off)"}

    def check(self):
        p = self.p
        if p["rvol_min"] < 0 or p["break_atr"] < 0 or p["retest_tol_atr"] < 0 or p["fail_atr"] <= 0 \
                or p["stop_atr"] < 0 or p["target_r"] <= 0 or p["retest_bars"] < 1 or p["swing_k"] < 1 \
                or p["or_min"] < 0 or p["be_at_r"] < 0:
            raise IntradayError("vwap-retest: a parameter is out of range")
        if not (p["use_pdh"] or p["use_orh"] or p["use_swing"]):
            raise IntradayError("vwap-retest: turn on at least one level type")

    def reset(self, interval):
        super().reset(interval)
        if self.p["or_min"] % interval:
            raise IntradayError(f"vwap-retest: or_min={self.p['or_min']} is not a multiple of {interval} minutes")
        m = 9 * 60 + 15 + self.p["or_min"]
        self.or_end, self.or_bars = dtime(m // 60, m % 60), self.p["or_min"] // interval
        self.st = {}

    @staticmethod
    def _day(d):
        return {"day": d, "orh": None, "orl": None, "or_n": 0, "swing": None, "highs": [], "used": set(),
                "phase": "watch", "kind": None, "level": None, "break_ts": None, "break_rvol": None,
                "since": 0, "retest_ts": None, "retest_low": None, "ready": None, "last_close": None,
                "last": None}

    def _drop(self, s, why):
        s["used"].add((s["kind"], round(s["level"], 6)))
        s["last"] = f"{why}: {s['kind']} {s['level']:.2f}"
        s.update(phase="watch", kind=None, level=None, break_ts=None, retest_ts=None, retest_low=None, since=0)

    def levels(self, s, v) -> list:
        out = []
        if self.p["use_pdh"] and v("pdh") is not None:
            out.append(("pdh", v("pdh")))
        if self.p["use_orh"] and s["orh"] is not None and s["or_n"] == self.or_bars:
            out.append(("orh", s["orh"]))
        if self.p["use_swing"] and s["swing"] is not None:
            out.append(("swing", s["swing"]))
        return [(k, lv) for k, lv in out if (k, round(lv, 6)) not in s["used"]]

    def observe(self, sym, v, ctx):
        s = self.st.get(sym)
        if s is None or s["day"] != v.ts.date():
            s = self.st[sym] = self._day(v.ts.date())
        p = self.p
        o, h, l, c = v("open"), v("high"), v("low"), v("close")
        atr, vw, t = v("atr"), v("vwap"), v.ts.time()
        prev = s["last_close"] if s["last_close"] is not None else v("close", 1)
        s["last_close"], s["ready"] = c, None
        s["highs"].append(h)
        if t < self.or_end:
            s["orh"] = h if s["orh"] is None else max(s["orh"], h)
            s["orl"] = l if s["orl"] is None else min(s["orl"], l)
            s["or_n"] += 1
        k = int(p["swing_k"])
        j = len(s["highs"]) - 1 - k
        if swing_high_at(s["highs"], j, k):
            s["swing"] = s["highs"][j]
        if ctx.entries_today(sym):
            s["phase"] = "done"
        if s["phase"] == "done" or atr is None or vw is None:
            return
        if s["phase"] == "watch":
            if t < self.or_end or prev is None:
                return
            crossed = [(lv, kd) for kd, lv in self.levels(s, v)
                       if prev <= lv + p["break_atr"] * atr and c > lv + p["break_atr"] * atr]
            if not crossed:
                return
            lv, kd = max(crossed)
            s.update(kind=kd, level=lv)
            rv = v("rvol")
            e9, e20 = v("ema9"), v("ema20")
            if c <= vw:
                return self._drop(s, "broke below VWAP")
            if e9 is None or e20 is None or e9 <= e20:
                return self._drop(s, "broke without 9 > 20 EMA")
            if rv is None or rv < p["rvol_min"]:
                return self._drop(s, f"broke on RVOL {'n/a' if rv is None else f'{rv:.2f}'}")
            s.update(phase="broken", break_ts=v.ts, break_rvol=rv, since=0, last=None)
            return
        L = s["level"]
        if c < L - p["fail_atr"] * atr:
            return self._drop(s, "failed (closed back under the level)")
        if s["phase"] == "broken":
            s["since"] += 1
            if l <= L + p["retest_tol_atr"] * atr and c >= L - p["retest_tol_atr"] * atr:
                s.update(phase="retested", retest_ts=v.ts, retest_low=l, since=0)
            elif s["since"] >= p["retest_bars"]:
                return self._drop(s, "no retest in time")
            else:
                return
        else:
            s["since"] += 1
            s["retest_low"] = min(s["retest_low"], l)
            if s["since"] > p["retest_bars"]:
                return self._drop(s, "no confirmation in time")
        if c > o and c >= (h + l) / 2 and c > L and c > vw:
            stop = s["retest_low"] - p["stop_atr"] * atr
            if h > stop:
                s["ready"] = {"entry": h, "stop": stop, "confirm_ts": v.ts}

    def filters(self, sym, v, ctx):
        if self.p["ctx15"]:
            e9, e20 = v("c15_ema9"), v("c15_ema20")
            if e9 is None or e20 is None:
                return "15m-context", "15-minute EMAs not warmed up"
            if e9 <= e20:
                return "15m-context", f"15-minute 9 EMA {e9:.2f} <= 20 EMA {e20:.2f}"
        if self.p["market"] and ctx.has_market() and v("mkt_ok") is not True:
            return "market", "NIFTY not up" if v("mkt_ok") is False else "NIFTY direction unknown at this time"
        if self.p["sector"] and ctx.has_sector(sym) and v("sec_ok") is not True:
            return "sector", "sector index not up" if v("sec_ok") is False else "sector direction unknown"
        return None

    def on_bar(self, sym, v, ctx):
        s = self.st.get(sym)
        r = s and s["ready"]
        if not r or s["phase"] == "done" or ctx.entries_today(sym):
            return None
        risk = r["entry"] - r["stop"]
        sig = {"kind": "stop", "level": r["entry"], "stop": r["stop"], "target": r["entry"] + self.p["target_r"] * risk,
               "score": s["break_rvol"] or 0.0, "setup": f"vwap-retest:{s['kind']}",
               "info": {"level": f"{s['kind']} {s['level']:.2f}", "breakout": f"{s['break_ts']:%H:%M}",
                        "retest": f"{s['retest_ts']:%H:%M}", "retest_low": f"{s['retest_low']:.2f}",
                        "confirm": f"{r['confirm_ts']:%H:%M}", "break_rvol": f"{s['break_rvol']:.2f}"}}
        blocked = self.filters(sym, v, ctx)
        if blocked:
            sig["blocked"], sig["blocked_detail"] = blocked
        return sig

    def manage(self, sym, v, pos):
        if self.p["vwap_exit"] and v("vwap") is not None and v("close") < v("vwap"):
            return {"exit": True}
        if self.p["be_at_r"] > 0:
            r = pos["entry"] - pos["initial_stop"]
            if r > 0 and v("high") >= pos["entry"] + self.p["be_at_r"] * r:
                return {"stop": pos["entry"]}
        return None

    def state(self, sym):
        s = self.st.get(sym)
        if not s:
            return {"phase": "no-data"}
        out = {k: s[k] for k in ("phase", "kind", "level", "break_ts", "retest_ts", "retest_low", "orh", "orl",
                                 "swing", "since", "last")}
        out["ready"] = s["ready"]
        out["retest_bars"] = int(self.p["retest_bars"])
        return out


STRATEGIES = {s.name: s for s in (VwapRetest, OpeningRangeBreakout, RandomEntry)}


def strategy_version(strategy: Strategy) -> str:
    """Name plus a short fingerprint of the parameters: results of different variants never mix."""
    blob = json.dumps({k: float(v) for k, v in sorted(strategy.p.items())}, sort_keys=True)
    return f"{strategy.name}@{hashlib.sha1(blob.encode()).hexdigest()[:8]}"


def make_strategy(name: str, items=None) -> Strategy:
    if name not in STRATEGIES:
        raise IntradayError(f"unknown strategy {name!r}; known: {', '.join(STRATEGIES)}")
    if isinstance(items, dict):
        return STRATEGIES[name](items)
    params = {}
    for it in items or []:
        if "=" not in it:
            raise IntradayError(f"--params needs key=value, got {it!r}")
        k, v = it.split("=", 1)
        params[k.strip()] = v.strip()
    return STRATEGIES[name](params)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------
_SUFFIX = re.compile(r"-(\d*minute|day)$", re.I)


def symbol_from_path(path) -> str:
    return _SUFFIX.sub("", Path(path).stem).upper()


def prepare(rows: list, name: str) -> tuple[list, list]:
    """Check one symbol's bars. Refuses data the engine cannot trust; returns (rows, notes)."""
    if not rows:
        raise IntradayError(f"{name}: no bars")
    last = rows[-1]["date"]
    check = ta.check_intraday(rows, now=datetime.combine(last.date() + timedelta(days=1), dtime(20, 0)))
    fatal = [i for i in check["issues"] if i["kind"] in FATAL_ISSUES]
    if fatal:
        raise IntradayError(f"{name}: " + " ".join(f"[{i['kind']}] {i['detail']}" for i in fatal))
    notes = []
    for i in check["issues"]:
        if i["kind"] == "outside-session":
            rows = [r for r in rows if ta._OPEN_M <= ta._minute(r["date"]) < ta._CLOSE_M]
            notes.append(f"{name}: {i['detail']} Those bars were dropped.")
        else:
            notes.append(f"{name}: [{i['kind']}] {i['detail']}")
    return rows, notes


def load_inputs(csvs=None, folder=None, symbols=None) -> tuple[dict, list]:
    paths = [Path(p).expanduser() for p in csvs or []]
    explicit = set(paths)
    if folder:
        d = Path(folder).expanduser()
        if not d.is_dir():
            raise IntradayError(f"folder not found: {d}")
        paths += sorted(p for p in d.glob("*.csv") if not p.name.lower().startswith("instruments"))
    if not paths:
        raise IntradayError("give --csv files or a --dir of intraday CSVs")
    want = {s.upper() for s in symbols} if symbols else None
    data, notes = {}, []
    for p in paths:
        sym = symbol_from_path(p)
        if want and sym not in want:
            continue
        if want is None and " " in sym and p not in explicit:
            continue                       # an index file such as "NIFTY 50-5minute.csv", not a stock
        if not p.is_file():
            raise IntradayError(f"file not found: {p}")
        if sym in data:
            raise IntradayError(f"two files for {sym}: keep one interval per symbol")
        try:
            rows = ta.load_csv(str(p))
        except ValueError as e:
            if p in explicit or want:
                raise IntradayError(f"{p.name}: {e}") from None
            notes.append(f"Skipped {p.name}: not a bar file.")
            continue
        data[sym], n = prepare(rows, sym)
        notes += n
    if not data:
        raise IntradayError("no files matched" + (f" --symbols {' '.join(sorted(want))}" if want else ""))
    if want and want - set(data):
        notes.append(f"No file for: {', '.join(sorted(want - set(data)))}.")
    return data, notes


def load_index(path, name: str | None = None) -> tuple[list, list]:
    """An index (NIFTY 50, a sector index): intraday bars, no volume needed."""
    path = Path(path).expanduser()
    name = name or symbol_from_path(path)
    if not path.is_file():
        raise IntradayError(f"index file not found: {path}")
    try:
        rows = ta.load_csv(str(path))
    except ValueError as e:
        raise IntradayError(f"{path.name}: {e}") from None
    rows, notes = prepare(rows, name)
    return rows, [n for n in notes if "[zero-volume]" not in n]


def load_watchlist(path) -> list:
    """CSV with a symbol column and optional sector (index name, e.g. NIFTY IT) and note columns."""
    path = Path(path).expanduser()
    if not path.is_file():
        raise IntradayError(f"watchlist not found: {path}")
    out, seen = [], set()
    with open(path, newline="", encoding="utf-8-sig") as fh:
        rd = csv.DictReader(fh)
        cols = {c.strip().lower(): c for c in rd.fieldnames or [] if c}
        if "symbol" not in cols:
            raise IntradayError(f"{path.name}: needs a 'symbol' column")
        for r in rd:
            sym = (r.get(cols["symbol"]) or "").strip().upper()
            if not sym or sym.startswith("#") or sym in seen:
                continue
            seen.add(sym)
            out.append({"symbol": sym, "sector": (r.get(cols.get("sector", ""), "") or "").strip().upper() or None,
                        "note": (r.get(cols.get("note", ""), "") or "").strip()})
    if not out:
        raise IntradayError(f"{path.name}: no symbols")
    return out


def find_index_file(folder, name: str):
    folder = Path(folder).expanduser()
    if not folder.is_dir():
        return None
    want = {f"{name}-5minute.csv".lower(), f"{name}.csv".lower()}
    return next((p for p in sorted(folder.iterdir()) if p.name.lower() in want), None)


def load_context(symbols, watchlist=None, market_csv=None, sector_dir=None, folder=None) -> tuple:
    """(market rows or None, {symbol: sector rows}, notes). Looks for 'NIFTY 50-5minute.csv' in the
    data folder when --market-csv is not given."""
    notes, market = [], None
    if not market_csv and folder:
        found = find_index_file(folder, "NIFTY 50")
        if found:
            market_csv = found
            notes.append(f"NIFTY filter uses {found.name} from the data folder.")
    if market_csv:
        market, n = load_index(market_csv, "NIFTY 50")
        notes += n
    sectors, cache, missing = {}, {}, []
    sector_of = {w["symbol"]: w["sector"] for w in watchlist or [] if w["sector"]}
    sdir = sector_dir or folder
    for sym in symbols:
        sec = sector_of.get(sym)
        if not sec:
            continue
        if sec not in cache:
            f = find_index_file(sdir, sec) if sdir else None
            cache[sec] = load_index(f, sec)[0] if f else None
            if not f:
                missing.append(sec)
        if cache[sec] is not None:
            sectors[sym] = cache[sec]
    if missing:
        notes.append(f"Sector index file not found (sector NOT checked): {', '.join(sorted(set(missing)))}.")
    return market, sectors, notes


# ---------------------------------------------------------------------------
# 15-minute and index context, aligned so a 5-minute bar sees only completed 15-minute bars
# ---------------------------------------------------------------------------
def _bar_end(start: datetime, minutes: int) -> datetime:
    return min(start + timedelta(minutes=minutes), datetime.combine(start.date(), ta.SESSION_CLOSE))


def context15(rows: list, iv: int, minutes: int = 15) -> dict:
    """For each bar: the last 15-minute bar that had CLOSED by this bar's close."""
    n = len(rows)
    out = {k: [None] * n for k in ("c15_close", "c15_ema9", "c15_ema20", "c15_vwap", "c15_end")}
    if minutes % iv:
        raise IntradayError(f"{minutes}-minute context cannot be built from {iv}-minute bars")
    b = ta.resample_intraday(rows, minutes, interval=iv)
    closes = [x["close"] for x in b]
    e9, e20, vw = ta.ema(closes, 9), ta.ema(closes, 20), ta.session_vwap(b)
    ends = [_bar_end(x["date"], minutes) for x in b]
    k = -1
    for i, r in enumerate(rows):
        t = r["date"] + timedelta(minutes=iv)
        while k + 1 < len(b) and ends[k + 1] <= t:
            k += 1
        if k >= 0:
            out["c15_close"][i], out["c15_ema9"][i], out["c15_ema20"][i] = closes[k], e9[k], e20[k]
            out["c15_vwap"][i], out["c15_end"][i] = vw[k], ends[k]
    return out


def index_context(rows: list, iv: int, minutes: int = 15) -> dict:
    b = ta.resample_intraday(rows, minutes, interval=iv)
    closes = [x["close"] for x in b]
    day_open: dict = {}
    for r in rows:
        day_open.setdefault(r["date"].date(), r["open"])
    return {"ends": [_bar_end(x["date"], minutes) for x in b], "close": closes,
            "ema20": ta.ema(closes, 20), "open": day_open}


def align_index(dates: list, iv: int, ic: dict | None, prefix: str) -> dict:
    """Index direction known at each bar's close: last completed 15-minute close above its EMA 20 and
    above the day's open. None when there is no completed bar today or the index data has a gap."""
    n = len(dates)
    out = {f"{prefix}_{k}": [None] * n for k in ("ok", "close", "ema20", "open")}
    if ic is None:
        return out
    for i, d in enumerate(dates):
        t = d + timedelta(minutes=iv)
        k = bisect.bisect_right(ic["ends"], t) - 1
        if k < 0 or ic["ends"][k].date() != t.date() or t - ic["ends"][k] > timedelta(minutes=30):
            continue
        c, e, op = ic["close"][k], ic["ema20"][k], ic["open"].get(t.date())
        out[f"{prefix}_close"][i], out[f"{prefix}_ema20"][i], out[f"{prefix}_open"][i] = c, e, op
        if e is not None and op is not None:
            out[f"{prefix}_ok"][i] = c > e and c > op
    return out


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------
class Engine:
    def __init__(self, data: dict, strategy: Strategy, cfg: Config, start: date | None = None,
                 end: date | None = None, market: list | None = None, sectors: dict | None = None):
        if not data:
            raise IntradayError("no data")
        self.cfg, self.strategy = cfg, strategy
        self.syms = sorted(data)
        self.rows = data
        ivs = {s: ta.bar_interval(data[s]) for s in self.syms}
        if any(v is None for v in ivs.values()):
            raise IntradayError("daily bars given: " + ", ".join(s for s, v in ivs.items() if v is None))
        if len(set(ivs.values())) > 1:
            raise IntradayError("all symbols need the same bar interval: "
                                + ", ".join(f"{s}={v}m" for s, v in ivs.items()))
        self.iv = next(iter(ivs.values()))
        self.start, self.end = start, end
        self.ind = {s: ta.compute_intraday(data[s]) for s in self.syms}
        self.has_market = bool(market)
        mctx = index_context(market, self.iv) if market else None
        sectors = sectors or {}
        self.sector_syms = {s for s in self.syms if sectors.get(s)}
        sec_cache: dict = {}
        for s in self.syms:
            ind = self.ind[s]
            ind.update(context15(data[s], self.iv))
            ind.update(align_index(ind["date"], self.iv, mctx, "mkt"))
            srows = sectors.get(s)
            if srows and id(srows) not in sec_cache:
                sec_cache[id(srows)] = index_context(srows, self.iv)
            ind.update(align_index(ind["date"], self.iv, sec_cache.get(id(srows)) if srows else None, "sec"))
        self.day0 = {}
        for s in self.syms:
            starts, first = [], 0
            dates = self.ind[s]["date"]
            for i, d in enumerate(dates):
                if i and d.date() != dates[i - 1].date():
                    first = i
                starts.append(first)
            self.day0[s] = starts
        self.where = {s: {d: i for i, d in enumerate(self.ind[s]["date"])} for s in self.syms}
        self.ctx = Context(self)
        self.today = None
        self._books()

    def _books(self) -> None:
        self.equity = self.cfg.capital
        self.pos, self.pending, self.entries = {}, {}, {}
        self.realised = {"daily-loss": {}, "weekly-loss": {}, "monthly-loss": {}}
        self.trades, self.skipped, self._skip_keys = [], [], set()
        self.events = {"filled": 0, "not-triggered": 0, "no-volume": 0, "missing-bar": 0, "gapped-through-stop": 0}
        self.sessions = set()

    def in_window(self, ts: datetime) -> bool:
        """Can an order decided on the close of the bar starting at ts work on the next bar?"""
        nxt, cfg = ts + timedelta(minutes=self.iv), self.cfg
        return (self.active(ts.date()) and nxt.date() == ts.date()
                and cfg.no_entries_before <= nxt.time() < cfg.no_entries_after and nxt.time() < cfg.flat_at)

    # ---- bookkeeping
    def entries_on(self, d: date, symbol: str | None = None) -> int:
        n = self.entries.get(d, {})
        return n.get(symbol, 0) if symbol else sum(n.values())

    def active(self, d: date) -> bool:
        return (self.start is None or d >= self.start) and (self.end is None or d <= self.end)

    def skip(self, sym: str, ts: datetime, reason: str, detail: str = "") -> None:
        key = (sym, ts.date(), reason)
        if key not in self._skip_keys:
            self._skip_keys.add(key)
            self.skipped.append({"date": ts.date(), "time": (ts + timedelta(minutes=self.iv)).strftime("%H:%M"),
                                 "symbol": sym, "reason": reason, "detail": detail})

    def committed(self) -> tuple[float, float]:
        risk = sum(p["risk_inr"] for p in self.pos.values()) + sum(o["risk_inr"] for o in self.pending.values())
        expo = sum(p["entry"] * p["qty"] for p in self.pos.values()) + \
            sum(o["est_entry"] * o["qty"] for o in self.pending.values())
        return risk, expo

    def size(self, entry_ref: float, stop: float, target: float, room: float) -> dict:
        """Share count for the risk budget, costs included, plus reward:risk after costs."""
        s, cfg = self.cfg.slip, self.cfg
        eb, ss, ts = entry_ref * (1 + s), stop * (1 - s), target * (1 - s)
        per = eb - ss
        if per <= 0 or ts <= eb:
            return {"qty": 0, "reason": "bad-levels"}
        q = min(math.floor(cfg.risk_amt / per), math.floor(max(0.0, room) / eb))
        if q > 0:
            c1 = cfg.cost(eb, ss, q) / q
            q = min(q, math.floor(cfg.risk_amt / (per + c1)))
            while q > 0 and q * per + cfg.cost(eb, ss, q) > cfg.risk_amt + EPS:
                q -= 1
        if q <= 0:
            return {"qty": 0, "reason": "size-zero"}
        loss = q * per + cfg.cost(eb, ss, q)
        rr = ((ts - eb) * q - cfg.cost(eb, ts, q)) / loss
        return {"qty": q, "est_entry": eb, "risk_inr": loss, "rr": rr}

    def limit_breach(self, d: date, new_risk: float) -> str | None:
        open_risk, _ = self.committed()
        for name, limit, key in (("daily-loss", self.cfg.daily_loss, d),
                                 ("weekly-loss", self.cfg.weekly_loss, week_start(d)),
                                 ("monthly-loss", self.cfg.monthly_loss, d.replace(day=1))):
            if limit is None:
                continue
            used = max(0.0, -self.realised[name].get(key, 0.0))
            if new_risk > limit - used - open_risk + EPS:
                return name
        return None

    # ---- fills
    def open_position(self, sym: str, i: int, raw: float, o: dict) -> None:
        cfg = self.cfg
        fill = raw * (1 + cfg.slip)
        stop_fill = o["stop"] * (1 - cfg.slip)
        risk = (fill - stop_fill) * o["qty"] + cfg.cost(fill, stop_fill, o["qty"])
        ts = self.ind[sym]["date"][i]
        self.entries.setdefault(ts.date(), {})
        self.entries[ts.date()][sym] = self.entries[ts.date()].get(sym, 0) + 1
        self.pos[sym] = {"symbol": sym, "i": i, "ts": ts, "entry": fill, "entry_ref": raw, "qty": o["qty"],
                         "stop": o["stop"], "initial_stop": o["stop"], "target": o["target"], "risk_inr": risk,
                         "kind": o["kind"], "setup": o["setup"], "rr_planned": o["rr"],
                         "equity_before": self.equity, "signal": o["signal"], "info": o.get("info") or {},
                         "exit_next": False}

    def close_position(self, sym: str, i: int, raw: float, reason: str) -> None:
        cfg, p = self.cfg, self.pos.pop(sym)
        px = raw * (1 - cfg.slip)
        total = cfg.cost(p["entry"], px, p["qty"])
        gross = (px - p["entry"]) * p["qty"]
        net = gross - total
        ts = self.ind[sym]["date"][i]
        d = ts.date()
        self.equity += net
        for name, key in (("daily-loss", d), ("weekly-loss", week_start(d)), ("monthly-loss", d.replace(day=1))):
            self.realised[name][key] = self.realised[name].get(key, 0.0) + net
        self.trades.append({
            "n": len(self.trades) + 1, "symbol": sym, "side": "long", "setup": p["setup"], "order": p["kind"],
            "entry_ts": p["ts"], "exit_ts": ts, "entry_price": p["entry"], "entry_ref": p["entry_ref"],
            "exit_price": px, "exit_ref": raw, "exit_reason": reason, "qty": p["qty"],
            "stop": p["initial_stop"], "final_stop": p["stop"], "target": p["target"],
            "bars_held": i - p["i"] + 1, "gross_pnl": gross, "charges": total,
            "slippage": p["qty"] * (abs(p["entry"] - p["entry_ref"]) + abs(px - raw)),
            "net_pnl": net, "risk_inr": p["risk_inr"], "r_multiple": net / p["risk_inr"] if p["risk_inr"] > 0 else None,
            "rr_planned": p["rr_planned"], "equity_before": p["equity_before"],
            "return_pct": net / p["equity_before"] * 100 if p["equity_before"] > 0 else None,
            "outcome": bt.outcome(net), "signal": p["signal"], "info": p["info"],
        })

    def last_of_session(self, sym: str, i: int) -> bool:
        dates = self.ind[sym]["date"]
        return i + 1 >= len(dates) or dates[i + 1].date() != dates[i].date()

    def intrabar_exit(self, sym: str, i: int) -> bool:
        p, ind = self.pos[sym], self.ind[sym]
        if ind["low"][i] <= p["stop"]:
            self.close_position(sym, i, p["stop"], "stop")
            return True
        if ind["high"][i] >= p["target"]:
            self.close_position(sym, i, p["target"], "target")
            return True
        return False

    def manage_bar(self, sym: str, i: int) -> None:
        p, ind = self.pos[sym], self.ind[sym]
        o, v, t = ind["open"][i], ind["volume"][i], ind["date"][i].time()
        if v > 0:
            if t >= self.cfg.flat_at:
                self.close_position(sym, i, o, "flat-time")
            elif p["exit_next"]:
                self.close_position(sym, i, o, "signal")
            elif o <= p["stop"]:
                self.close_position(sym, i, o, "stop-gap")
            elif o >= p["target"]:
                self.close_position(sym, i, o, "target")
            else:
                self.intrabar_exit(sym, i)
        if sym in self.pos and self.last_of_session(sym, i):
            self.close_position(sym, i, ind["close"][i], "data-end")

    def try_fill(self, sym: str, i: int, o: dict) -> None:
        ind = self.ind[sym]
        if ind["date"][i] != o["due"]:
            self.events["missing-bar"] += 1
            return
        op, hi, vol = ind["open"][i], ind["high"][i], ind["volume"][i]
        if vol <= 0:
            self.events["no-volume"] += 1
            return
        if o["kind"] == "market":
            raw = op
        elif op >= o["level"]:
            raw = op
        elif hi >= o["level"]:
            raw = o["level"]
        else:
            self.events["not-triggered"] += 1
            return
        if raw <= o["stop"]:
            self.events["gapped-through-stop"] += 1
            return
        self.open_position(sym, i, raw, o)
        self.events["filled"] += 1
        if not self.intrabar_exit(sym, i) and self.last_of_session(sym, i):
            self.close_position(sym, i, ind["close"][i], "data-end")

    # ---- main loop
    def run(self) -> dict:
        iv = self.iv
        self.strategy.reset(iv)
        self._books()
        timeline = sorted({d for s in self.syms for d in self.ind[s]["date"]})
        step = timedelta(minutes=iv)
        for ts in timeline:
            self.today = ts.date()
            here = [(s, self.where[s][ts]) for s in self.syms if ts in self.where[s]]
            if self.active(self.today):
                self.sessions.add(self.today)
            for s in [s for s, o in self.pending.items() if o["due"] < ts]:
                del self.pending[s]                   # its bar never came (gap or early end of data)
                self.events["missing-bar"] += 1
            # A) fills and exits during this bar
            for s, i in here:
                if s in self.pending:
                    self.try_fill(s, i, self.pending.pop(s))
                elif s in self.pos:
                    self.manage_bar(s, i)
            # B) decisions on this bar's close
            nxt = ts + step
            window = self.in_window(ts)
            signals = []
            for s, i in here:
                v = View(self.ind[s], i, self.day0[s][i], s, iv)
                self.strategy.observe(s, v, self.ctx)
                if s in self.pos:
                    self.apply_manage(s, v)
                    continue
                if not window or s in self.pending:
                    continue
                sig = self.strategy.on_bar(s, v, self.ctx)
                if sig and sig.get("blocked"):
                    self.skip(s, ts, sig["blocked"], sig.get("blocked_detail", ""))
                elif sig:
                    signals.append((s, i, v, sig))
            signals.sort(key=lambda x: (-(x[3].get("score") or 0.0), x[0]))
            for s, i, v, sig in signals:
                self.consider(s, i, v, sig, nxt)
        return self.result()

    def apply_manage(self, sym: str, v: View) -> None:
        p = self.pos[sym]
        out = self.strategy.manage(sym, v, dict(p))
        if not out:
            return
        if out.get("exit"):
            p["exit_next"] = True
        if out.get("stop") is not None and out["stop"] > p["stop"]:
            p["stop"] = min(float(out["stop"]), v("close"))

    def consider(self, s: str, i: int, v: View, sig: dict, due: datetime) -> None:
        cfg, ts = self.cfg, v.ts
        kind = sig.get("kind", "market")
        if kind not in ("market", "stop") or sig.get("stop") is None or sig.get("target") is None:
            raise IntradayError(f"{self.strategy.name}: a signal needs kind market|stop, stop and target; got {sig}")
        if kind == "stop" and sig.get("level") is None:
            raise IntradayError(f"{self.strategy.name}: a stop order needs a level")
        if self.entries_on(self.today) + len(self.pending) >= cfg.max_trades_per_day:
            return self.skip(s, ts, "trades-per-day", f"{cfg.max_trades_per_day} entries already today")
        if len(self.pos) + len(self.pending) >= cfg.max_positions:
            return self.skip(s, ts, "position-open", "position limit reached")
        ref = sig["level"] if kind == "stop" else v("close")
        open_risk, expo = self.committed()
        plan = self.size(ref, sig["stop"], sig["target"], cfg.max_exposure - expo)
        if not plan["qty"]:
            return self.skip(s, ts, plan["reason"], f"entry {ref:.2f} stop {sig['stop']:.2f} target {sig['target']:.2f}")
        if cfg.min_rr is not None and plan["rr"] < cfg.min_rr - EPS:
            return self.skip(s, ts, "reward-risk", f"{plan['rr']:.2f}:1 after costs < {cfg.min_rr:g}:1")
        breach = self.limit_breach(self.today, plan["risk_inr"])
        if breach:
            return self.skip(s, ts, breach, f"a stop-out (₹{plan['risk_inr']:.0f}) could breach the limit")
        signal = {k: v(k) for k in ("close", "vwap", "rvol", "atr")}
        self.pending[s] = {"kind": kind, "level": sig.get("level"), "stop": float(sig["stop"]),
                           "target": float(sig["target"]), "qty": plan["qty"], "risk_inr": plan["risk_inr"],
                           "est_entry": plan["est_entry"], "rr": plan["rr"], "due": due,
                           "setup": sig.get("setup") or self.strategy.name, "signal": signal,
                           "info": sig.get("info") or {}}

    def snapshot(self, sym: str) -> dict:
        """Run the backtest over this symbol's bars, fills included, and report the strategy's state on
        the LAST bar with the order it would place now. Because the fills are simulated, a stock whose
        buy-stop would already have filled today is 'done' (one entry per stock per day), exactly as in
        the backtest. Used by the scanner. Meant for deterministic strategies such as vwap-retest."""
        ind = self.ind[sym]
        if not ind["date"]:
            return {"state": {"phase": "no-data"}, "signal": None, "plan": None, "window_open": False,
                    "entered_today": []}
        self.run()
        i = len(ind["date"]) - 1
        v = View(ind, i, self.day0[sym][i], sym, self.iv)
        self.today = v.ts.date()
        entered = [{"time": t["entry_ts"], "entry": t["entry_price"], "exit_reason": t["exit_reason"]}
                   for t in self.trades if t["symbol"] == sym and t["entry_ts"].date() == self.today]
        if sym in self.pos and self.pos[sym]["ts"].date() == self.today:
            entered.append({"time": self.pos[sym]["ts"], "entry": self.pos[sym]["entry"], "exit_reason": None})
        sig = self.strategy.on_bar(sym, v, self.ctx)
        plan = None
        if sig:
            ref = sig["level"] if sig.get("kind") == "stop" else v("close")
            plan = self.size(ref, sig["stop"], sig["target"], self.cfg.max_exposure)
        return {"state": self.strategy.state(sym), "signal": sig, "plan": plan, "window_open": self.in_window(v.ts),
                "next_bar": v.closes_at, "view": v, "entered_today": entered}

    def result(self) -> dict:
        return {"trades": self.trades, "skipped": self.skipped, "events": self.events,
                "sessions": sorted(self.sessions), "symbols": self.syms, "interval_min": self.iv,
                "final_equity": self.equity}


def run(data: dict, strategy: Strategy, cfg: Config | None = None, start: date | None = None,
        end: date | None = None, market: list | None = None, sectors: dict | None = None) -> dict:
    res = Engine(data, strategy, cfg or Config(), start, end, market, sectors).run()
    res["has_market"], res["sector_symbols"] = bool(market), sorted(s for s in data if (sectors or {}).get(s))
    return res


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def time_bucket(t: dtime) -> str:
    if t < dtime(10, 0):
        return "before 10:00"
    if t < dtime(12, 0):
        return "10:00-12:00"
    if t < dtime(13, 30):
        return "12:00-13:30"
    return "13:30 on"


def group_stats(trades: list) -> dict:
    s = bt.trade_stats(trades)
    return {k: s[k] for k in ("trades", "win_rate_pct", "net_pnl", "expectancy", "expectancy_r", "profit_factor")}


TIME_BUCKETS = ["before 10:00", "10:00-12:00", "12:00-13:30", "13:30 on"]


def breakdown(trades: list, key, order: list | None = None) -> dict:
    groups: dict = {}
    for t in trades:
        groups.setdefault(key(t), []).append(t)
    keys = [k for k in order if k in groups] if order else sorted(groups)
    return {k: group_stats(groups[k]) for k in keys}


def inr_drawdown(capital: float, trades: list) -> float:
    eq = peak = capital
    worst = 0.0
    for t in trades:
        eq += t["net_pnl"]
        peak = max(peak, eq)
        worst = max(worst, peak - eq)
    return worst


def period_worst(trades: list) -> dict:
    out = {}
    for name, key in (("day", lambda d: d), ("week", week_start), ("month", lambda d: d.replace(day=1))):
        sums: dict = {}
        for t in trades:
            k = key(t["exit_ts"].date())
            sums[k] = sums.get(k, 0.0) + t["net_pnl"]
        out[name] = min(sums.values()) if sums else None
    return out


def parse_split(text: str | None) -> list | None:
    if not text or text.lower() == "off":
        return None
    try:
        parts = [float(x) for x in text.split("/")]
    except ValueError:
        raise IntradayError(f"--split {text!r}: use percentages like 60/20/20") from None
    if len(parts) not in (2, 3) or any(p <= 0 for p in parts) or abs(sum(parts) - 100) > 1e-6:
        raise IntradayError("--split needs 2 or 3 positive parts adding to 100, e.g. 60/20/20")
    return parts


def split_report(trades: list, sessions: list, parts: list) -> list:
    labels = ["in-sample", "validation", "out-of-sample"] if len(parts) == 3 else ["in-sample", "out-of-sample"]
    n = len(sessions)
    if n < len(parts):
        return []
    cuts, acc = [0], 0.0
    for p in parts[:-1]:
        acc += p
        cuts.append(min(n - 1, max(cuts[-1] + 1, round(n * acc / 100))))
    cuts.append(n)
    out = []
    for lab, a, b in zip(labels, cuts, cuts[1:]):
        days = set(sessions[a:b])
        seg = [t for t in trades if t["entry_ts"].date() in days]
        row = {"segment": lab, "from": sessions[a], "to": sessions[b - 1], "sessions": b - a}
        row.update(group_stats(seg))
        out.append(row)
    return out


def baseline(data: dict, cfg: Config, seeds: int = 20, start=None, end=None, market=None, sectors=None) -> list:
    """Expectancy (R after costs) of the random baseline over `seeds` seeds, same data and rules."""
    out = []
    for k in range(seeds):
        res = run(data, make_strategy("random", {"seed": k + 1}), cfg, start, end, market, sectors)
        out.append(bt.trade_stats(res["trades"])["expectancy_r"])
    return out


def baseline_gate(er, sample: list) -> dict:
    vals = sorted(x for x in sample if x is not None)
    if not vals:
        return {"gate": "beats-random", "status": "NOT RUN",
                "detail": "rerun with --baseline 20 to compare with random entries under the same rules"}
    p90 = bt.percentile(vals, 90)
    rank = sum(1 for x in vals if er is not None and x < er) / len(vals) * 100
    return {"gate": "beats-random", "status": "PASS" if er is not None and er > p90 else "FAIL",
            "detail": f"expectancy {'n/a' if er is None else f'{er:+.2f}R'} vs random 90th percentile {p90:+.2f}R "
                      f"({len(vals)} seeds); beats {rank:.0f}% of them"}


def gates(m: dict, cfg: Config, min_trades: int, base: list | None = None) -> list:
    dd_cap = cfg.monthly_loss or 1500.0
    pf, er = m.get("profit_factor"), m.get("expectancy_r")
    rows = [
        ("enough-trades", m["trades"] >= min_trades, f"{m['trades']} trades (need {min_trades}+ to judge anything)"),
        ("positive-expectancy", er is not None and er > 0 and m["net_pnl"] > 0,
         "expectancy " + ("n/a" if er is None else f"{er:+.2f}R") + " after costs"),
        ("profit-factor", pf is not None and pf > 1.3, "profit factor " + ("n/a" if pf is None else f"{pf:.2f}") + " (need > 1.3)"),
        ("drawdown", m["max_drawdown_inr"] <= dd_cap + EPS,
         f"max drawdown ₹{m['max_drawdown_inr']:,.0f} (limit ₹{dd_cap:,.0f}, the monthly loss limit)"),
    ]
    out = [{"gate": g, "status": "PASS" if ok else "FAIL", "detail": d} for g, ok, d in rows]
    out.append(baseline_gate(m.get("expectancy_r"), base or []))
    return out


def report(res: dict, strategy: Strategy, cfg: Config, split=None, sims: int = 1000, seed: int = 42,
           mc_method: str = "shuffle", min_trades: int = 30, base: list | None = None) -> dict:
    trades = res["trades"]
    m = bt.trade_stats(trades)
    values = [cfg.capital]
    for t in trades:
        values.append(values[-1] + t["net_pnl"])
    m["final_equity"] = values[-1]
    m["max_drawdown_pct"] = bt.drawdown(values)["max_dd_pct"]
    m["max_drawdown_inr"] = inr_drawdown(cfg.capital, trades)
    m["cumulative_r"] = sum(t["r_multiple"] for t in trades if t["r_multiple"] is not None)
    m["worst"] = period_worst(trades)
    m["sessions"] = len(res["sessions"])
    m["exit_reasons"] = {}
    for t in trades:
        m["exit_reasons"][t["exit_reason"]] = m["exit_reasons"].get(t["exit_reason"], 0) + 1
    skipped_counts: dict = {}
    for s in res["skipped"]:
        skipped_counts[s["reason"]] = skipped_counts.get(s["reason"], 0) + 1
    out = {"strategy": strategy.name, "strategy_version": strategy_version(strategy), "params": strategy.p,
           "candidate": strategy.candidate,
           "config": cfg.describe(), "symbols": res["symbols"], "interval_min": res["interval_min"],
           "from": res["sessions"][0] if res["sessions"] else None,
           "to": res["sessions"][-1] if res["sessions"] else None,
           "metrics": m, "gates": gates(m, cfg, min_trades, base), "baseline": base,
           "by_time": breakdown(trades, lambda t: time_bucket(t["entry_ts"].time()), TIME_BUCKETS),
           "by_symbol": breakdown(trades, lambda t: t["symbol"]),
           "by_month": breakdown(trades, lambda t: t["entry_ts"].strftime("%Y-%m")),
           "split": split_report(trades, res["sessions"], split) if split else None,
           "orders": res["events"], "skipped_counts": skipped_counts,
           "monte_carlo": None, "notes": [SURVIVORSHIP, NOT_PROOF]}
    out["notes"].insert(0, HYPOTHESIS if strategy.candidate else NOT_A_CANDIDATE)
    if strategy.p.get("market") and not res.get("has_market"):
        out["notes"].append("NIFTY filter NOT applied: no --market-csv and no 'NIFTY 50-5minute.csv' in --dir.")
    if strategy.p.get("sector"):
        miss = [x for x in res["symbols"] if x not in res.get("sector_symbols", [])]
        if miss:
            out["notes"].append(f"Sector filter NOT applied for {len(miss)} symbol(s) without a sector index "
                                f"(--watchlist sector column plus its index file): {', '.join(miss[:8])}"
                                + (" ..." if len(miss) > 8 else ""))
    rets = [t["net_pnl"] / t["equity_before"] for t in trades if t["equity_before"] > 0]
    if len(rets) >= 5:
        mc = bt.monte_carlo(rets, cfg.capital, sims=sims, seed=seed, method=mc_method)
        mc["max_drawdown_inr"] = {k: v / 100 * cfg.capital for k, v in mc["max_drawdown_pct"].items()}
        out["monte_carlo"] = mc
    else:
        out["notes"].append(f"Monte Carlo skipped: {len(rets)} trade(s), it needs at least 5.")
    return out


MAX_CELLS = 64


def parse_grid(items) -> dict:
    grid = {}
    for it in items or []:
        if "=" not in it:
            raise IntradayError(f"--grid needs key=v1,v2,..., got {it!r}")
        k, vals = it.split("=", 1)
        try:
            grid[k.strip()] = [float(x) for x in vals.split(",") if x.strip()]
        except ValueError:
            raise IntradayError(f"--grid {it!r}: values must be numbers") from None
        if not grid[k.strip()]:
            raise IntradayError(f"--grid {it!r}: no values")
    if not grid:
        raise IntradayError("give --grid key=v1,v2 ...")
    return grid


def session_dates(data: dict) -> list:
    return sorted({r["date"].date() for rows in data.values() for r in rows})


def cut(rows, last: date):
    return [r for r in rows if r["date"].date() <= last] if rows else rows


def cut_all(data: dict, market, sectors, last: date) -> tuple:
    cache: dict = {}
    sec = {}
    for k, rows in (sectors or {}).items():
        if id(rows) not in cache:
            cache[id(rows)] = cut(rows, last)
        sec[k] = cache[id(rows)]
    return {k: cut(v, last) for k, v in data.items()}, cut(market, last), sec


def sweep(data: dict, name: str, base: dict, grid: dict, cfg: Config, split=(60, 20, 20),
          metric: str = "expectancy_r", min_trades: int = 30, reveal_oos: bool = False,
          market=None, sectors=None) -> dict:
    """Score every grid cell on IN-SAMPLE data only (later bars are cut off, not just ignored), pick
    the best eligible cell, then run it once on validation; out-of-sample only with reveal_oos."""
    if len(split) != 3:
        raise IntradayError("sweep needs a 3-part --split such as 60/20/20")
    keys = list(grid)
    combos = list(itertools.product(*(grid[k] for k in keys)))
    if len(combos) > MAX_CELLS:
        raise IntradayError(f"{len(combos)} grid cells; keep it to {MAX_CELLS} or fewer (each extra cell is "
                            "another lottery ticket)")
    days = session_dates(data)
    seg = split_report([], days, list(split))
    if len(seg) != 3:
        raise IntradayError("not enough sessions to split")
    (is_seg, val_seg, oos_seg) = seg
    is_data, is_mkt, is_sec = cut_all(data, market, sectors, is_seg["to"])
    cells = []
    for combo in combos:
        params = dict(base)
        params.update(dict(zip(keys, combo)))
        strat = make_strategy(name, params)
        res = run(is_data, strat, cfg, None, None, is_mkt, is_sec)
        st = bt.trade_stats(res["trades"])
        cells.append({"params": dict(zip(keys, combo)), "idx": tuple(grid[k].index(v) for k, v in zip(keys, combo)),
                      "valid": True, "score": st.get(metric), "trades": st["trades"],
                      "total_return_pct": st["net_pnl"] / cfg.capital * 100,
                      "stats": {k: st[k] for k in ("trades", "win_rate_pct", "net_pnl", "expectancy_r", "profit_factor")}})
    rob = bt.robustness(cells, metric, min_trades)
    out = {"strategy": name, "metric": metric, "grid": grid, "base": base, "cells": cells, "robustness": rob,
           "in_sample": is_seg, "validation": None, "out_of_sample": None, "chosen": None,
           "oos_period": {"from": oos_seg["from"], "to": oos_seg["to"], "sessions": oos_seg["sessions"]}}
    if rob["best"] is None:
        return out
    chosen = dict(base)
    chosen.update(rob["best"]["params"])
    out["chosen"] = chosen
    v_data, v_mkt, v_sec = cut_all(data, market, sectors, val_seg["to"])
    vres = run(v_data, make_strategy(name, chosen), cfg, val_seg["from"], None, v_mkt, v_sec)
    out["validation"] = dict(val_seg, **group_stats(vres["trades"]))
    if reveal_oos:
        ores = run(data, make_strategy(name, chosen), cfg, oos_seg["from"], None, market, sectors)
        out["out_of_sample"] = dict(oos_seg, **group_stats(ores["trades"]))
    return out


def print_sweep(r: dict, top: int = 10) -> None:
    rob, isg = r["robustness"], r["in_sample"]
    print(f"SWEEP: {r['strategy']} | {len(r['cells'])} cells | metric {r['metric']} | in-sample "
          f"{isg['from']} to {isg['to']} ({isg['sessions']} sessions)")
    print(f"Grid: " + "  ".join(f"{k}={','.join(f'{v:g}' for v in vals)}" for k, vals in r["grid"].items()))
    ranked = sorted(r["cells"], key=lambda c: (c["score"] is None, -(c["score"] or 0)))
    print(f"\nTop {min(top, len(ranked))} in-sample cells")
    for c in ranked[:top]:
        st = c["stats"]
        print(f"  {' '.join(f'{k}={v:g}' for k, v in c['params'].items()):<40} {_f(c['score'], '{:+.3f}'):>8}  "
              f"{st['trades']:>4} trades  net ₹{st['net_pnl']:>8,.0f}  PF {_f(st['profit_factor'])}"
              + (f"  (under {rob['min_trades']} trades: not eligible)" if st["trades"] < rob["min_trades"] else ""))
    print(f"\nRobustness: {rob['verdict']}")
    if rob["best"]:
        print(f"  best {rob['best']['params']} | neighbour median {_f(rob['neighbour_median'], '{:+.3f}')} | "
              f"{_f(rob['profitable_cells_pct'], '{:.0f}%')} of cells net positive")
    v = r["validation"]
    if v:
        print(f"\nValidation {v['from']} to {v['to']} ({v['sessions']} sessions), chosen cell: {v['trades']} trades, "
              f"net ₹{v['net_pnl']:,.0f}, {_f(v['expectancy_r'], '{:+.2f}R')}, PF {_f(v['profit_factor'])}")
    o = r["out_of_sample"]
    if o:
        print(f"Out-of-sample {o['from']} to {o['to']}: {o['trades']} trades, net ₹{o['net_pnl']:,.0f}, "
              f"{_f(o['expectancy_r'], '{:+.2f}R')}, PF {_f(o['profit_factor'])}")
        print("  You have now seen the out-of-sample result. Changing rules after this turns it into in-sample data.")
    else:
        op = r["oos_period"]
        print(f"Out-of-sample {op['from']} to {op['to']} is HIDDEN. Add --reveal-oos once, when you have finished choosing.")
    print(f"\nNote: {NOT_PROOF}\n\n_Educational analysis, not investment advice._")


def trade_row(t: dict) -> dict:
    r2 = lambda x, d=2: "" if x is None else round(x, d)
    sig = t.get("signal") or {}
    return {"date": t["entry_ts"].date().isoformat(), "time": t["entry_ts"].strftime("%H:%M"),
            "exit_date": t["exit_ts"].date().isoformat(), "exit_time": t["exit_ts"].strftime("%H:%M"),
            "symbol": t["symbol"], "side": "long", "entry": r2(t["entry_price"], 4), "exit": r2(t["exit_price"], 4),
            "stop": r2(t["stop"], 4), "target": r2(t["target"], 4), "qty": t["qty"], "charges": r2(t["charges"]),
            "pnl": r2(t["net_pnl"]), "setup": t["setup"], "segment": "intraday", "exit_reason": t["exit_reason"],
            "order": t["order"], "bars_held": t["bars_held"], "gross_pnl": r2(t["gross_pnl"]),
            "slippage": r2(t["slippage"]), "risk_inr": r2(t["risk_inr"]), "r_multiple": r2(t["r_multiple"], 4),
            "return_pct": r2(t["return_pct"], 6), "rr_planned": r2(t["rr_planned"], 3),
            "signal_close": r2(sig.get("close"), 4), "signal_vwap": r2(sig.get("vwap"), 4),
            "signal_rvol": r2(sig.get("rvol"), 3), "signal_atr": r2(sig.get("atr"), 4),
            "notes": "; ".join(f"{k}={v}" for k, v in (t.get("info") or {}).items())}


def write_rows(path: str, rows: list, cols: list | None = None) -> None:
    cols = cols or (list(rows[0]) if rows else [])
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow(r)


TRADE_COLS = list(trade_row({"entry_ts": datetime(2000, 1, 1), "exit_ts": datetime(2000, 1, 1), "symbol": "",
                             "entry_price": 0, "exit_price": 0, "stop": 0, "target": 0, "qty": 0, "charges": 0,
                             "net_pnl": 0, "setup": "", "exit_reason": "", "order": "", "bars_held": 0,
                             "gross_pnl": 0, "slippage": 0, "risk_inr": 0, "r_multiple": 0, "return_pct": 0,
                             "rr_planned": 0}))


def _f(x, fmt="{:.2f}", none="n/a"):
    return none if x is None else fmt.format(x)


def print_report(r: dict, trades: list, show: int) -> None:
    m, c = r["metrics"], r["config"]
    print(f"INTRADAY BACKTEST: {r['strategy_version']} ({', '.join(f'{k}={v:g}' for k, v in r['params'].items())})")
    print(f"{len(r['symbols'])} symbol(s): {', '.join(r['symbols'][:12])}{' ...' if len(r['symbols']) > 12 else ''}"
          f" | {r['interval_min']}-minute bars | {r['from']} to {r['to']} ({m['sessions']} sessions)")
    print(f"Capital ₹{c['capital']:,.0f} | risk ₹{c['risk_amt']:,.0f}/trade incl. costs | exposure cap "
          f"₹{c['max_exposure']:,.0f} | min R:R {_f(c['min_rr_after_costs'], '{:g}', 'off')}:1 after costs")
    print(f"Entries {c['no_entries_before']}-{c['no_entries_after']} | flat {c['flat_at']} | "
          f"{c['max_trades_per_day']} trades/day | {c['max_positions']} position(s) | loss limits day/week/month "
          + "/".join(_f(c[k], "₹{:,.0f}", "off") for k in ("daily_loss", "weekly_loss", "monthly_loss")))
    print(f"Slippage {c['slippage_bps']:g} bps per fill | {c['broker']} intraday charges as of {c['charges_as_of']}")
    print()
    print(f"Trades {m['trades']}: {m['wins']} W / {m['losses']} L / {m['breakevens']} BE | win rate "
          f"{_f(m['win_rate_pct'], '{:.1f}%')} | avg win {_f(m['avg_win'], '₹{:,.0f}')} / loss {_f(m['avg_loss'], '₹{:,.0f}')}")
    print(f"Net P&L ₹{m['net_pnl']:,.0f} | expectancy {_f(m['expectancy'], '₹{:,.1f}')} "
          f"({_f(m['expectancy_r'], '{:+.2f}R')}) | cumulative {m['cumulative_r']:+.1f}R | profit factor "
          f"{_f(m['profit_factor'])}")
    print(f"Max drawdown ₹{m['max_drawdown_inr']:,.0f} ({m['max_drawdown_pct']:.1f}%) | worst day/week/month "
          + " / ".join(_f(m["worst"][k], "₹{:,.0f}") for k in ("day", "week", "month"))
          + f" | longest losing streak {m['longest_losing_streak']}")
    print(f"Charges ₹{m['total_charges']:,.0f} ({_f(m['charges_pct_of_gross_profit'], '{:.0f}%')} of gross profit) | "
          f"slippage ₹{m['total_slippage']:,.0f} | exits " + ", ".join(f"{k} {v}" for k, v in sorted(m["exit_reasons"].items())))
    print("\nResearch gates")
    for g in r["gates"]:
        print(f"  {g['status']:<4}  {g['gate']:<20} {g['detail']}")
    for title, key in (("By entry time", "by_time"), ("By symbol", "by_symbol"), ("By month", "by_month")):
        if r[key]:
            print(f"\n{title}")
            for k, s in r[key].items():
                print(f"  {k:<14} {s['trades']:>4} trades  win {_f(s['win_rate_pct'], '{:5.1f}%')}  "
                      f"net ₹{s['net_pnl']:>8,.0f}  {_f(s['expectancy_r'], '{:+.2f}R')}")
    if r["split"]:
        print("\nTime periods (in date order)")
        for s in r["split"]:
            print(f"  {s['segment']:<14} {s['from']} to {s['to']} ({s['sessions']} sessions)  {s['trades']:>4} trades  "
                  f"net ₹{s['net_pnl']:>8,.0f}  {_f(s['expectancy_r'], '{:+.2f}R')}  PF {_f(s['profit_factor'])}")
    mc = r["monte_carlo"]
    if mc:
        dd = mc["max_drawdown_inr"]
        print(f"\nMonte Carlo ({mc['method']}, {mc['sims']} runs): max drawdown ₹{dd['p5']:,.0f} / ₹{dd['p50']:,.0f} / "
              f"₹{dd['p95']:,.0f} (5th / median / 95th percentile); chance of ending below capital "
              f"{mc['prob_loss_pct']:.0f}%")
    o = r["orders"]
    print(f"\nOrders: {o['filled']} filled, {o['not-triggered']} buy-stops not triggered, {o['no-volume']} no volume, "
          f"{o['missing-bar']} missing bar, {o['gapped-through-stop']} gapped through the stop")
    if r["skipped_counts"]:
        print("Skipped signals (once per stock, day and reason): "
              + ", ".join(f"{k} {v}" for k, v in sorted(r["skipped_counts"].items())))
    if show and trades:
        print(f"\nLast {min(show, len(trades))} trades")
        for t in trades[-show:]:
            print(f"  {t['entry_ts']:%Y-%m-%d %H:%M} {t['symbol']:<12} {t['qty']:>5} @ {t['entry_price']:>9.2f} -> "
                  f"{t['exit_price']:>9.2f} {t['exit_reason']:<10} net ₹{t['net_pnl']:>7,.0f} "
                  f"{_f(t['r_multiple'], '{:+.2f}R')}")
    print()
    for n in r["notes"] + r.get("data_notes", []):
        print(f"Note: {n}")
    print("\n_Educational analysis, not investment advice._")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _day(text: str | None, flag: str) -> date | None:
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise IntradayError(f"{flag} {text!r} is not YYYY-MM-DD") from None


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="intraday.py", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("strategies", help="list strategies").add_argument("--json", action="store_true")

    common = argparse.ArgumentParser(add_help=False)
    d = common.add_argument_group("data")
    d.add_argument("--csv", nargs="+", help="intraday CSV files (symbol = file name, e.g. INFY-5minute.csv)")
    d.add_argument("--dir", help="folder of intraday CSVs, e.g. the kite_data.py history folder")
    d.add_argument("--watchlist", help="CSV with symbol and sector (index name) columns; limits the symbols")
    d.add_argument("--symbols", nargs="+", help="only these symbols from --dir / --csv")
    d.add_argument("--market-csv", help="NIFTY 50 5-minute CSV (default: 'NIFTY 50-5minute.csv' in --dir)")
    d.add_argument("--sector-dir", help="folder with sector index CSVs such as 'NIFTY IT-5minute.csv' (default --dir)")
    d.add_argument("--start", help="first session to trade (YYYY-MM-DD); earlier bars still warm up indicators")
    d.add_argument("--end", help="last session to trade (YYYY-MM-DD)")
    st = common.add_argument_group("strategy")
    st.add_argument("--strategy", required=True, choices=sorted(STRATEGIES))
    st.add_argument("--params", nargs="*", default=[], help="key=value overrides, e.g. target_r=3")
    r = common.add_argument_group("pilot rules (defaults = the ₹25,000 pilot)")
    r.add_argument("--capital", type=float, default=25_000.0)
    r.add_argument("--risk-amt", type=float, default=100.0, help="₹ risk per trade, costs included")
    r.add_argument("--max-exposure", type=float, help="₹ cap on position value (default: capital)")
    r.add_argument("--min-rr", type=float, default=2.0, help="minimum reward:risk after costs (0 = off)")
    r.add_argument("--max-trades-per-day", type=int, default=2)
    r.add_argument("--max-positions", type=int, default=1)
    r.add_argument("--daily-loss", type=float, default=200.0, help="₹ (0 = off)")
    r.add_argument("--weekly-loss", type=float, default=600.0, help="₹, Mon-Sun (0 = off)")
    r.add_argument("--monthly-loss", type=float, default=1500.0, help="₹, calendar month (0 = off)")
    r.add_argument("--no-entries-before", default="09:30")
    r.add_argument("--no-entries-after", default="14:45")
    r.add_argument("--flat-at", default="15:15")
    x = common.add_argument_group("execution and costs")
    x.add_argument("--slippage-bps", type=float, default=5.0, help="per fill (default 5 = 0.05%%)")
    x.add_argument("--broker", default="zerodha")
    common.add_argument("--split", default="60/20/20", help="in-sample/validation/out-of-sample %% by date, or off")
    common.add_argument("--min-trades", type=int, default=30, help="trades needed before results mean anything")
    common.add_argument("--json", action="store_true")

    p = sub.add_parser("run", parents=[common], help="backtest a strategy on intraday CSVs")
    o = p.add_argument_group("report")
    o.add_argument("--baseline", type=int, default=0, metavar="SEEDS",
                   help="also run the random baseline with this many seeds (20 is a good start)")
    o.add_argument("--sims", type=int, default=1000, help="Monte Carlo runs")
    o.add_argument("--seed", type=int, default=42, help="Monte Carlo seed")
    o.add_argument("--mc-method", choices=("shuffle", "bootstrap"), default="shuffle")
    o.add_argument("--trades-csv", help="write trades (journal-compatible columns)")
    o.add_argument("--skipped-csv", help="write skipped signals and blocked setups with the reason")
    o.add_argument("--show", type=int, default=10, help="trades to print")
    w = sub.add_parser("sweep", parents=[common], help="score a small parameter grid on in-sample data only")
    w.add_argument("--grid", nargs="+", required=True, help="key=v1,v2,... (at most 64 cells in all)")
    w.add_argument("--metric", default="expectancy_r", choices=("expectancy_r", "net_pnl", "profit_factor"))
    w.add_argument("--reveal-oos", action="store_true", help="also show the out-of-sample result (do this once)")
    w.add_argument("--top", type=int, default=10)
    return ap


def config_from_args(a) -> Config:
    return Config(capital=a.capital, risk_amt=a.risk_amt, max_exposure=a.max_exposure, min_rr=a.min_rr,
                  max_trades_per_day=a.max_trades_per_day, max_positions=a.max_positions,
                  daily_loss=a.daily_loss, weekly_loss=a.weekly_loss, monthly_loss=a.monthly_loss,
                  no_entries_before=a.no_entries_before, no_entries_after=a.no_entries_after,
                  flat_at=a.flat_at, slippage_bps=a.slippage_bps, broker=a.broker)


def inputs_from_args(a) -> tuple:
    watch = load_watchlist(a.watchlist) if a.watchlist else None
    symbols = a.symbols or ([w["symbol"] for w in watch] if watch else None)
    data, notes = load_inputs(a.csv, a.dir, symbols)
    market, sectors, n2 = load_context(sorted(data), watch, a.market_csv, a.sector_dir, a.dir)
    return data, market, sectors, notes + n2


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    try:
        if a.cmd == "strategies":
            out = {n: {"summary": s.summary, "params": s.DEFAULTS, "help": s.HELP, "candidate": s.candidate}
                   for n, s in STRATEGIES.items()}
            if a.json:
                bt.emit(out)
            else:
                for n, s in out.items():
                    print(f"{n}{' (hypothesis)' if s['candidate'] else ' (reference only)'}: {s['summary']}")
                    for k, v in s["params"].items():
                        print(f"    {k}={v:g}  {s['help'].get(k, '')}")
                    print()
                print(NOT_A_CANDIDATE)
            return 0
        cfg = config_from_args(a)
        strat = make_strategy(a.strategy, a.params)
        split = parse_split(a.split)
        if a.min_trades < 1:
            raise IntradayError("--min-trades must be at least 1")
        data, market, sectors, notes = inputs_from_args(a)
        start, end = _day(a.start, "--start"), _day(a.end, "--end")
        if a.cmd == "sweep":
            if start or end:
                raise IntradayError("sweep splits the whole file by date: drop --start/--end")
            res = sweep(data, a.strategy, strat.p, parse_grid(a.grid), cfg, split or (60, 20, 20), a.metric,
                        a.min_trades, a.reveal_oos, market, sectors)
            res["data_notes"] = notes
            if a.json:
                bt.emit({k: v for k, v in res.items()})
            else:
                print_sweep(res, a.top)
                for n in notes:
                    print(f"Note: {n}")
            return 0
        if a.baseline < 0 or a.baseline > 200:
            raise IntradayError("--baseline must be between 0 and 200 seeds")
        res = run(data, strat, cfg, start, end, market, sectors)
        base = baseline(data, cfg, a.baseline, start, end, market, sectors) if a.baseline else None
        rep = report(res, strat, cfg, split, a.sims, a.seed, a.mc_method, a.min_trades, base)
        rep["data_notes"] = notes
        if a.trades_csv:
            write_rows(a.trades_csv, [trade_row(t) for t in res["trades"]], TRADE_COLS)
        if a.skipped_csv:
            write_rows(a.skipped_csv, res["skipped"], ["date", "time", "symbol", "reason", "detail"])
        if a.json:
            rep["trades"] = [trade_row(t) for t in res["trades"]]
            bt.emit(rep)
        else:
            print_report(rep, res["trades"], a.show)
        return 0
    except (IntradayError, bt.BacktestError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
