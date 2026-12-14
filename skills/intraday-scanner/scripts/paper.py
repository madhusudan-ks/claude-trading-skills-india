#!/usr/bin/env python3
"""Paper-trading journal for the NSE intraday pilot: every valid setup, every trade, and readiness.

Zero dependencies (Python 3.10+ stdlib). Re-uses backtest-lab/intraday.py (pilot rules, replay of a
setup on real bars), trading-discipline/discipline.py (pre-trade gate, circuit breaker) and
trading-costs/charges.py (each charge per round trip). Nothing here places an order: it records what
you did, in paper or live mode, after you did it.

Files (in INTRADAY_JOURNAL_DIR, default ~/.intraday-desk; refused inside the repository)
  setups.csv    every valid setup the scanner logged (READY or HELD) and your decision on it
  journal.csv   each paper or live trade; trading-discipline review / breaker read it as-is
  sessions.csv  days you scanned and logged (a paper session counts even with no setup)

Sub-commands
  take SETUP_ID --fill 100.86 --time 09:51     open a trade from a setup, after the pilot gate
  skip SETUP_ID --reason "spread too wide"     record a pass (or --missed)
  close TRADE_ID --exit 101.5 --time 11:20 --reason target
  status                                       open trades, trades today, breaker room, 15:15 check
  report [--bars-dir DIR] [--backtest bt.json] dashboard and pilot readiness
  setups [--date YYYY-MM-DD]                   list logged setups
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import math
import os
import sys
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

SKILLS_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = Path(__file__).resolve().parents[3]


def _sibling(skill: str, script: str):
    name = f"_intraday_paper_dep_{script}"
    if name in sys.modules:
        return sys.modules[name]
    path = SKILLS_DIR / skill / "scripts" / f"{script}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ib = _sibling("backtest-lab", "intraday")
disc = _sibling("trading-discipline", "discipline")
charges = ib.charges
ta = ib.ta

SETUP_COLS = ["setup_id", "date", "time_detected", "symbol", "sector", "data_source", "data_as_of", "strategy",
              "strategy_version", "level_type", "level", "breakout_time", "retest_time", "retest_low",
              "confirm_time", "scan_rank", "scan_score", "close", "vwap", "ema9", "ema20", "rvol", "atr", "rsi",
              "entry", "stop", "target", "qty", "risk_inr", "rr_after_costs", "status", "held_reason",
              "valid_for_bar", "decision", "decision_reason", "trade_id", "notes"]
CHARGE_PARTS = ["brokerage", "stt", "exchange_txn", "sebi_fee", "ipft", "stamp_duty", "gst"]
JOURNAL_COLS = (["trade_id", "setup_id", "mode", "date", "time", "exit_date", "exit_time", "symbol", "side",
                 "entry", "exit", "stop", "target", "qty", "planned_entry", "planned_qty", "planned_risk",
                 "realised_risk"] + CHARGE_PARTS +
                ["charges", "gross_pnl", "slippage", "pnl", "r_multiple", "exit_reason", "setup",
                 "strategy_version", "segment", "sector", "gate_verdict", "gate_blocks", "mistake", "chart", "notes"])
SESSION_COLS = ["date", "first_scan", "last_scan", "scans", "setups_logged"]
CHASE_PCT = 0.1                 # entry more than this % above the planned buy-stop = chased
STOP_TOL_PCT = 0.1              # exit more than this % under the stop = stop not honoured
READY_GATES = {"sessions": 20, "setups": 30, "trades": 50, "pf": 1.3, "adherence": 90.0}
EXIT_REASONS = ("target", "stop", "stop-gap", "flat", "signal", "manual")


class PaperError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Settings and files
# ---------------------------------------------------------------------------
class Pilot:
    def __init__(self, capital=25_000.0, risk_amt=100.0, min_rr=2.0, daily=200.0, weekly=600.0, monthly=1500.0,
                 trades_per_day=2, positions=1, before="09:30", after="14:45", flat="15:15"):
        self.cfg = ib.Config(capital=capital, risk_amt=risk_amt, min_rr=min_rr, daily_loss=daily,
                             weekly_loss=weekly, monthly_loss=monthly, max_trades_per_day=trades_per_day,
                             max_positions=positions, no_entries_before=before, no_entries_after=after,
                             flat_at=flat)

    def pct(self, x):
        return (x or 0) / self.cfg.capital * 100


def journal_dir(arg: str | None = None) -> Path:
    raw = arg or os.environ.get("INTRADAY_JOURNAL_DIR") or str(Path.home() / ".intraday-desk")
    p = Path(raw).expanduser().resolve()
    try:
        p.relative_to(REPO_ROOT.resolve())
        inside = True
    except ValueError:
        inside = False
    if inside:
        raise PaperError(f"journal folder {p} is inside the repository; keep trading records outside it "
                         "(set INTRADAY_JOURNAL_DIR or --journal-dir)")
    p.mkdir(parents=True, exist_ok=True)
    return p


def read_rows(path: Path) -> list:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return [dict(r) for r in csv.DictReader(fh)]


def write_rows(path: Path, rows: list, cols: list) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})
    for attempt in range(5):                      # Windows: a scanner or antivirus can hold the file briefly
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            import time
            time.sleep(0.05 * (attempt + 1))


def fnum(x, d=2):
    if x is None or x == "":
        return ""
    return round(float(x), d)


def num(x):
    try:
        return None if x in (None, "") else float(x)
    except (TypeError, ValueError):
        return None


def hhmm(text, what="time") -> dtime:
    return ib.hhmm(text, what)


# ---------------------------------------------------------------------------
# Logging setups from the scanner
# ---------------------------------------------------------------------------
def setup_id(day: date, sym: str, level_type: str, confirm: str) -> str:
    return f"{day:%Y%m%d}-{sym}-{level_type}-{confirm.replace(':', '')}"


def log_scan(res: dict, folder: Path, source: str = "csv", strategy=None) -> dict:
    """Append new READY/HELD setups from a scan result; record the scan in sessions.csv."""
    now = res["now"]
    strat = strategy or ib.make_strategy("vwap-retest")
    version = ib.strategy_version(strat)
    sp = folder / "setups.csv"
    rows = read_rows(sp)
    seen = {r["setup_id"] for r in rows}
    added = []
    for rank, c in enumerate(res["candidates"], 1):
        o = c.get("order")
        if c["status"] not in ("READY", "HELD") or not o or not o.get("info"):
            continue
        info, f = o["info"], c["features"]
        lt, lv = info["level"].split(" ", 1)
        sid = setup_id(now.date(), c["symbol"], lt, info["confirm"])
        if sid in seen:
            continue
        seen.add(sid)
        held = c["setup"].split("held: ", 1)[1] if "held: " in c["setup"] else (
            c["setup"].split("but ", 1)[1] if c["status"] == "HELD" and "but " in c["setup"] else "")
        row = {"setup_id": sid, "date": now.date().isoformat(), "time_detected": f"{now:%H:%M:%S}",
               "symbol": c["symbol"], "sector": f.get("sector") or "", "data_source": source,
               "data_as_of": f"{f['as_of']:%Y-%m-%d %H:%M}", "strategy": strat.name, "strategy_version": version,
               "level_type": lt, "level": lv, "breakout_time": info["breakout"], "retest_time": info["retest"],
               "retest_low": info["retest_low"], "confirm_time": info["confirm"], "scan_rank": rank,
               "scan_score": fnum(c["score"], 1), "close": fnum(f["close"]), "vwap": fnum(f["vwap"]),
               "ema9": fnum(f["ema9"]), "ema20": fnum(f["ema20"]), "rvol": fnum(f["rvol"]), "atr": fnum(f["atr"], 3),
               "rsi": fnum(f["rsi"], 1), "entry": fnum(o["buy_stop"]), "stop": fnum(o["stop"], 4),
               "target": fnum(o["target"], 4), "qty": o["qty"], "risk_inr": fnum(o["risk_inr"]),
               "rr_after_costs": fnum(o["rr_after_costs"], 3), "status": c["status"], "held_reason": held,
               "valid_for_bar": f"{o['valid_for_bar']:%H:%M}", "decision": "", "decision_reason": "",
               "trade_id": "", "notes": ""}
        rows.append(row)
        added.append(sid)
    write_rows(sp, rows, SETUP_COLS)
    ses = read_rows(folder / "sessions.csv")
    day = now.date().isoformat()
    cur = next((s for s in ses if s["date"] == day), None)
    if cur is None:
        cur = {"date": day, "first_scan": f"{now:%H:%M}", "last_scan": "", "scans": 0, "setups_logged": 0}
        ses.append(cur)
    cur["last_scan"] = f"{now:%H:%M}"
    cur["scans"] = int(cur["scans"] or 0) + 1
    cur["setups_logged"] = int(cur["setups_logged"] or 0) + len(added)
    write_rows(folder / "sessions.csv", sorted(ses, key=lambda s: s["date"]), SESSION_COLS)
    return {"added": added, "setups_file": str(sp)}


# ---------------------------------------------------------------------------
# Trades
# ---------------------------------------------------------------------------
def journal_trades(folder: Path) -> list:
    """The journal parsed by trading-discipline (empty list when there is no trade yet)."""
    p = folder / "journal.csv"
    if not read_rows(p):
        return []
    return disc.load_journal(str(p))


def find(rows: list, key: str, value: str) -> dict:
    hit = next((r for r in rows if r[key] == value), None)
    if hit is None:
        raise PaperError(f"{key} {value!r} not found")
    return hit


def take(folder: Path, sid: str, fill: float, at: str, pilot: Pilot, qty: int | None = None,
         day: date | None = None, mode: str = "paper", override: str | None = None, notes: str = "",
         chart: str = "") -> dict:
    cfg = pilot.cfg
    if mode not in ("paper", "live"):
        raise PaperError("--mode must be paper or live")
    setups = read_rows(folder / "setups.csv")
    s = find(setups, "setup_id", sid)
    if s["decision"]:
        raise PaperError(f"setup {sid} is already marked {s['decision']}")
    day = day or date.fromisoformat(s["date"])
    t = hhmm(at, "--time")
    qty = int(qty or int(s["qty"] or 0))
    if fill <= 0 or qty <= 0:
        raise PaperError("need a positive --fill and quantity")
    stop, target, planned = float(s["stop"]), float(s["target"]), float(s["entry"])
    if fill <= stop:
        raise PaperError(f"fill {fill} is at or below the stop {stop}: the setup is invalid")
    ch_stop, ch_tgt = cfg.cost(fill, stop, qty), cfg.cost(fill, target, qty)
    # The gate knows charges but not exit slippage; the backtest and scanner count both. Give the gate
    # the same allowance so a tight stop is judged the same way everywhere.
    slip_stop, slip_tgt = stop * cfg.slip * qty, target * cfg.slip * qty
    gate_costs = max(ch_stop + slip_stop, ch_tgt + slip_tgt)
    trades = journal_trades(folder)
    br = disc.breaker(trades, cfg.capital, day, pilot.pct(cfg.risk_amt), pilot.pct(cfg.daily_loss),
                      pilot.pct(cfg.weekly_loss), pilot.pct(cfg.monthly_loss))
    g = disc.gate(fill, stop, target, qty, cfg.capital, pilot.pct(cfg.risk_amt), "long", "intraday",
                  gate_costs, plan_written=True, now=t, as_of=day, breaker_result=br,
                  journal_trades=trades, min_rr=cfg.min_rr, rr_after_costs=True, risk_amt_limit=cfg.risk_amt,
                  no_entries_before=cfg.no_entries_before, no_entries_after=cfg.no_entries_after,
                  max_trades_per_day=cfg.max_trades_per_day, max_open_positions=cfg.max_positions)
    if g["verdict"] == "BLOCK" and not override:
        return {"taken": False, "gate": g, "gate_costs": gate_costs}
    breaks = []
    if g["verdict"] == "BLOCK":
        breaks.append("gate-override")
    if s["status"] == "HELD":
        breaks.append("held-setup")
    if fill > planned * (1 + CHASE_PCT / 100):
        breaks.append("chased")
    if qty > int(s["qty"] or 0):
        breaks.append("oversize")
    if not cfg.no_entries_before <= t < cfg.no_entries_after:
        breaks.append("window")
    valid = hhmm(s["valid_for_bar"]) if s["valid_for_bar"] else None
    if valid and (datetime.combine(day, t) >= datetime.combine(day, valid) + timedelta(minutes=5)
                  or day.isoformat() != s["date"]):
        breaks.append("late-entry")
    rows = read_rows(folder / "journal.csv")
    n = 1 + sum(1 for r in rows if r["date"] == day.isoformat())
    tid = f"T{day:%Y%m%d}-{n:02d}"
    realised = (fill - stop) * qty + ch_stop
    row = {"trade_id": tid, "setup_id": sid, "mode": mode, "date": day.isoformat(), "time": t.strftime("%H:%M"),
           "symbol": s["symbol"], "side": "long", "entry": fnum(fill, 4), "stop": s["stop"], "target": s["target"],
           "qty": qty, "planned_entry": s["entry"], "planned_qty": s["qty"], "planned_risk": s["risk_inr"],
           "realised_risk": fnum(realised), "setup": f"{s['strategy']}:{s['level_type']}",
           "strategy_version": s["strategy_version"], "segment": "intraday", "sector": s["sector"],
           "gate_verdict": g["verdict"], "gate_blocks": ";".join(g["blocks"]),
           "mistake": ";".join(breaks), "chart": chart,
           "notes": "; ".join(x for x in (notes, f"override: {override}" if override else "") if x)}
    rows.append(row)
    write_rows(folder / "journal.csv", rows, JOURNAL_COLS)
    s.update(decision="taken", decision_reason=mode, trade_id=tid)
    write_rows(folder / "setups.csv", setups, SETUP_COLS)
    return {"taken": True, "trade_id": tid, "gate": g, "rule_breaks": breaks, "realised_risk": realised,
            "gate_costs": gate_costs}


def skip(folder: Path, sid: str, reason: str, missed: bool = False) -> dict:
    if not reason or not reason.strip():
        raise PaperError("give a --reason: an honest one is the point of logging skips")
    setups = read_rows(folder / "setups.csv")
    s = find(setups, "setup_id", sid)
    if s["decision"]:
        raise PaperError(f"setup {sid} is already marked {s['decision']}")
    s.update(decision="missed" if missed else "skipped", decision_reason=reason.strip())
    write_rows(folder / "setups.csv", setups, SETUP_COLS)
    return {"setup_id": sid, "decision": s["decision"]}


def close(folder: Path, tid: str, exit_px: float, at: str, reason: str, pilot: Pilot, day: date | None = None,
          mistakes: str = "", notes: str = "", chart: str = "") -> dict:
    if reason not in EXIT_REASONS:
        raise PaperError(f"--reason must be one of {', '.join(EXIT_REASONS)}")
    rows = read_rows(folder / "journal.csv")
    r = find(rows, "trade_id", tid)
    if r["exit"]:
        raise PaperError(f"trade {tid} is already closed")
    if exit_px <= 0:
        raise PaperError("--exit must be positive")
    t = hhmm(at, "--time")
    day = day or date.fromisoformat(r["date"])
    entry, qty, stop, target = float(r["entry"]), int(r["qty"]), float(r["stop"]), float(r["target"])
    c = charges.calculate("intraday", entry, exit_px, qty, broker=pilot.cfg.broker)
    gross = (exit_px - entry) * qty
    net = gross - c["total_charges"]
    ref = stop if reason in ("stop", "stop-gap") else target if reason == "target" else None
    slip = (entry - float(r["planned_entry"])) * qty + ((ref - exit_px) * qty if ref is not None else 0.0)
    breaks = [m for m in r["mistake"].split(";") if m]
    if reason == "stop" and exit_px < stop * (1 - STOP_TOL_PCT / 100):
        breaks.append("late-stop-exit")
    if day.isoformat() != r["date"] or t > pilot.cfg.flat_at:
        breaks.append("not-flat")
    breaks += [m.strip().lower() for m in mistakes.replace("|", ";").split(";") if m.strip()]
    planned = num(r["planned_risk"])
    r.update({"exit": fnum(exit_px, 4), "exit_date": day.isoformat(), "exit_time": t.strftime("%H:%M"),
              "charges": fnum(c["total_charges"]), "gross_pnl": fnum(gross), "slippage": fnum(slip), "pnl": fnum(net),
              "r_multiple": fnum(net / planned, 3) if planned else "", "exit_reason": reason,
              "mistake": ";".join(dict.fromkeys(breaks))})
    for k in CHARGE_PARTS:
        r[k] = fnum(c[k], 4)
    if chart:
        r["chart"] = chart
    if notes:
        r["notes"] = "; ".join(x for x in (r["notes"], notes) if x)
    write_rows(folder / "journal.csv", rows, JOURNAL_COLS)
    return {"trade_id": tid, "net_pnl": net, "gross_pnl": gross, "charges": c["total_charges"], "slippage": slip,
            "r_multiple": net / planned if planned else None, "rule_breaks": list(dict.fromkeys(breaks))}


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
def status(folder: Path, pilot: Pilot, now: datetime) -> dict:
    cfg = pilot.cfg
    rows = read_rows(folder / "journal.csv")
    trades = journal_trades(folder)
    br = disc.breaker(trades, cfg.capital, now.date(), pilot.pct(cfg.risk_amt), pilot.pct(cfg.daily_loss),
                      pilot.pct(cfg.weekly_loss), pilot.pct(cfg.monthly_loss))
    open_ = [r for r in rows if not r["exit"]]
    today = [r for r in rows if r["date"] == now.date().isoformat()]
    setups = [s for s in read_rows(folder / "setups.csv") if s["date"] == now.date().isoformat()]
    warn = []
    for r in open_:
        if r["date"] != now.date().isoformat():
            warn.append(f"{r['trade_id']} {r['symbol']} from {r['date']} is still open: an intraday trade held "
                        "overnight. Record how it was closed.")
        elif now.time() >= cfg.flat_at:
            warn.append(f"{r['trade_id']} {r['symbol']} is OPEN after {cfg.flat_at:%H:%M}: close it by hand now "
                        "and confirm flat on the broker screen.")
    pending = [s for s in setups if not s["decision"]]
    return {"now": now, "open": open_, "trades_today": len(today), "max_trades": cfg.max_trades_per_day,
            "breaker": br, "setups_today": len(setups), "undecided_setups": [s["setup_id"] for s in pending],
            "warnings": warn}


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
def closed(rows: list, mode: str = "paper") -> list:
    out = []
    for r in rows:
        if not r["exit"] or (mode != "all" and r["mode"] != mode):
            continue
        e = datetime.combine(date.fromisoformat(r["date"]), hhmm(r["time"]))
        x = datetime.combine(date.fromisoformat(r["exit_date"]), hhmm(r["exit_time"]))
        out.append({"row": r, "symbol": r["symbol"], "entry_ts": e, "exit_ts": x, "net_pnl": float(r["pnl"]),
                    "gross_pnl": float(r["gross_pnl"]), "charges": float(r["charges"]),
                    "slippage": float(r["slippage"] or 0), "r_multiple": num(r["r_multiple"]),
                    "bars_held": max(1, round((x - e).total_seconds() / 300)), "sector": r["sector"] or "-",
                    "setup": r["setup"], "version": r["strategy_version"], "mode": r["mode"],
                    "adherent": not r["mistake"]})
    return sorted(out, key=lambda t: t["exit_ts"])


class _Replay(ib.Strategy):
    """Places exactly the logged order on the bar it was valid for; nothing else."""
    name = "replay"

    def __init__(self, orders):
        super().__init__()
        self.orders = orders

    def on_bar(self, sym, v, ctx):
        o = self.orders.get((sym, v.closes_at))
        return dict(o) if o else None


def replay_skips(setups: list, bars_dir, pilot: Pilot) -> list:
    """What each skipped or missed setup would have done, with the backtest's own fill rules."""
    out = []
    cfg = ib.Config(capital=pilot.cfg.capital, risk_amt=pilot.cfg.risk_amt, min_rr=None, daily_loss=0,
                    weekly_loss=0, monthly_loss=0, max_trades_per_day=99,
                    no_entries_before=pilot.cfg.no_entries_before, no_entries_after=pilot.cfg.no_entries_after,
                    flat_at=pilot.cfg.flat_at, slippage_bps=pilot.cfg.slippage_bps, broker=pilot.cfg.broker)
    for s in setups:
        if s["decision"] not in ("skipped", "missed"):
            continue
        path = ib.find_index_file(bars_dir, s["symbol"])
        item = {"setup_id": s["setup_id"], "decision": s["decision"], "reason": s["decision_reason"], "result": None}
        if not path:
            item["result"] = "no bar file"
            out.append(item)
            continue
        day = date.fromisoformat(s["date"])
        rows = [r for r in ta.load_csv(str(path)) if r["date"].date() == day]
        due = datetime.combine(day, hhmm(s["valid_for_bar"]))
        order = {"kind": "stop", "level": float(s["entry"]), "stop": float(s["stop"]), "target": float(s["target"]),
                 "setup": "replay"}
        if not rows or rows[-1]["date"] < due:
            item["result"] = "bars for that session not available yet"
            out.append(item)
            continue
        res = ib.run({s["symbol"]: rows}, _Replay({(s["symbol"], due): order}), cfg)
        if res["trades"]:
            t = res["trades"][0]
            item.update(result="filled", net_pnl=t["net_pnl"], r_multiple=t["r_multiple"], exit_reason=t["exit_reason"])
        else:
            item["result"] = "buy-stop not triggered"
        out.append(item)
    return out


