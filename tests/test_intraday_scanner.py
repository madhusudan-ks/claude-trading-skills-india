"""Intraday scanner (intraday-scanner/scan.py): freshness, exclusions, ranking and setup state."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

from _load import load
from test_backtest_intraday import cfg, write_bars
from test_vwap_retest import HIGH, LOW, MAIN, ORH_ONLY, TODAY, index_rows, stock

sc = load("intraday-scanner", "scan")
ib = sc.ib


def at(hhmm, sec=30):
    return datetime.combine(TODAY, datetime.strptime(hhmm, "%H:%M").time()) + timedelta(seconds=sec)


class Folder:
    def __init__(self, market=True, sector=True):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        write_bars(os.path.join(d, "AAA-5minute.csv"), stock(MAIN))
        write_bars(os.path.join(d, "BBB-5minute.csv"), stock({}, rest=LOW, vol=1500))
        stale = [r for r in stock({}, rest=LOW) if r["date"] <= at("09:20", 0)]
        write_bars(os.path.join(d, "CCC-5minute.csv"), stale)
        if market:
            write_bars(os.path.join(d, "NIFTY 50-5minute.csv"), index_rows(+1))
        if sector:
            write_bars(os.path.join(d, "NIFTY IT-5minute.csv"), index_rows(+1, 30000))
        self.watch = [{"symbol": "AAA", "sector": "NIFTY IT", "note": ""},
                      {"symbol": "BBB", "sector": "NIFTY IT", "note": ""},
                      {"symbol": "CCC", "sector": None, "note": ""},
                      {"symbol": "DDD", "sector": None, "note": ""}]
        self.dir = d

    def __enter__(self):
        return self

    def __exit__(self, *e):
        self.tmp.cleanup()


def run_scan(f, now, **kw):
    kw.setdefault("min_traded_cr", 0.5)
    kw.setdefault("params", ORH_ONLY)
    return sc.scan(f.dir, f.watch, now, **kw)


class TestScan(unittest.TestCase):
    def test_ready_setup_matches_the_backtest(self):
        with Folder() as f:
            r = run_scan(f, at("09:50"), cfg=cfg())
            aaa = next(c for c in r["candidates"] if c["symbol"] == "AAA")
            self.assertEqual(aaa["status"], "READY", aaa["setup"])
            t = ib.run({"AAA": stock(MAIN)}, ib.make_strategy("vwap-retest", ORH_ONLY), cfg())["trades"][0]
            self.assertEqual(aaa["order"]["buy_stop"], t["entry_price"])
            self.assertAlmostEqual(aaa["order"]["stop"], t["stop"])
            self.assertEqual(aaa["order"]["qty"], t["qty"])
            self.assertEqual(aaa["order"]["valid_for_bar"], at("09:50", 0))
            self.assertEqual(r["as_of"], at("09:50", 0))

    def test_reward_risk_after_costs_holds_the_setup(self):
        with Folder() as f:
            aaa = next(c for c in run_scan(f, at("09:50"))["candidates"] if c["symbol"] == "AAA")
            self.assertEqual(aaa["status"], "HELD")
            self.assertIn("after costs is under 2:1", aaa["setup"])

    def test_forming_bar_is_ignored(self):
        with Folder() as f:
            r = run_scan(f, at("09:52"), cfg=cfg())                 # the 09:50 bar is still forming
            self.assertEqual(r["as_of"], at("09:50", 0))
            aaa = next(c for c in r["candidates"] if c["symbol"] == "AAA")
            self.assertEqual(aaa["status"], "READY")

    def test_stale_and_missing_are_excluded_not_scored(self):
        with Folder() as f:
            r = run_scan(f, at("09:50"))
            ex = {e["symbol"]: e["reason"] for e in r["excluded"]}
            self.assertIn("stale", ex["CCC"])
            self.assertEqual(ex["DDD"], "no data file")
            self.assertNotIn("CCC", [c["symbol"] for c in r["candidates"]])

    def test_before_the_first_bar_closes(self):
        with Folder() as f:
            r = run_scan(f, at("09:17"))
            self.assertEqual(r["candidates"], [])
            self.assertTrue(all("first 5-minute bar" in e["reason"] or e["reason"] == "no data file"
                                for e in r["excluded"]))

    def test_liquidity_price_spread_and_exclusion_filters(self):
        with Folder() as f:
            ex = {e["symbol"]: e["reason"] for e in sc.scan(f.dir, f.watch, at("09:50"))["excluded"]}
            self.assertIn("traded value", ex["AAA"])                     # default ₹25 cr floor
            ex = {e["symbol"]: e["reason"] for e in run_scan(f, at("09:50"), min_price=150)["excluded"]}
            self.assertIn("price", ex["AAA"])
            r = run_scan(f, at("09:50"), spreads={"AAA": {"spread_pct": 0.3}}, exclude={"BBB"})
            ex = {e["symbol"]: e["reason"] for e in r["excluded"]}
            self.assertIn("spread", ex["AAA"])
            self.assertIn("exclusion list", ex["BBB"])

    def test_stale_quote_holds_ready(self):
        with Folder() as f:
            r = run_scan(f, at("09:50"), cfg=cfg(), spreads={"AAA": {"spread_pct": None, "stale": True}})
            aaa = next(c for c in r["candidates"] if c["symbol"] == "AAA")
            self.assertEqual(aaa["status"], "HELD")
            self.assertIn("quote older than 2 minutes", aaa["setup"])

    def test_market_not_checked_holds_ready(self):
        with Folder(market=False) as f:
            r = run_scan(f, at("09:50"), cfg=cfg())
            aaa = next(c for c in r["candidates"] if c["symbol"] == "AAA")
            self.assertEqual(aaa["status"], "HELD")
            self.assertIn("NIFTY not checked", aaa["setup"])
            self.assertTrue(any("NIFTY direction NOT checked" in n for n in r["notes"]))
            r = run_scan(f, at("09:50"), cfg=cfg(), need_market=False)
            self.assertEqual(next(c for c in r["candidates"] if c["symbol"] == "AAA")["status"], "READY")

    def test_sector_not_checked_holds_ready(self):
        with Folder(sector=False) as f:
            aaa = next(c for c in run_scan(f, at("09:50"), cfg=cfg())["candidates"] if c["symbol"] == "AAA")
            self.assertEqual(aaa["status"], "HELD")
            self.assertIn("sector not checked", aaa["setup"])

    def test_ranking_and_states(self):
        with Folder() as f:
            r = run_scan(f, at("09:40"))
            syms = [c["symbol"] for c in r["candidates"]]
            self.assertEqual(syms[0], "AAA")                               # higher RVOL and strength
            states = {c["symbol"]: c["status"] for c in r["candidates"]}
            self.assertEqual(states["AAA"], "SETUP")
            self.assertEqual(states["BBB"], "WATCH")
            self.assertTrue(all(0 <= c["score"] <= 100 for c in r["candidates"]))

    def test_done_after_the_buy_stop_would_have_filled(self):
        with Folder() as f:
            aaa = next(c for c in run_scan(f, at("10:05"), cfg=cfg())["candidates"] if c["symbol"] == "AAA")
            self.assertEqual(aaa["status"], "DONE")
            self.assertIn("09:50", aaa["setup"])

    def test_ranks(self):
        self.assertEqual(sc.ranks([1, 2, 3]), [0.0, 0.5, 1.0])
        self.assertEqual(sc.ranks([None, 2]), [0.0, 0.0])
        self.assertEqual(sc.ranks([5]), [1.0])


class FakeClient:
    """Stands in for KiteClient: instruments, candles for today, quotes. Read-only, like the real one."""

    def __init__(self, rows_by_token):
        self.rows, self.calls = rows_by_token, []

    def instruments_csv(self, exchange="NSE"):
        lines = ["instrument_token,tradingsymbol,name,exchange,instrument_type,segment,tick_size"]
        for tok, (sym, seg, _) in self.rows.items():
            lines.append(f"{tok},{sym},{sym},NSE,{'EQ' if seg == 'NSE' else 'EQ'},{seg},0.05")
        return "\n".join(lines)

    def candles(self, token, interval, start, end):
        self.calls.append(("candles", token))
        rows = self.rows[token][2]
        return [[r["date"].strftime("%Y-%m-%dT%H:%M:%S+0530"), r["open"], r["high"], r["low"], r["close"],
                 int(r["volume"])] for r in rows if start <= r["date"] <= end]

    def quote(self, names):
        self.calls.append(("quote", tuple(names)))
        return {n: {"timestamp": f"{TODAY} 09:51:50", "last_price": 100.9,
                    "depth": {"buy": [{"price": 100.85}], "sell": [{"price": 100.9}]}} for n in names}


class TestRefreshAndCli(unittest.TestCase):
    def test_refresh_merges_today_and_reads_quotes(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as kdir:
            full = stock(MAIN)
            write_bars(os.path.join(tmp, "AAA-5minute.csv"), [r for r in full if r["date"].date() < TODAY])
            fake = FakeClient({1: ("AAA", "NSE", full), 2: ("NIFTY 50", "INDICES", index_rows(+1))})
            with mock.patch.dict(os.environ, {"KITE_DATA_DIR": kdir}):
                spreads, notes = sc.refresh(["NIFTY 50", "AAA"], tmp, at("09:52"), client=fake, quotes_for=["AAA"])
            rows = ib.ta.load_csv(os.path.join(tmp, "AAA-5minute.csv"))
            self.assertEqual(rows[-1]["date"], at("09:45", 0))             # the forming 09:50 bar was not saved
            self.assertTrue(os.path.exists(os.path.join(tmp, "NIFTY 50-5minute.csv")))
            self.assertAlmostEqual(spreads["AAA"]["spread_pct"], 0.05 / 100.875 * 100)
            self.assertIn(("quote", ("NSE:AAA",)), fake.calls)

    def test_old_quote_is_not_used(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as kdir:
            fake = FakeClient({1: ("AAA", "NSE", stock(MAIN))})
            with mock.patch.dict(os.environ, {"KITE_DATA_DIR": kdir}):
                spreads, _ = sc.refresh(["AAA"], tmp, at("10:30"), client=fake, quotes_for=["AAA"])
            self.assertIsNone(spreads["AAA"]["spread_pct"])

    def test_cli_text_and_json(self):
        with Folder() as f:
            wl = os.path.join(f.dir, "watchlist.csv")
            with open(wl, "w", encoding="utf-8") as fh:
                fh.write("symbol,sector,note\nAAA,NIFTY IT,\nBBB,NIFTY IT,\nCCC,,\n")
            base = ["--dir", f.dir, "--watchlist", wl, "--now", f"{TODAY} 09:50:30", "--min-traded-cr", "0.5",
                    "--params", "use_pdh=0", "use_swing=0"]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(sc.main(base + ["--min-rr", "0"]), 0)
            text = out.getvalue()
            self.assertIn("data as of 09:50", text)
            self.assertIn("READY", text)
            self.assertIn("Excluded", text)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(sc.main(base + ["--json"]), 0)
            js = json.loads(out.getvalue())
            self.assertEqual(js["shortlist"][0]["symbol"], "AAA")
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(sc.main(["--dir", f.dir, "--watchlist", "nope.csv"]), 2)
            self.assertIn("watchlist not found", err.getvalue())


if __name__ == "__main__":
    unittest.main()
