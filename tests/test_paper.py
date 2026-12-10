"""Paper-trading journal (intraday-scanner/paper.py): setup log, take/skip/close, status, report."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from _load import ROOT, load
from test_intraday_scanner import Folder, at
from test_vwap_retest import MAIN, ORH_ONLY, TODAY, stock

pp = load("intraday-scanner", "paper")
sc = load("intraday-scanner", "scan")
charges = load("trading-costs", "charges")
disc = load("trading-discipline", "discipline")
ib = pp.ib

SID = f"{TODAY:%Y%m%d}-AAA-orh-0945"


class Desk:
    """A data folder with the hand-built breakout-retest day, plus an empty journal folder."""

    def __init__(self, scan_min_rr="1.0"):
        self.f = Folder()
        self.j = tempfile.TemporaryDirectory()
        self.dir = Path(self.j.name)
        wl = os.path.join(self.f.dir, "watchlist.csv")
        with open(wl, "w", encoding="utf-8") as fh:
            fh.write("symbol,sector,note\nAAA,NIFTY IT,\nBBB,NIFTY IT,\n")
        self.scan_args = ["--dir", self.f.dir, "--watchlist", wl, "--min-traded-cr", "0.5", "--params",
                          "use_pdh=0", "use_swing=0", "--min-rr", scan_min_rr, "--log", "--journal-dir", self.j.name]

    def scan(self, hhmm="09:50"):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = sc.main(self.scan_args + ["--now", f"{TODAY} {hhmm}:30"])
        assert rc == 0, out.getvalue()
        return out.getvalue()

    def __enter__(self):
        return self

    def __exit__(self, *e):
        self.f.__exit__()
        self.j.cleanup()


def pilot(min_rr=1.2):
    return pp.Pilot(min_rr=min_rr)


class TestSetupLog(unittest.TestCase):
    def test_logs_once_and_counts_sessions(self):
        with Desk() as d:
            self.assertIn(SID, d.scan())
            d.scan()                                                  # same bar again: no duplicate
            rows = pp.read_rows(d.dir / "setups.csv")
            self.assertEqual([r["setup_id"] for r in rows], [SID])
            s = rows[0]
            self.assertEqual((s["status"], s["level_type"], s["level"], s["confirm_time"], s["valid_for_bar"]),
                             ("READY", "orh", "100.60", "09:45", "09:50"))
            self.assertEqual(s["data_as_of"], f"{TODAY} 09:50")
            self.assertEqual(s["strategy_version"],
                             ib.strategy_version(ib.make_strategy("vwap-retest", ORH_ONLY)))
            for k in ("vwap", "ema9", "ema20", "rvol", "atr", "rsi", "entry", "stop", "target", "qty", "risk_inr"):
                self.assertNotEqual(s[k], "", k)
            ses = pp.read_rows(d.dir / "sessions.csv")
            self.assertEqual((ses[0]["scans"], ses[0]["setups_logged"]), ("2", "1"))

    def test_held_setup_is_logged_with_reason(self):
        with Desk(scan_min_rr="2") as d:
            d.scan()
            s = pp.read_rows(d.dir / "setups.csv")[0]
            self.assertEqual(s["status"], "HELD")
            self.assertIn("after costs", s["held_reason"])

    def test_journal_folder_refused_inside_repo(self):
        with self.assertRaises(pp.PaperError):
            pp.journal_dir(str(ROOT / "journal"))


class TestTakeSkipClose(unittest.TestCase):
    def test_gate_blocks_then_override_is_a_rule_break(self):
        with Desk() as d:
            d.scan()
            res = pp.take(d.dir, SID, 100.85, "09:51", pilot(2.0))
            self.assertFalse(res["taken"])
            self.assertIn("target", res["gate"]["blocks"])
            self.assertEqual(pp.read_rows(d.dir / "journal.csv"), [])
            res = pp.take(d.dir, SID, 100.85, "09:51", pilot(2.0), override="testing the override")
            self.assertTrue(res["taken"])
            self.assertIn("gate-override", res["rule_breaks"])
            row = pp.read_rows(d.dir / "journal.csv")[0]
            self.assertEqual(row["gate_verdict"], "BLOCK")
            self.assertIn("override: testing the override", row["notes"])

    def test_clean_take_and_close_math(self):
        with Desk() as d:
            d.scan()
            res = pp.take(d.dir, SID, 100.85, "09:51", pilot())
            self.assertTrue(res["taken"], res["gate"]["items"])
            self.assertEqual(res["rule_breaks"], [])
            row = pp.read_rows(d.dir / "journal.csv")[0]
            qty = int(row["qty"])
            out = pp.close(d.dir, res["trade_id"], 101.40, "11:20", "manual", pilot())
            c = charges.calculate("intraday", 100.85, 101.40, qty, broker="zerodha")
            self.assertAlmostEqual(out["charges"], c["total_charges"])
            self.assertAlmostEqual(out["net_pnl"], 0.55 * qty - c["total_charges"])
            row = pp.read_rows(d.dir / "journal.csv")[0]
            self.assertAlmostEqual(sum(float(row[k]) for k in pp.CHARGE_PARTS), c["total_charges"], places=2)
            self.assertAlmostEqual(float(row["r_multiple"]), out["net_pnl"] / float(row["planned_risk"]), places=3)
            self.assertEqual(row["mistake"], "")
            s = pp.read_rows(d.dir / "setups.csv")[0]
            self.assertEqual((s["decision"], s["trade_id"]), ("taken", res["trade_id"]))

    def test_rule_break_tags(self):
        with Desk() as d:
            d.scan()
            plan_qty = int(pp.read_rows(d.dir / "setups.csv")[0]["qty"])
            res = pp.take(d.dir, SID, 101.10, "10:05", pilot(0.5), qty=plan_qty + 5, override="test")
            self.assertTrue({"chased", "oversize", "late-entry"} <= set(res["rule_breaks"]), res["rule_breaks"])
            out = pp.close(d.dir, res["trade_id"], 100.40, "15:20", "stop", pilot(0.5), mistakes="moved-stop")
            self.assertTrue({"late-stop-exit", "not-flat", "moved-stop"} <= set(out["rule_breaks"]))
            self.assertGreater(out["slippage"], 0)

    def test_skip_needs_a_reason_and_one_decision(self):
        with Desk() as d:
            d.scan()
            with self.assertRaises(pp.PaperError):
                pp.skip(d.dir, SID, "  ")
            pp.skip(d.dir, SID, "spread too wide", missed=False)
            with self.assertRaises(pp.PaperError):
                pp.take(d.dir, SID, 100.85, "09:51", pilot())
            with self.assertRaises(pp.PaperError):
                pp.skip(d.dir, "nope", "x")

    def test_discipline_reads_the_journal(self):
        with Desk() as d:
            d.scan()
            tid = pp.take(d.dir, SID, 100.85, "09:51", pilot())["trade_id"]
            trades = disc.load_journal(str(d.dir / "journal.csv"))
            self.assertEqual(trades[0]["status"], "open")
            pp.close(d.dir, tid, 100.60, "10:30", "stop", pilot())
            trades = disc.load_journal(str(d.dir / "journal.csv"))
            self.assertEqual((trades[0]["status"], trades[0]["setup"], trades[0]["segment"]),
                             ("closed", "vwap-retest:orh", "intraday"))
            br = disc.breaker(trades, 25_000, TODAY, 0.4, 0.8, 2.4, 6)
            self.assertLess(br["periods"][0]["realised_pnl"], 0)
            disc.review(trades)


class TestStatusAndReport(unittest.TestCase):
    def test_status_flags_open_after_1515(self):
        with Desk() as d:
            d.scan()
            pp.take(d.dir, SID, 100.85, "09:51", pilot())
            st = pp.status(d.dir, pilot(), at("15:20"))
            self.assertEqual(len(st["open"]), 1)
            self.assertTrue(any("OPEN after 15:15" in w for w in st["warnings"]))
            st = pp.status(d.dir, pilot(), at("12:00"))
            self.assertEqual(st["warnings"], [])

    def test_undecided_setups_listed(self):
        with Desk() as d:
            d.scan()
            self.assertEqual(pp.status(d.dir, pilot(), at("10:00"))["undecided_setups"], [SID])

    def test_report_and_readiness(self):
        with Desk() as d:
            d.scan()
            tid = pp.take(d.dir, SID, 100.85, "09:51", pilot())["trade_id"]
            pp.close(d.dir, tid, 101.40, "11:20", "manual", pilot())
            bt = d.dir / "bt.json"
            ver = ib.strategy_version(ib.make_strategy("vwap-retest", ORH_ONLY))
            bt.write_text(json.dumps({"strategy_version": ver, "metrics": {"expectancy_r": 2.5, "win_rate_pct": 40}}))
            r = pp.report(d.dir, pilot(), backtest=str(bt))
            m = r["metrics"]
            self.assertEqual(m["trades"], 1)
            self.assertEqual(r["adherence_pct"], 100.0)
            gates = {g["gate"]: g["status"] for g in r["readiness"]}
            self.assertEqual(gates["paper sessions"], "FAIL")
            self.assertEqual(gates["rule adherence"], "PASS")
            self.assertFalse(r["ready"])
            self.assertEqual(r["backtest"]["paper_trades_same_version"], 1)
            self.assertTrue(any("trails the backtest" in n for n in r["notes"]))
            self.assertEqual(list(r["by_version"]), [ver])

    def test_readiness_all_pass(self):
        m = {"trades": 60, "expectancy_r": 0.3, "net_pnl": 900, "profit_factor": 1.6, "max_drawdown_inr": 700}
        self.assertTrue(all(g["status"] == "PASS" for g in pp.readiness(22, 40, m, 95, 1500)))
        m["max_drawdown_inr"] = 1600
        self.assertEqual([g["gate"] for g in pp.readiness(22, 40, m, 95, 1500) if g["status"] == "FAIL"],
                         ["max drawdown"])

    def test_skipped_setup_replay_matches_the_backtest(self):
        with Desk() as d:
            d.scan()
            pp.skip(d.dir, SID, "was away from the screen", missed=True)
            r = pp.report(d.dir, pilot(), bars_dir=d.f.dir)
            (x,) = r["skipped_replay"]
            self.assertEqual((x["result"], x["decision"]), ("filled", "missed"))
            c = ib.Config(min_rr=None, daily_loss=0, weekly_loss=0, monthly_loss=0)
            t = ib.run({"AAA": stock(MAIN)}, ib.make_strategy("vwap-retest", ORH_ONLY), c)["trades"][0]
            self.assertAlmostEqual(x["net_pnl"], t["net_pnl"], places=6)
            self.assertEqual(x["exit_reason"], t["exit_reason"])


class TestCli(unittest.TestCase):
    def test_cli_flow(self):
        with Desk() as d:
            d.scan()
            j = ["--journal-dir", d.j.name]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(pp.main(["take", SID, "--fill", "100.85", "--time", "09:51"] + j), 3)   # 2:1 gate
            self.assertIn("NOT recorded", out.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(pp.main(["take", SID, "--fill", "100.85", "--time", "09:51", "--min-rr", "1.2"] + j), 0)
            self.assertIn("exit-slippage allowance", out.getvalue())
            tid = f"T{TODAY:%Y%m%d}-01"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(pp.main(["close", tid, "--exit", "101.4", "--time", "11:20", "--reason", "manual"] + j), 0)
                self.assertEqual(pp.main(["status", "--now", f"{TODAY} 15:20"] + j), 0)
                self.assertEqual(pp.main(["setups"] + j), 0)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(pp.main(["report", "--bars-dir", d.f.dir] + j), 0)
            self.assertIn("PILOT READINESS: NOT READY", out.getvalue())
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(pp.main(["close", tid, "--exit", "101", "--time", "11:30", "--reason", "manual"] + j), 2)
            self.assertIn("already closed", err.getvalue())


if __name__ == "__main__":
    unittest.main()