def readiness(sessions: int, n_setups: int, m: dict, adherence: float | None, monthly: float) -> list:
    g = READY_GATES
    rows = [
        ("paper sessions", f"{sessions} / {g['sessions']}", sessions >= g["sessions"]),
        ("valid setups logged", f"{n_setups} / {g['setups']}", n_setups >= g["setups"]),
        ("paper trades", f"{m['trades']} / {g['trades']} (brief prefers 50-60)", m["trades"] >= g["trades"]),
        ("net expectancy", "n/a" if m["expectancy_r"] is None else f"{m['expectancy_r']:+.2f}R",
         m["expectancy_r"] is not None and m["expectancy_r"] > 0 and m["net_pnl"] > 0),
        ("profit factor", "n/a" if m["profit_factor"] is None else f"{m['profit_factor']:.2f} (> {g['pf']:g})",
         m["profit_factor"] is not None and m["profit_factor"] > g["pf"]),
        ("max drawdown", f"₹{m['max_drawdown_inr']:,.0f} (≤ ₹{monthly:,.0f})", m["max_drawdown_inr"] <= monthly),
        ("rule adherence", "n/a" if adherence is None else f"{adherence:.0f}% (≥ {g['adherence']:g}%)",
         adherence is not None and adherence >= g["adherence"]),
    ]
    return [{"gate": a, "value": b, "status": "PASS" if ok else "FAIL"} for a, b, ok in rows]


