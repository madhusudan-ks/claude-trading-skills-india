#!/usr/bin/env python3
"""Intraday scanner for an NSE watchlist on 5-minute bars: a ranked shortlist and each stock's setup state.

Zero dependencies (Python 3.10+ stdlib). Re-uses backtest-lab/intraday.py (the vwap-retest rules, the
pilot sizing, the 15-minute / NIFTY / sector context) so the scanner and the backtest read a setup the
same way, technical-analysis/ta.py (data checks) and broker-integration/kite_data.py (--refresh).

Nothing here places an order. A READY line is a plan for you to check and place by hand.

Freshness rules (never guess)
  * Only bars that had CLOSED by --now count: a forming bar is left out.
  * A stock with no closed bar today, a stale feed (market open and the last bar closed over two bars
    ago) or data the backtest would refuse is EXCLUDED and listed with the reason, not scored.
  * NIFTY and sector direction come from their own 5-minute files and pass the same checks. When one
    is missing or stale it is shown as "not checked" and READY setups are held back, unless you pass
    --no-market / --no-sector.

Examples
  python3 scan.py --dir ~/.kite/data --watchlist watchlist.csv
  python3 scan.py --dir ~/.kite/data --watchlist watchlist.csv --refresh --log     # log setups for paper.py
  python3 scan.py --dir ~/.kite/data --watchlist watchlist.csv --refresh          # fetch today's bars + quotes
  python3 scan.py --dir data --watchlist watchlist.csv --now "2026-12-10 10:36" --json
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

SKILLS_DIR = Path(__file__).resolve().parents[2]


def _sibling(skill: str, script: str):
    name = f"_intraday_scanner_dep_{script}"
    if name in sys.modules:
        return sys.modules[name]
    path = SKILLS_DIR / skill / "scripts" / f"{script}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ib = _sibling("backtest-lab", "intraday")
ta = ib.ta
MARKET = "NIFTY 50"
WEIGHTS = {"rvol": 0.30, "strength": 0.25, "vwap": 0.15, "ema": 0.15, "liquidity": 0.15}
DISCLAIMER = "_Educational analysis, not investment advice. Nothing here places an order._"


class ScanError(ValueError):
    pass


def parse_now(text: str | None) -> datetime:
    if not text:
        return datetime.now(ta.IST).replace(tzinfo=None, microsecond=0)
    try:
        return ta.parse_ts(text)
    except ValueError:
        raise ScanError(f"--now {text!r}: use 'YYYY-MM-DD HH:MM'") from None


# ---------------------------------------------------------------------------
# Freshness
# ---------------------------------------------------------------------------
def closed_bars(rows: list, now: datetime) -> tuple[list, int]:
    """Bars that had closed by `now`; also how many were still forming (or later than now)."""
    iv = ta.bar_interval(rows) or 5
    keep = [r for r in rows if r["date"] + timedelta(minutes=iv) <= now]
    return keep, len(rows) - len(keep)


def freshness(rows: list, now: datetime, name: str) -> tuple[list | None, str | None, dict | None]:
    """(closed rows, exclusion reason or None, check). A reason means: do not score this one."""
    if not rows:
        return None, "no data file", None
    rows, _ = closed_bars(rows, now)
    if not rows or rows[-1]["date"].date() != now.date():
        if now.time() < datetime.strptime("09:20", "%H:%M").time():
            return None, "no closed bar today yet (the first 5-minute bar closes at 09:20)", None
        last = f"; last bar {rows[-1]['date']:%Y-%m-%d %H:%M}" if rows else ""
        return None, f"no closed bar today{last}: refresh the data", None
    check = ta.check_intraday(rows, now=now)
    fatal = [i for i in check["issues"] if i["kind"] in ib.FATAL_ISSUES or i["kind"] == "stale"]
    if fatal:
        return None, " ".join(f"[{i['kind']}] {i['detail']}" for i in fatal), check
    return rows, None, check


# ---------------------------------------------------------------------------
# Kite refresh (read-only)
# ---------------------------------------------------------------------------
def refresh(names: list, folder: Path, now: datetime, client=None, kd=None, quotes_for=None) -> tuple[dict, list]:
    """Fetch today's 5-minute bars for every name into folder/NAME-5minute.csv, plus quotes for
    `quotes_for` stocks. Returns ({symbol: spread dict}, notes)."""
    kd = kd or _sibling("broker-integration", "kite_data")
    if client is None:
        client, _ = kd._client()
    rows = kd.instruments(client)
    notes = []
    for name in names:
        try:
            tok, row = kd.find_token(rows, name)
        except kd.KiteError as e:
            notes.append(f"Refresh skipped {name}: {e}")
            continue
        res = kd.fetch_history(client, tok, "5minute", now.date(), now.date(), now=now)
        path = Path(folder) / f"{row['tradingsymbol']}-5minute.csv"
        old = ta.load_csv(str(path)) if path.exists() else []
        kd.write_csv(kd.merge(old, res["rows"]), path)
        if len(old) < 75 * 10:
            notes.append(f"{name}: under 10 sessions of history in {path.name}; run kite_data.py history "
                         "first or RVOL stays empty.")
    spreads = {}
    if quotes_for:
        data = client.quote([f"NSE:{s}" for s in quotes_for])
        for s in quotes_for:
            sp = kd.spread(data.get(f"NSE:{s}"))
            if sp["timestamp"] and now - sp["timestamp"] > timedelta(minutes=2):
                sp["spread_pct"], sp["stale"] = None, True
            spreads[s] = sp
    return spreads, notes


# ---------------------------------------------------------------------------
# Features and ranking
# ---------------------------------------------------------------------------
def avg_traded_cr(rows: list, today: date, days: int = 20) -> float | None:
    vals = [sum(rows[i]["close"] * rows[i]["volume"] for i in idx) / 1e7
            for d, idx in ta.sessions(rows) if d < today]
    vals = vals[-days:]
    return sum(vals) / len(vals) if len(vals) >= 5 else None


def pct(a, b):
    return None if a is None or b in (None, 0) else (a / b - 1) * 100


def features(rows: list, snap: dict, now: datetime) -> dict:
    v = snap["view"]
    today = v.ts.date()
    opens = v.today("open")
    c = v("close")
    e9, e20, c9, c20 = v("ema9"), v("ema20"), v("c15_ema9"), v("c15_ema20")
    mkt_move = pct(v("mkt_close"), v("mkt_open"))
    move_open = pct(c, opens[0] if opens else None)
    return {"as_of": v.closes_at, "price": c, "close": c, "ema9": e9, "ema20": e20, "rsi": v("rsi"),
            "atr": v("atr"), "pct_prev_close": pct(c, v("pdc")), "pct_open": move_open,
            "vs_nifty": None if move_open is None or mkt_move is None else move_open - mkt_move,
            "vwap": v("vwap"), "vwap_pct": pct(c, v("vwap")), "rvol": v("rvol"),
            "ema5": None if e9 is None or e20 is None else e9 > e20,
            "ema15": None if c9 is None or c20 is None else c9 > c20,
            "atr_pct": None if v("atr") is None else v("atr") / c * 100,
            "traded_cr": avg_traded_cr(rows, today), "market_ok": v("mkt_ok"), "sector_ok": v("sec_ok")}


def ranks(vals: list) -> list:
    """0..1 percentile rank, None ranks lowest."""
    n = len(vals)
    if n == 1:
        return [1.0 if vals[0] is not None else 0.0]
    out = []
    for x in vals:
        if x is None:
            out.append(0.0)
            continue
        below = sum(1 for y in vals if y is not None and y < x)
        same = sum(1 for y in vals if y is not None and y == x) - 1
        out.append((below + 0.5 * same) / (n - 1))
    return out


def score(cands: list) -> None:
    f = [c["features"] for c in cands]
    strength = [x["vs_nifty"] if x["vs_nifty"] is not None else x["pct_open"] for x in f]
    parts = {"rvol": ranks([x["rvol"] for x in f]), "strength": ranks(strength),
             "vwap": ranks([x["vwap_pct"] for x in f]),
             "ema": [((x["ema5"] is True) + (x["ema15"] is True)) / 2 for x in f],
             "liquidity": ranks([x["traded_cr"] for x in f])}
    for k, c in enumerate(cands):
        c["score_parts"] = {p: parts[p][k] for p in WEIGHTS}
        c["score"] = 100 * sum(WEIGHTS[p] * parts[p][k] for p in WEIGHTS)


# ---------------------------------------------------------------------------
# Setup state in words
# ---------------------------------------------------------------------------
def describe(snap: dict, f: dict, cfg, gates: dict) -> tuple[str, str, dict | None]:
    """(status, text, order plan or None). status: READY, HELD, SETUP, WATCH, DONE."""
    st, sig, plan = snap["state"], snap["signal"], snap["plan"]
    phase = st.get("phase")
    if phase == "done":
        e = (snap.get("entered_today") or [{}])[0]
        when = f" at {e['time']:%H:%M} ({e['entry']:.2f})" if e.get("time") else ""
        return "DONE", (f"the setup's buy-stop would already have filled today{when}: one entry per stock per "
                        "day, as in the backtest"), None
    if sig and not sig.get("blocked"):
        rr = plan["rr"] if plan and plan.get("qty") else None
        order = {"buy_stop": sig["level"], "stop": sig["stop"], "target": sig["target"],
                 "qty": plan["qty"] if plan else 0, "rr_after_costs": rr,
                 "risk_inr": plan.get("risk_inr") if plan else None, "valid_for_bar": snap["next_bar"],
                 "setup": sig["setup"], "info": sig.get("info")}
        why = []
        if not snap["window_open"]:
            why.append("outside the entry window")
        if not plan or not plan.get("qty"):
            why.append("no share count fits the ₹ risk and exposure caps")
        elif cfg.min_rr is not None and rr < cfg.min_rr:
            why.append(f"R:R {rr:.2f}:1 after costs is under {cfg.min_rr:g}:1")
        why += [g for g, ok in gates.items() if not ok]
        text = (f"buy-stop {sig['level']:.2f} for the {snap['next_bar']:%H:%M} bar only, stop {sig['stop']:.2f}, "
                f"target {sig['target']:.2f}, qty {order['qty']}"
                + (f", R:R {rr:.2f}:1 after costs" if rr is not None else ""))
        if why:
            return "HELD", text + " | held: " + "; ".join(why), order
        return "READY", text, order
    if sig and sig.get("blocked"):
        order = {"buy_stop": sig["level"], "stop": sig["stop"], "target": sig["target"],
                 "qty": plan["qty"] if plan else 0, "rr_after_costs": plan.get("rr") if plan else None,
                 "risk_inr": plan.get("risk_inr") if plan else None, "valid_for_bar": snap["next_bar"],
                 "setup": sig["setup"], "info": sig.get("info")}
        return "HELD", f"setup confirmed but {sig['blocked']}: {sig.get('blocked_detail', '')}", order
    if phase == "broken":
        left = st["retest_bars"] - st["since"]
        return "SETUP", (f"broke {st['kind']} {st['level']:.2f} at {st['break_ts']:%H:%M}; waiting for a retest "
                         f"({left} bar(s) left)"), None
    if phase == "retested":
        return "SETUP", (f"retested {st['kind']} {st['level']:.2f} at {st['retest_ts']:%H:%M} (low "
                         f"{st['retest_low']:.2f}); waiting for a green confirmation candle"), None
    above = []
    v = snap["view"]
    if v("pdh") is not None:
        above.append(("previous-day high", v("pdh")))
    if st.get("orh") is not None:
        above.append(("opening-range high", st["orh"]))
    if st.get("swing") is not None:
        above.append(("swing high", st["swing"]))
    above = [(n, lv) for n, lv in above if lv > f["price"]]
    text = ("watching " + ", ".join(f"{n} {lv:.2f}" for n, lv in sorted(above, key=lambda x: x[1])[:2])
            if above else "no resistance level above price to break")
    if st.get("last"):
        text += f" | last: {st['last']}"
    return "WATCH", text, None


# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------
def scan(folder, watchlist: list, now: datetime, cfg=None, params=None, market_csv=None, sector_dir=None,
         min_traded_cr: float = 25.0, min_price: float = 50.0, max_spread_pct: float = 0.10,
         exclude: set | None = None, spreads: dict | None = None, need_market: bool = True,
         need_sector: bool = True, top: int = 5) -> dict:
    cfg = cfg or ib.Config()
    folder = Path(folder).expanduser()
    exclude = exclude or set()
    spreads = spreads or {}
    notes, excluded, cands = [], [], []

    def load_fresh(path, name, index=False):
        if not path:
            return None, "no data file"
        try:
            rows = ib.load_index(path, name)[0] if index else ib.prepare(ta.load_csv(str(path)), name)[0]
        except (ValueError, OSError) as e:
            return None, str(e)
        rows, why, _ = freshness(rows, now, name)
        return rows, why

    mpath = Path(market_csv).expanduser() if market_csv else ib.find_index_file(folder, MARKET)
    market, mwhy = load_fresh(mpath, MARKET, index=True)
    market_status = {"checked": market is not None, "reason": mwhy, "file": mpath.name if mpath else None}
    sec_cache: dict = {}
    for w in watchlist:
        sym = w["symbol"]
        if sym in exclude:
            excluded.append({"symbol": sym, "reason": "on the exclusion list (ASM/GSM or your own)"})
            continue
        path = ib.find_index_file(folder, sym)
        rows, why = load_fresh(path, sym)
        if why:
            excluded.append({"symbol": sym, "reason": why})
            continue
        sec_rows, sec_why = None, None
        if w.get("sector"):
            if w["sector"] not in sec_cache:
                sec_cache[w["sector"]] = load_fresh(ib.find_index_file(sector_dir or folder, w["sector"]),
                                                    w["sector"], index=True)
            sec_rows, sec_why = sec_cache[w["sector"]]
        else:
            sec_why = "no sector in the watchlist"
        eng = ib.Engine({sym: rows}, ib.make_strategy("vwap-retest", params or {}), cfg,
                        market=market, sectors={sym: sec_rows} if sec_rows else None)
        snap = eng.snapshot(sym)
        f = features(rows, snap, now)
        quote = spreads.get(sym) or {}
        f["spread_pct"] = quote.get("spread_pct")
        f["quote_stale"] = bool(quote.get("stale"))
        f["sector"] = w.get("sector")
        f["sector_checked"] = sec_rows is not None
        f["sector_reason"] = sec_why
        if f["price"] < min_price:
            excluded.append({"symbol": sym, "reason": f"price {f['price']:.2f} under ₹{min_price:g}"})
            continue
        if f["traded_cr"] is None:
            excluded.append({"symbol": sym, "reason": "under 5 earlier sessions: no traded-value baseline"})
            continue
        if f["traded_cr"] < min_traded_cr:
            excluded.append({"symbol": sym, "reason": f"average traded value ₹{f['traded_cr']:.1f} cr under "
                                                      f"₹{min_traded_cr:g} cr"})
            continue
        if f["spread_pct"] is not None and f["spread_pct"] > max_spread_pct:
            excluded.append({"symbol": sym, "reason": f"spread {f['spread_pct']:.3f}% over {max_spread_pct:g}%"})
            continue
        gates = {"NIFTY not checked": market is not None or not need_market,
                 "sector not checked": sec_rows is not None or not need_sector,
                 "spread unknown (quote older than 2 minutes)": not f["quote_stale"]}
        status, text, order = describe(snap, f, cfg, gates)
        cands.append({"symbol": sym, "note": w.get("note", ""), "features": f, "status": status, "setup": text,
                      "order": order})
    if cands:
        score(cands)
    cands.sort(key=lambda c: (-c["score"], c["symbol"]))
    as_of = max((c["features"]["as_of"] for c in cands), default=None)
    if market is None:
        notes.append(f"NIFTY direction NOT checked: {mwhy}. Put '{MARKET}-5minute.csv' in the data folder "
                     "(kite_data.py history \"NIFTY 50\") or use --refresh." if need_market else
                     f"NIFTY direction not checked ({mwhy}); --no-market given.")
    if any(c["status"] == "READY" for c in cands):
        notes.append("READY is a plan, not an order. Before placing it by hand: run trading-discipline gate with "
                     "your journal, check news and corporate actions, and confirm the price on the broker screen.")
    return {"now": now, "as_of": as_of, "market": market_status,
            "market_now": _market_line(market, now), "candidates": cands, "shortlist": cands[:top],
            "excluded": excluded, "notes": notes, "weights": WEIGHTS,
            "filters": {"min_traded_cr": min_traded_cr, "min_price": min_price, "max_spread_pct": max_spread_pct},
            "config": cfg.describe()}


def _market_line(market, now):
    if not market:
        return None
    ic = ib.index_context(market, ta.bar_interval(market) or 5)
    a = ib.align_index([market[-1]["date"]], ta.bar_interval(market) or 5, ic, "m")
    return {"ok": a["m_ok"][0], "close": a["m_close"][0], "ema20_15m": a["m_ema20"][0], "open": a["m_open"][0],
            "as_of": market[-1]["date"] + timedelta(minutes=ta.bar_interval(market) or 5)}


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def _n(x, fmt="{:.2f}", none="-"):
    return none if x is None or (isinstance(x, float) and math.isnan(x)) else fmt.format(x)


def _yn(x):
    return "y" if x is True else "n" if x is False else "?"


def print_scan(r: dict, show_all: bool = False) -> None:
    asof = f"{r['as_of']:%H:%M}" if r["as_of"] else "n/a"
    print(f"INTRADAY SCAN | data as of {asof} (last closed 5-minute bar) | checked {r['now']:%Y-%m-%d %H:%M:%S} IST")
    m = r["market_now"]
    if m:
        state = "up" if m["ok"] else "not up" if m["ok"] is False else "unknown"
        print(f"NIFTY 50: {state} (15m close {_n(m['close'], '{:,.2f}')}, EMA20 {_n(m['ema20_15m'], '{:,.2f}')}, "
              f"open {_n(m['open'], '{:,.2f}')}; as of {m['as_of']:%H:%M})")
    else:
        print(f"NIFTY 50: NOT CHECKED ({r['market']['reason']})")
    rows = r["candidates"] if show_all else r["shortlist"]
    print(f"\n{'#':>2} {'Symbol':<12}{'Score':>6}{'Price':>10}{'%prev':>7}{'%open':>7}{'vsNIF':>7}{'VWAP%':>7}"
          f"{'RVOL':>6} {'EMA5/15':<8}{'ATR%':>6}{'₹cr/d':>8}{'Spread':>8}  Sector")
    for k, c in enumerate(rows, 1):
        f = c["features"]
        sec = (f["sector"] or "-") + ("" if f["sector_checked"] or not f["sector"] else " (not checked)")
        if f["sector_checked"]:
            sec += " up" if f["sector_ok"] else " not up" if f["sector_ok"] is False else " ?"
        print(f"{k:>2} {c['symbol']:<12}{c['score']:>6.0f}{f['price']:>10.2f}{_n(f['pct_prev_close'], '{:+.1f}'):>7}"
              f"{_n(f['pct_open'], '{:+.1f}'):>7}{_n(f['vs_nifty'], '{:+.1f}'):>7}{_n(f['vwap_pct'], '{:+.2f}'):>7}"
              f"{_n(f['rvol'], '{:.1f}'):>6} {_yn(f['ema5']) + '/' + _yn(f['ema15']):<8}{_n(f['atr_pct'], '{:.2f}'):>6}"
              f"{_n(f['traded_cr'], '{:,.0f}'):>8}{_n(f['spread_pct'], '{:.3f}%'):>8}  {sec}")
    print("\nSetups (vwap-retest rules, same code as the backtest)")
    for c in rows:
        print(f"  {c['symbol']:<12} {c['status']:<6} {c['setup']}")
    if r["excluded"]:
        print("\nExcluded (not scored)")
        for e in r["excluded"]:
            print(f"  {e['symbol']:<12} {e['reason']}")
    print(f"\nScore = " + " + ".join(f"{int(w * 100)}% {k}" for k, w in r["weights"].items())
          + " (ranks inside this scan; 'strength' is the move from today's open minus NIFTY's)")
    for n in r["notes"]:
        print(f"Note: {n}")
    print(f"\n{DISCLAIMER}")


def load_exclusions(path) -> set:
    if not path:
        return set()
    p = Path(path).expanduser()
    if not p.is_file():
        raise ScanError(f"exclusion file not found: {p}")
    out = set()
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        tok = line.split(",")[0].strip().upper()
        if tok and not tok.startswith("#") and tok != "SYMBOL":
            out.add(tok)
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="scan.py", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dir", required=True, help="folder of 5-minute CSVs (SYMBOL-5minute.csv, as kite_data.py writes)")
    p.add_argument("--watchlist", required=True, help="CSV: symbol, sector (index name such as NIFTY IT), note")
    p.add_argument("--market-csv", help=f"NIFTY 50 5-minute CSV (default '{MARKET}-5minute.csv' in --dir)")
    p.add_argument("--sector-dir", help="folder with sector index CSVs (default --dir)")
    p.add_argument("--now", help="scan as of this IST time, 'YYYY-MM-DD HH:MM' (default: now); later bars are ignored")
    p.add_argument("--refresh", action="store_true", help="fetch today's bars and quotes from Kite first (read-only)")
    p.add_argument("--exclude", help="file of symbols to leave out (ASM/GSM list, results today, your own)")
    p.add_argument("--min-traded-cr", type=float, default=25.0, help="average daily traded value floor, ₹ crore")
    p.add_argument("--min-price", type=float, default=50.0)
    p.add_argument("--max-spread-pct", type=float, default=0.10, help="when a quote is available")
    p.add_argument("--no-market", action="store_true", help="allow READY without a NIFTY check")
    p.add_argument("--no-sector", action="store_true", help="allow READY without a sector check")
    p.add_argument("--params", nargs="*", default=[], help="vwap-retest overrides, e.g. rvol_min=2")
    p.add_argument("--capital", type=float, default=25_000.0)
    p.add_argument("--risk-amt", type=float, default=100.0)
    p.add_argument("--min-rr", type=float, default=2.0)
    p.add_argument("--top", type=int, default=5)
    p.add_argument("--all", action="store_true", help="print every scored stock, not just the shortlist")
    p.add_argument("--log", action="store_true",
                   help="append READY/HELD setups to the paper journal (paper.py) and count this session")
    p.add_argument("--journal-dir", help="journal folder for --log (default INTRADAY_JOURNAL_DIR or ~/.intraday-desk)")
    p.add_argument("--json", action="store_true")
    return p


def main(argv=None, client=None) -> int:
    a = build_parser().parse_args(argv)
    try:
        now = parse_now(a.now)
        watch = ib.load_watchlist(a.watchlist)
        params = {}
        for it in a.params:
            if "=" not in it:
                raise ScanError(f"--params needs key=value, got {it!r}")
            k, v = it.split("=", 1)
            params[k] = v
        cfg = ib.Config(capital=a.capital, risk_amt=a.risk_amt, min_rr=a.min_rr)
        ib.make_strategy("vwap-retest", params)               # validate early
        spreads, rnotes = {}, []
        if a.refresh:
            names = [MARKET] + sorted({w["sector"] for w in watch if w["sector"]}) + [w["symbol"] for w in watch]
            spreads, rnotes = refresh(names, Path(a.dir).expanduser(), now, client=client,
                                      quotes_for=[w["symbol"] for w in watch])
        res = scan(a.dir, watch, now, cfg, params, a.market_csv, a.sector_dir, a.min_traded_cr, a.min_price,
                   a.max_spread_pct, load_exclusions(a.exclude), spreads, not a.no_market, not a.no_sector, a.top)
        res["notes"] = rnotes + res["notes"]
        if a.log:
            paper = _sibling("intraday-scanner", "paper")
            logged = paper.log_scan(res, paper.journal_dir(a.journal_dir), "kite-refresh" if a.refresh else "csv",
                                    ib.make_strategy("vwap-retest", params))
            res["logged_setups"] = logged["added"]
            res["notes"].append(f"Logged {len(logged['added'])} new setup(s) to {logged['setups_file']}"
                                + (f": {', '.join(logged['added'])}" if logged["added"] else "") + ".")
        if a.json:
            out = dict(res)
            for c in out["candidates"]:
                c.pop("view", None)
            print(json.dumps(ib.bt.clean(out), indent=2))
        else:
            print_scan(res, a.all)
        return 0
    except (ScanError, ib.IntradayError, ValueError, OSError) as e:          # PaperError is a ValueError
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Exception as e:                                    # Kite errors and the like: say so plainly
        if type(e).__name__ == "KiteError":
            print(f"error: {e}", file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    sys.exit(main())
