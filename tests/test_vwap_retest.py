"""vwap-retest strategy, 15-minute / NIFTY / sector context and the sweep (backtest-lab/intraday.py).

Hand-built sessions: twelve quiet days (so RVOL and the 15-minute EMAs have history), then one test
day whose bars walk through opening range -> breakout -> retest -> confirmation -> entry.
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta

from _load import load
from test_backtest_intraday import (Scripted, cfg, day_bars, key, scramble_after, synthetic, weekdays,
                                    write_bars)

ib = load("backtest-lab", "intraday")
ta = load("technical-analysis", "ta")

PRIOR = weekdays(12)                      # Mon 2026-09-07 ...
TODAY = weekdays(13)[-1]
OR = {"09:15": (100, 100.5, 99.9, 100.4), "09:20": (100.4, 100.6, 100.3, 100.5),
      "09:25": (100.5, 100.6, 100.4, 100.55), "09:30": (100.55, 100.6, 100.5, 100.58)}
MAIN = dict(OR, **{"09:35": (100.58, 101.0, 100.55, 100.9),      # close clears ORH 100.6: breakout
                   "09:40": (100.9, 100.95, 100.65, 100.7),      # dips to the level, red: retest
                   "09:45": (100.7, 100.85, 100.68, 100.84),     # green, upper half: confirmation
                   "09:50": (100.84, 101.0, 100.8, 100.95)})     # trades through 100.85: entry
HIGH = (100.95, 101.0, 100.9, 100.95)
LOW = (100.5, 100.55, 100.45, 100.5)
ORH_ONLY = {"use_pdh": 0, "use_swing": 0}


def stock(today_over, rest=HIGH, vol=3000.0, prior=PRIOR, today=TODAY):
    rows = [r for d in prior for r in day_bars(d, base=(100.0, 100.1, 99.9, 100.0))]
    return rows + day_bars(today, today_over, base=rest, vol=vol)


def index_rows(direction=1.0, start=20000.0):
    rows = [r for d in PRIOR for r in day_bars(d, base=(start, start + 10, start - 10, start), vol=0)]
    t = datetime.combine(TODAY, datetime.strptime("09:15", "%H:%M").time())
    px = start
    for _ in range(75):
        o, px = px, px + 5 * direction
        rows.append({"date": t, "open": o, "high": max(o, px) + 2, "low": min(o, px) - 2, "close": px, "volume": 0})
        t += timedelta(minutes=5)
    return rows


def strat(**p):
    return ib.make_strategy("vwap-retest", {k: v for k, v in p.items()})


def go(over=MAIN, rest=HIGH, vol=3000.0, params=ORH_ONLY, market=None, sector=None, c=None):
    data = {"AAA": stock(over, rest, vol)}
    return ib.run(data, strat(**params), c or cfg(), market=market, sectors={"AAA": sector} if sector else None)


def atr_at(rows, hhmm):
    ind = ta.compute_intraday(rows)
    i = next(k for k, d in enumerate(ind["date"]) if d.date() == TODAY and d.strftime("%H:%M") == hhmm)
    return ind["atr"][i]


class TestSetupSteps(unittest.TestCase):
    def test_full_orh_setup(self):
        res = go()
        (t,) = res["trades"]
        rows = stock(MAIN)
        stop = 100.65 - 0.1 * atr_at(rows, "09:45")
        self.assertEqual(t["entry_ts"], datetime.combine(TODAY, datetime.strptime("09:50", "%H:%M").time()))
        self.assertEqual(t["entry_price"], 100.85)
        self.assertAlmostEqual(t["stop"], stop)
        self.assertAlmostEqual(t["target"], 100.85 + 3 * (100.85 - stop))
        self.assertEqual(t["setup"], "vwap-retest:orh")
        row = ib.trade_row(t)
        self.assertIn("level=orh 100.60", row["notes"])
        self.assertIn("breakout=09:35", row["notes"])
        self.assertIn("retest=09:40", row["notes"])
        self.assertIn("confirm=09:45", row["notes"])

    def test_wick_is_not_a_breakout(self):
        res = go(dict(OR, **{"09:35": (100.58, 101.0, 100.55, 100.6)}), rest=LOW)
        self.assertEqual(res["trades"], [])

    def test_close_back_under_the_level_cancels(self):
        res = go(dict(OR, **{"09:35": MAIN["09:35"], "09:40": (100.9, 100.9, 100.2, 100.3)}), rest=LOW)
        self.assertEqual(res["trades"], [])
        e = ib.Engine({"AAA": stock(dict(OR, **{"09:35": MAIN["09:35"], "09:40": (100.9, 100.9, 100.2, 100.3)}),
                                    rest=LOW)}, strat(**ORH_ONLY), cfg())
        self.assertIn("failed", e.snapshot("AAA")["state"]["last"])

    def test_no_retest_in_time(self):
        over = dict(OR, **{"09:35": MAIN["09:35"]})
        rows = stock(over, rest=(101.2, 101.3, 101.1, 101.2))
        res = ib.run({"AAA": rows}, strat(**ORH_ONLY), cfg())
        self.assertEqual(res["trades"], [])
        e = ib.Engine({"AAA": rows[:-60]}, strat(**ORH_ONLY), cfg())       # through 10:10
        self.assertIn("no retest in time", e.snapshot("AAA")["state"]["last"])

    def test_low_relative_volume_is_not_a_setup(self):
        res = go(vol=1000.0)
        self.assertEqual(res["trades"], [])
        e = ib.Engine({"AAA": stock(MAIN, vol=1000.0)[:-60]}, strat(**ORH_ONLY), cfg())
        self.assertIn("RVOL 1.00", e.snapshot("AAA")["state"]["last"])

    def test_previous_day_high_level(self):
        over = {"09:15": (100, 100.05, 99.95, 100.02), "09:20": (100.02, 100.06, 99.98, 100.03),
                "09:25": (100.03, 100.07, 100.0, 100.04), "09:30": (100.04, 100.08, 100.0, 100.05),
                "09:35": (100.05, 100.4, 100.0, 100.35), "09:40": (100.35, 100.4, 100.12, 100.2),
                "09:45": (100.2, 100.38, 100.15, 100.36), "09:50": (100.36, 100.5, 100.3, 100.45)}
        res = go(over, rest=(100.45, 100.5, 100.4, 100.45), params={"use_orh": 0, "use_swing": 0})
        (t,) = res["trades"]
        self.assertEqual((t["setup"], t["entry_price"]), ("vwap-retest:pdh", 100.38))
        self.assertIn("level=pdh 100.10", ib.trade_row(t)["notes"])

    def test_swing_high(self):
        self.assertTrue(ib.swing_high_at([1, 2, 5, 3, 2], 2, 2))
        self.assertFalse(ib.swing_high_at([1, 2, 5, 5, 2], 2, 2))
        self.assertFalse(ib.swing_high_at([1, 2, 5, 3], 2, 2))         # not confirmed yet

    def test_vwap_exit_variant(self):
        over = dict(MAIN, **{"10:30": (100.95, 100.96, 100.66, 100.68)})
        t = go(over, params=dict(ORH_ONLY, vwap_exit=1))["trades"][0]
        self.assertEqual((t["exit_reason"], t["exit_ts"].strftime("%H:%M")), ("signal", "10:35"))
        t = go(over)["trades"][0]
        self.assertEqual(t["exit_reason"], "flat-time")

    def test_break_even_variant(self):
        over = dict(MAIN, **{"10:00": (100.95, 101.5, 100.9, 101.4), "10:05": (101.4, 101.4, 100.7, 100.8)})
        t = go(over, params=dict(ORH_ONLY, be_at_r=1))["trades"][0]
        self.assertEqual((t["exit_reason"], t["exit_price"]), ("stop", 100.85))

    def test_bad_params(self):
        for p in ({"use_pdh": 0, "use_orh": 0, "use_swing": 0}, {"fail_atr": 0}, {"retest_bars": 0}):
            with self.assertRaises(ib.IntradayError):
                strat(**p)
        with self.assertRaises(ib.IntradayError):
            strat(or_min=7).reset(5)
        with self.assertRaises(ib.IntradayError):
            strat(retest_bars=4.5)                                   # whole numbers only, never truncated
        self.assertEqual(strat(retest_bars="4.0").p["retest_bars"], 4)


class TestFilters(unittest.TestCase):
    def test_market_up_allows_and_down_blocks_with_a_logged_reason(self):
        self.assertEqual(len(go(market=index_rows(+1))["trades"]), 1)
        res = go(market=index_rows(-1))
        self.assertEqual(res["trades"], [])
        self.assertEqual([s["reason"] for s in res["skipped"]], ["market"])
        self.assertIn("NIFTY not up", res["skipped"][0]["detail"])

    def test_sector_filter(self):
        self.assertEqual(len(go(sector=index_rows(+1, 30000))["trades"]), 1)
        res = go(sector=index_rows(-1, 30000))
        self.assertEqual([s["reason"] for s in res["skipped"]], ["sector"])

    def test_filters_can_be_turned_off(self):
        self.assertEqual(len(go(market=index_rows(-1), params=dict(ORH_ONLY, market=0))["trades"]), 1)

    def test_15m_context_blocks_a_downtrend(self):
        prior = [r for d in PRIOR for r in day_bars(d, base=(100.0, 100.1, 99.9, 100.0))]
        for k, r in enumerate(prior):                      # steady decline into the day: 15m 9 EMA < 20 EMA
            f = 1 + (len(prior) - k) * 0.0002
            r.update(open=r["open"] * f, high=r["high"] * f, low=r["low"] * f, close=r["close"] * f)
        rows = prior + day_bars(TODAY, MAIN, base=HIGH, vol=3000)
        res = ib.run({"AAA": rows}, strat(**ORH_ONLY), cfg())
        self.assertEqual(res["trades"], [])
        self.assertIn("15m-context", {s["reason"] for s in res["skipped"]})

    def test_report_says_when_filters_were_not_applied(self):
        res = go()
        rep = ib.report(res, strat(**ORH_ONLY), cfg(), None, sims=50)
        text = " ".join(rep["notes"])
        self.assertIn("NIFTY filter NOT applied", text)
        self.assertIn("Sector filter NOT applied", text)
        self.assertIn("hypothesis", text)


class TestContextNoLookAhead(unittest.TestCase):
    def test_15m_context_uses_completed_bars_only(self):
        rows = synthetic(25, 4)
        full = ib.context15(rows, 5)
        for i, r in enumerate(rows):
            if full["c15_end"][i] is not None:
                self.assertLessEqual(full["c15_end"][i], r["date"] + timedelta(minutes=5))
        for k in (100, 377, 1000, 1500, len(rows) - 3):
            part = ib.context15(rows[:k], 5)
            for key_ in part:
                self.assertEqual(part[key_], full[key_][:k], (k, key_))

    def test_15m_bar_seen_from_its_last_5m_bar(self):
        rows = day_bars(D := TODAY)
        ctx = ib.context15(rows, 5)
        at = {r["date"].strftime("%H:%M"): ctx["c15_end"][i] for i, r in enumerate(rows)}
        self.assertIsNone(at["09:20"])
        self.assertEqual(at["09:25"], datetime.combine(D, datetime.strptime("09:30", "%H:%M").time()))
        self.assertEqual(at["10:05"], datetime.combine(D, datetime.strptime("10:00", "%H:%M").time()))

    def test_index_values_ignore_later_index_bars(self):
        sym = synthetic(25, 4)
        mkt = synthetic(25, 9)
        cut_ts = datetime(2026, 6, 20, 11, 0)
        dates = [r["date"] for r in sym]
        a = ib.align_index(dates, 5, ib.index_context(mkt, 5), "mkt")
        b = ib.align_index(dates, 5, ib.index_context(scramble_after(mkt, cut_ts), 5), "mkt")
        for i, d in enumerate(dates):
            if d + timedelta(minutes=5) <= cut_ts:
                for k in a:
                    self.assertEqual(a[k][i], b[k][i], (d, k))

    def test_future_mutation_with_context(self):
        params = {"rvol_min": 0, "retest_tol_atr": 0.5}
        data = {s: synthetic(40, n) for s, n in (("AAA", 1), ("BBB", 2), ("CCC", 3))}
        mkt, sec = synthetic(40, 8), synthetic(40, 9)
        sectors = {"AAA": sec, "BBB": sec}
        c = ib.Config(min_rr=1.5)
        base = ib.run(data, strat(**params), c, market=mkt, sectors=sectors)["trades"]
        self.assertGreater(len(base), 3)
        for cut_ts in (datetime(2026, 7, 6, 11, 0), datetime(2026, 7, 20, 13, 40)):
            m = {s: scramble_after(r, cut_ts) for s, r in data.items()}
            msec = scramble_after(sec, cut_ts)
            got = ib.run(m, strat(**params), c, market=scramble_after(mkt, cut_ts),
                         sectors={"AAA": msec, "BBB": msec})["trades"]
            before = [key(t) for t in base if t["exit_ts"] < cut_ts]
            self.assertTrue(before)
            self.assertEqual(before, [key(t) for t in got if t["exit_ts"] < cut_ts])


class TestSnapshot(unittest.TestCase):
    def test_snapshot_matches_the_backtest_order(self):
        rows = stock(MAIN)
        t = ib.run({"AAA": rows}, strat(**ORH_ONLY), cfg())["trades"][0]
        k = next(i for i, r in enumerate(rows) if r["date"].date() == TODAY and r["date"].strftime("%H:%M") == "09:45")
        snap = ib.Engine({"AAA": rows[:k + 1]}, strat(**ORH_ONLY), cfg()).snapshot("AAA")
        self.assertEqual(snap["state"]["phase"], "retested")
        self.assertTrue(snap["window_open"])
        sig = snap["signal"]
        self.assertEqual((sig["kind"], sig["level"]), ("stop", t["entry_price"]))
        self.assertAlmostEqual(sig["stop"], t["stop"])
        self.assertAlmostEqual(sig["target"], t["target"])
        self.assertEqual(snap["plan"]["qty"], t["qty"])

    def test_snapshot_after_a_fill_is_done(self):
        rows = stock(MAIN)
        idx = {r["date"].strftime("%H:%M"): i for i, r in enumerate(rows) if r["date"].date() == TODAY}
        snap = ib.Engine({"AAA": rows[:idx["10:30"] + 1]}, strat(**ORH_ONLY), cfg()).snapshot("AAA")
        self.assertEqual(snap["state"]["phase"], "done")
        self.assertIsNone(snap["signal"])
        self.assertEqual(snap["entered_today"][0]["time"].strftime("%H:%M"), "09:50")

    def test_no_second_setup_after_a_fill(self):
        # After the 09:50 fill, a fresh breakout-retest-confirmation of the 10:00 swing high must not
        # give a new order: the backtest allows one entry per stock per day.
        over = dict(MAIN, **{"10:00": (100.95, 101.6, 100.9, 101.5), "10:05": (101.5, 101.55, 101.2, 101.3),
                             "10:10": (101.3, 101.35, 101.0, 101.1), "10:15": (101.1, 101.8, 101.05, 101.75),
                             "10:20": (101.75, 101.8, 101.5, 101.55), "10:25": (101.55, 101.75, 101.52, 101.72)})
        rows = stock(over, rest=(101.7, 101.75, 101.65, 101.7))
        res = ib.run({"AAA": rows}, strat(use_pdh=0), cfg())
        self.assertEqual(len(res["trades"]), 1)
        idx = {r["date"].strftime("%H:%M"): i for i, r in enumerate(rows) if r["date"].date() == TODAY}
        for hhmm in ("09:50", "10:00", "10:25"):            # the old snapshot signalled at 09:50 and 10:00
            snap = ib.Engine({"AAA": rows[:idx[hhmm] + 1]}, strat(use_pdh=0), cfg()).snapshot("AAA")
            self.assertIsNone(snap["signal"], hhmm)

    def test_snapshot_states(self):
        rows = stock(MAIN)
        idx = {r["date"].strftime("%H:%M"): i for i, r in enumerate(rows) if r["date"].date() == TODAY}
        phase = lambda hhmm: ib.Engine({"AAA": rows[:idx[hhmm] + 1]}, strat(**ORH_ONLY), cfg()).snapshot("AAA")["state"]["phase"]
        self.assertEqual([phase(h) for h in ("09:30", "09:35", "09:40")], ["watch", "broken", "retested"])


class TestSweepAndBaseline(unittest.TestCase):
    def setUp(self):
        self.data = {"AAA": synthetic(40, 1), "BBB": synthetic(40, 2)}
        self.c = ib.Config(min_rr=1.5)
        self.grid = {"prob": [0.03, 0.06], "target_r": [2.5, 3.0]}

    def test_sweep_never_looks_past_in_sample(self):
        r = ib.sweep(self.data, "random", {}, self.grid, self.c, min_trades=5)
        self.assertIsNone(r["out_of_sample"])
        self.assertIsNotNone(r["chosen"])
        self.assertIsNotNone(r["validation"])
        is_end = r["in_sample"]["to"]
        after = datetime.combine(is_end + timedelta(days=1), datetime.min.time())
        m = {s: scramble_after(rows, after) for s, rows in self.data.items()}
        r2 = ib.sweep(m, "random", {}, self.grid, self.c, min_trades=5)
        self.assertEqual([c["score"] for c in r["cells"]], [c["score"] for c in r2["cells"]])
        self.assertEqual(r["chosen"], r2["chosen"])

    def test_reveal_oos_and_cell_cap(self):
        r = ib.sweep(self.data, "random", {}, self.grid, self.c, min_trades=5, reveal_oos=True)
        self.assertIsNotNone(r["out_of_sample"])
        self.assertEqual(r["out_of_sample"]["from"], r["oos_period"]["from"])
        with self.assertRaises(ib.IntradayError):
            ib.sweep(self.data, "random", {}, {"prob": [0.01 * k for k in range(1, 10)],
                                               "target_r": [2, 2.5, 3, 3.5, 4, 4.5, 5, 6]}, self.c)
        with self.assertRaises(ib.IntradayError):
            ib.parse_grid(["prob=a,b"])

    def test_baseline_gate(self):
        g = ib.baseline_gate(0.3, [x / 100 for x in range(-20, 0)])
        self.assertEqual(g["status"], "PASS")
        g = ib.baseline_gate(-0.05, [x / 100 for x in range(-20, 0)])
        self.assertEqual(g["status"], "FAIL")
        self.assertEqual(ib.baseline_gate(0.3, [])["status"], "NOT RUN")
        vals = ib.baseline(self.data, self.c, 3)
        self.assertEqual(len(vals), 3)
        self.assertEqual(vals, ib.baseline(self.data, self.c, 3))


class TestFilesAndCli(unittest.TestCase):
    def test_watchlist_market_and_sector_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_bars(os.path.join(tmp, "AAA-5minute.csv"), stock(MAIN))
            write_bars(os.path.join(tmp, "BBB-5minute.csv"), stock({}, rest=LOW))
            write_bars(os.path.join(tmp, "NIFTY 50-5minute.csv"), index_rows(+1))
            write_bars(os.path.join(tmp, "NIFTY IT-5minute.csv"), index_rows(+1, 30000))
            wl = os.path.join(tmp, "watchlist.csv")
            with open(wl, "w", encoding="utf-8") as fh:
                fh.write("symbol,sector,note\nAAA,NIFTY IT,example\n#BBB,,skipped\nBBB,NIFTY BANK,\n")
            data, _ = ib.load_inputs(folder=tmp)
            self.assertEqual(sorted(data), ["AAA", "BBB"])             # index files are not stocks
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = ib.main(["run", "--dir", tmp, "--watchlist", wl, "--strategy", "vwap-retest", "--params",
                              "use_pdh=0", "use_swing=0", "--min-rr", "0", "--split", "off", "--json"])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["metrics"]["trades"], 1)
            notes = " ".join(out["data_notes"] + out["notes"])
            self.assertIn("NIFTY 50-5minute.csv", notes)
            self.assertIn("NIFTY BANK", notes)                       # its index file is missing
            self.assertIn("level=orh", out["trades"][0]["notes"])

    def test_sweep_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            for sym, seed in (("AAA", 1), ("BBB", 2)):
                write_bars(os.path.join(tmp, f"{sym}-5minute.csv"), synthetic(40, seed))
            with contextlib.redirect_stdout(io.StringIO()) as out:
                rc = ib.main(["sweep", "--dir", tmp, "--strategy", "random", "--grid", "prob=0.03,0.06",
                              "--min-trades", "5", "--min-rr", "1.5"])
            self.assertEqual(rc, 0)
            self.assertIn("HIDDEN", out.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as out:
                ib.main(["run", "--dir", tmp, "--strategy", "random", "--baseline", "3", "--min-rr", "1.5"])
            self.assertIn("beats-random", out.getvalue())


if __name__ == "__main__":
    unittest.main()