def report(folder: Path, pilot: Pilot, mode: str = "paper", bars_dir=None, backtest=None) -> dict:
    rows = read_rows(folder / "journal.csv")
    trades = closed(rows, mode)
    setups = read_rows(folder / "setups.csv")
    sessions = len({s["date"] for s in read_rows(folder / "sessions.csv")})
    m = ib.bt.trade_stats(trades)
    m["max_drawdown_inr"] = ib.inr_drawdown(pilot.cfg.capital, trades)
    m["cumulative_r"] = sum(t["r_multiple"] for t in trades if t["r_multiple"] is not None)
    adherence = sum(t["adherent"] for t in trades) / len(trades) * 100 if trades else None
    mist: dict = {}
    for t in trades:
        for k in filter(None, t["row"]["mistake"].split(";")):
            e = mist.setdefault(k, {"trades": 0, "net_pnl": 0.0})
            e["trades"] += 1
            e["net_pnl"] += t["net_pnl"]
    dec: dict = {}
    reasons: dict = {}
    for s in setups:
        k = s["decision"] or "undecided"
        dec[k] = dec.get(k, 0) + 1
        if s["decision"] in ("skipped", "missed"):
            reasons[s["decision_reason"]] = reasons.get(s["decision_reason"], 0) + 1
    out = {"mode": mode, "metrics": m, "adherence_pct": adherence, "mistakes": mist,
           "by_time": ib.breakdown(trades, lambda t: ib.time_bucket(t["entry_ts"].time()), ib.TIME_BUCKETS),
           "by_symbol": ib.breakdown(trades, lambda t: t["symbol"]),
           "by_sector": ib.breakdown(trades, lambda t: t["sector"]),
           "by_setup": ib.breakdown(trades, lambda t: t["setup"]),
           "by_version": ib.breakdown(trades, lambda t: t["version"]),
           "by_mode": ib.breakdown(closed(rows, "all"), lambda t: t["mode"]),
           "setups": {"logged": len(setups), "by_status": _count(setups, "status"), "decisions": dec,
                      "skip_reasons": reasons},
           "sessions": sessions, "open_trades": sum(1 for r in rows if not r["exit"]),
           "readiness": readiness(sessions, len(setups), m, adherence, pilot.cfg.monthly_loss or 1500.0),
           "skipped_replay": replay_skips(setups, bars_dir, pilot) if bars_dir else None,
           "backtest": None, "notes": [ib.NOT_PROOF]}
    out["ready"] = all(g["status"] == "PASS" for g in out["readiness"])
    pnl = [t["net_pnl"] for t in trades]
    if len(pnl) >= 3 and all(x > 0 for x in pnl[-3:]):
        out["notes"].append("The last trades were all winners. Do not scale size on a short streak; the plan's "
                            "limits stay until the full sample is in.")
    if backtest:
        bj = json.loads(Path(backtest).expanduser().read_text(encoding="utf-8"))
        bm = bj.get("metrics", {})
        ver = bj.get("strategy_version")
        same = [t for t in trades if t["version"] == ver]
        pe = ib.bt.trade_stats(same)["expectancy_r"] if same else None
        out["backtest"] = {"strategy_version": ver, "backtest_expectancy_r": bm.get("expectancy_r"),
                           "backtest_win_rate_pct": bm.get("win_rate_pct"), "paper_trades_same_version": len(same),
                           "paper_expectancy_r": pe}
        be = bm.get("expectancy_r")
        if pe is not None and be is not None and pe < be - 0.3:
            out["notes"].append(f"Paper expectancy {pe:+.2f}R trails the backtest's {be:+.2f}R by more than 0.3R: "
                                "look at execution (slippage, late entries) and rule breaks before the strategy.")
    return out


def _count(rows, key):
    out: dict = {}
    for r in rows:
        out[r[key]] = out.get(r[key], 0) + 1
    return out


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def _f(x, fmt="{:.2f}", none="n/a"):
    return none if x is None else fmt.format(x)


def print_report(r: dict) -> None:
    m = r["metrics"]
    print(f"PAPER-TRADING REPORT ({r['mode']}) | {r['sessions']} session(s) scanned | {r['setups']['logged']} setups "
          f"logged | {m['trades']} closed trade(s), {r['open_trades']} open")
    print(f"Win rate {_f(m['win_rate_pct'], '{:.1f}%')} | avg win {_f(m['avg_win'], '₹{:,.0f}')} / loss "
          f"{_f(m['avg_loss'], '₹{:,.0f}')} | expectancy {_f(m['expectancy'], '₹{:,.1f}')} "
          f"({_f(m['expectancy_r'], '{:+.2f}R')}) after costs | PF {_f(m['profit_factor'])}")
    print(f"Net ₹{m['net_pnl']:,.0f} | cumulative {m['cumulative_r']:+.1f}R | max drawdown ₹{m['max_drawdown_inr']:,.0f} | "
          f"charges ₹{m['total_charges']:,.0f} | slippage ₹{m['total_slippage']:,.0f} | rule adherence "
          f"{_f(r['adherence_pct'], '{:.0f}%')}")
    for title, key in (("By entry time", "by_time"), ("By symbol", "by_symbol"), ("By sector", "by_sector"),
                       ("By setup", "by_setup"), ("By strategy version", "by_version"), ("Paper vs live", "by_mode")):
        if r[key]:
            print(f"\n{title}")
            for k, s in r[key].items():
                print(f"  {k:<26} {s['trades']:>3} trades  win {_f(s['win_rate_pct'], '{:5.1f}%')}  "
                      f"net ₹{s['net_pnl']:>7,.0f}  {_f(s['expectancy_r'], '{:+.2f}R')}")
    if r["mistakes"]:
        print("\nRule breaks and mistakes")
        for k, e in sorted(r["mistakes"].items(), key=lambda kv: kv[1]["net_pnl"]):
            print(f"  {k:<20} {e['trades']:>3} trade(s)  net ₹{e['net_pnl']:>7,.0f}")
    st = r["setups"]
    print(f"\nSetups: {', '.join(f'{k} {v}' for k, v in sorted(st['by_status'].items()))} | decisions "
          + ", ".join(f"{k} {v}" for k, v in sorted(st["decisions"].items())))
    if st["skip_reasons"]:
        print("  Skip reasons: " + "; ".join(f"{k} ({v})" for k, v in st["skip_reasons"].items()))
    if r["skipped_replay"] == []:
        print("\nNo skipped or missed setups to replay.")
    elif r["skipped_replay"] is not None:
        filled = [x for x in r["skipped_replay"] if x["result"] == "filled"]
        print(f"\nSkipped setups replayed on their bars: {len(filled)} would have filled, net "
              f"₹{sum(x['net_pnl'] for x in filled):,.0f} ({sum(x['r_multiple'] or 0 for x in filled):+.1f}R)")
        for x in r["skipped_replay"]:
            extra = (f"{x['exit_reason']} net ₹{x['net_pnl']:,.0f} {_f(x['r_multiple'], '{:+.2f}R')}"
                     if x["result"] == "filled" else x["result"])
            print(f"  {x['setup_id']:<32} {x['decision']:<8} {extra}  (reason: {x['reason']})")
    b = r["backtest"]
    if b:
        print(f"\nBacktest {b['strategy_version']}: {_f(b['backtest_expectancy_r'], '{:+.2f}R')} per trade | paper, same "
              f"version: {b['paper_trades_same_version']} trades, {_f(b['paper_expectancy_r'], '{:+.2f}R')}")
    print(f"\nPILOT READINESS: {'READY FOR A DECISION' if r['ready'] else 'NOT READY'}")
    for g in r["readiness"]:
        print(f"  {g['gate']:<20} {g['value']:<34} {g['status']}")
    for n in r["notes"]:
        print(f"Note: {n}")
    print("\n_Educational analysis, not investment advice. Nothing here places an order._")


def print_status(s: dict) -> None:
    b = s["breaker"]
    print(f"STATUS {s['now']:%Y-%m-%d %H:%M} IST | trades today {s['trades_today']} / {s['max_trades']} | "
          f"breaker {b['status']}, allowed risk ₹{b['allowed_risk']:,.0f}")
    for p in b["periods"]:
        print(f"  {p['period']:<6} realised ₹{p['realised_pnl']:,.0f}, room ₹{p['room']:,.0f} of ₹{p['limit']:,.0f}")
    if s["open"]:
        print("Open trades")
        for r in s["open"]:
            print(f"  {r['trade_id']} {r['mode']} {r['symbol']} {r['qty']} @ {r['entry']} stop {r['stop']} "
                  f"target {r['target']} (since {r['date']} {r['time']})")
    else:
        print("No open trades: flat.")
    if s["undecided_setups"]:
        print(f"Setups today without a decision: {', '.join(s['undecided_setups'])} (take, skip or skip --missed)")
    for w in s["warnings"]:
        print(f"WARNING: {w}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="paper.py", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--journal-dir", help="default INTRADAY_JOURNAL_DIR or ~/.intraday-desk")
    common.add_argument("--capital", type=float, default=25_000.0)
    common.add_argument("--risk-amt", type=float, default=100.0)
    common.add_argument("--min-rr", type=float, default=2.0)
    common.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("take", parents=[common], help="open a trade from a logged setup (runs the pilot gate)")
    t.add_argument("setup_id")
    t.add_argument("--fill", type=float, required=True, help="your actual (or paper) fill price")
    t.add_argument("--time", required=True, help="fill time HH:MM IST")
    t.add_argument("--qty", type=int, help="default: the planned quantity")
    t.add_argument("--date", help="default: the setup's date")
    t.add_argument("--mode", choices=("paper", "live"), default="paper")
    t.add_argument("--override", help="take it despite a gate BLOCK; the reason is logged as a rule break")
    t.add_argument("--notes", default="")
    t.add_argument("--chart", default="", help="screenshot path or chart link")
    k = sub.add_parser("skip", parents=[common], help="record that you passed on a setup")
    k.add_argument("setup_id")
    k.add_argument("--reason", required=True)
    k.add_argument("--missed", action="store_true", help="you meant to take it but were not there in time")
    c = sub.add_parser("close", parents=[common], help="record the exit of a trade")
    c.add_argument("trade_id")
    c.add_argument("--exit", type=float, required=True)
    c.add_argument("--time", required=True)
    c.add_argument("--reason", required=True, choices=EXIT_REASONS)
    c.add_argument("--date", help="default: the entry date")
    c.add_argument("--mistake", default="", help="your own tags, ';'-separated (fomo;moved-stop)")
    c.add_argument("--notes", default="")
    c.add_argument("--chart", default="")
    s = sub.add_parser("status", parents=[common], help="open trades, trades today, breaker room")
    s.add_argument("--now", help="'YYYY-MM-DD HH:MM' (default now, IST)")
    r = sub.add_parser("report", parents=[common], help="dashboard and pilot readiness")
    r.add_argument("--mode", choices=("paper", "live", "all"), default="paper")
    r.add_argument("--bars-dir", help="5-minute CSV folder: replay skipped setups on their bars")
    r.add_argument("--backtest", help="intraday.py run --json output to compare with")
    ls = sub.add_parser("setups", parents=[common], help="list logged setups")
    ls.add_argument("--date")
    return p


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    try:
        folder = journal_dir(a.journal_dir)
        pilot = Pilot(capital=a.capital, risk_amt=a.risk_amt, min_rr=a.min_rr)
        if a.cmd == "take":
            res = take(folder, a.setup_id, a.fill, a.time, pilot, a.qty,
                       date.fromisoformat(a.date) if a.date else None, a.mode, a.override, a.notes, a.chart)
            if a.json:
                print(json.dumps(ib.bt.clean(res), indent=2))
            else:
                disc._print_gate(res["gate"], a.setup_id)
                print(f"(Charges given to the gate include an exit-slippage allowance of "
                      f"{pilot.cfg.slippage_bps:g} bps: ₹{res['gate_costs']:,.2f} in all.)")
                if res["taken"]:
                    print(f"\nRecorded {res['trade_id']} ({a.mode}). Realised risk ₹{res['realised_risk']:,.0f}."
                          + (f" Rule breaks: {', '.join(res['rule_breaks'])}." if res["rule_breaks"] else ""))
                else:
                    print("\nNOT recorded: the gate blocked it. Skip the setup, or --override \"reason\" "
                          "(logged as a rule break).")
            return 0 if res["taken"] else 3
        if a.cmd == "skip":
            res = skip(folder, a.setup_id, a.reason, a.missed)
            print(json.dumps(res) if a.json else f"{res['setup_id']}: {res['decision']}")
            return 0
        if a.cmd == "close":
            res = close(folder, a.trade_id, a.exit, a.time, a.reason, pilot,
                        date.fromisoformat(a.date) if a.date else None, a.mistake, a.notes, a.chart)
            if a.json:
                print(json.dumps(ib.bt.clean(res), indent=2))
            else:
                print(f"{res['trade_id']} closed: gross ₹{res['gross_pnl']:,.2f}, charges ₹{res['charges']:,.2f}, "
                      f"net ₹{res['net_pnl']:,.2f} ({_f(res['r_multiple'], '{:+.2f}R')}), slippage vs plan "
                      f"₹{res['slippage']:,.2f}" + (f" | rule breaks: {', '.join(res['rule_breaks'])}"
                                                    if res["rule_breaks"] else ""))
            return 0
        if a.cmd == "status":
            now = ta.parse_ts(a.now) if a.now else datetime.now(ta.IST).replace(tzinfo=None, microsecond=0)
            res = status(folder, pilot, now)
            if a.json:
                print(json.dumps(ib.bt.clean(res), indent=2))
            else:
                print_status(res)
            return 0
        if a.cmd == "report":
            res = report(folder, pilot, a.mode, a.bars_dir, a.backtest)
            if a.json:
                print(json.dumps(ib.bt.clean(res), indent=2))
            else:
                print_report(res)
            return 0
        if a.cmd == "setups":
            rows = [s for s in read_rows(folder / "setups.csv") if not a.date or s["date"] == a.date]
            if a.json:
                print(json.dumps(rows, indent=2))
            else:
                for s in rows:
                    print(f"{s['setup_id']:<32} {s['status']:<5} buy-stop {s['entry']} stop {s['stop']} target "
                          f"{s['target']} qty {s['qty']} R:R {s['rr_after_costs']} | {s['decision'] or 'undecided'}"
                          + (f" ({s['held_reason']})" if s["held_reason"] else ""))
            return 0
        return 2
    except (PaperError, ib.IntradayError, ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
