"""Intraday backtest engine (backtest-lab/intraday.py): fills, pilot rules, costs and no look-ahead.

Mechanics tests use hand-built bars with slippage 0 so every fill and P&L can be checked by hand.
"""
import contextlib
import copy
import csv
import io
import json
import os
import random
import tempfile
import unittest
from datetime import date, datetime, timedelta

from _load import load

ib = load("backtest-lab", "intraday")
charges = load("trading-costs", "charges")
disc = load("trading-discipline", "discipline")

BASE = (100.0, 100.2, 99.8, 100.0)


def day_bars(day, overrides=None, base=BASE, vol=1000.0, until="15:30", interval=5):
    """One session of bars from 09:15; overrides maps 'HH:MM' -> (o, h, l, c[, v])."""
    overrides = overrides or {}
    rows, t = [], datetime.combine(day, datetime.strptime("09:15", "%H:%M").time())
    end = datetime.combine(day, datetime.strptime(until, "%H:%M").time())
    while t < end:
        o, h, l, c, *v = overrides.get(t.strftime("%H:%M"), base)
        rows.append({"date": t, "open": o, "high": h, "low": l, "close": c, "volume": v[0] if v else vol})
        t += timedelta(minutes=interval)
    return rows


def weekdays(n, start=date(2026, 9, 7)):           # 2026-09-07 is a Monday
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def cfg(**kw):
    base = dict(slippage_bps=0, min_rr=None, daily_loss=0, weekly_loss=0, monthly_loss=0,
                max_trades_per_day=10)
    base.update(kw)
    return ib.Config(**base)


class Scripted(ib.Strategy):
    """Signals at given decision-bar start times ('HH:MM' or (symbol, 'HH:MM'))."""
    name = "scripted"

    def __init__(self, plan, every=None, manage_fn=None):
        super().__init__()
        self.plan, self.every, self.manage_fn, self.seen = plan, every, manage_fn, []

    def on_bar(self, symbol, v, ctx):
        self.seen.append((symbol, v.ts))
        key = v.ts.strftime("%H:%M")
        sig = self.plan.get((symbol, key)) or self.plan.get(key)
        if sig is None and self.every:
            sig = self.every(symbol, v)
        return dict(sig) if sig else None

    def manage(self, symbol, v, pos):
        return self.manage_fn(symbol, v, pos) if self.manage_fn else None


D1 = date(2026, 9, 7)


def one(overrides, plan, c=None, **kw):
    data = {"AAA": day_bars(D1, overrides, **kw)}
    return ib.run(data, Scripted(plan), c or cfg())


class TestFills(unittest.TestCase):
    def test_market_fills_next_open_and_hits_target(self):
        res = one({"10:05": (100.5, 100.6, 100.4, 100.5), "11:00": (101, 104.5, 100.9, 104)},
                  {"10:00": {"kind": "market", "stop": 98, "target": 104}})
        (t,) = res["trades"]
        self.assertEqual(t["entry_ts"], datetime(2026, 9, 7, 10, 5))
        self.assertEqual(t["entry_price"], 100.5)
        self.assertEqual((t["exit_price"], t["exit_reason"]), (104, "target"))
        c = charges.calculate("intraday", 100.5, 104, t["qty"], broker="zerodha")["total_charges"]
        self.assertAlmostEqual(t["charges"], c, places=9)
        self.assertAlmostEqual(t["net_pnl"], 3.5 * t["qty"] - c, places=9)
        self.assertEqual(t["bars_held"], 12)

    def test_buy_stop_fills_at_level_or_gap_open(self):
        sig = {"10:00": {"kind": "stop", "level": 101, "stop": 98, "target": 110}}
        t = one({"10:05": (100.2, 101.5, 100.1, 101.2)}, sig)["trades"][0]
        self.assertEqual(t["entry_price"], 101)
        t = one({"10:05": (101.8, 102, 101.5, 101.9)}, sig)["trades"][0]
        self.assertEqual(t["entry_price"], 101.8)

    def test_buy_stop_not_triggered_lapses_after_one_bar(self):
        res = one({"10:05": (100.2, 100.9, 100.1, 100.5), "10:10": (100.5, 102, 100.4, 101.5)},
                  {"10:00": {"kind": "stop", "level": 101, "stop": 98, "target": 110}})
        self.assertEqual(res["trades"], [])
        self.assertEqual(res["events"]["not-triggered"], 1)

    def test_stop_first_when_one_bar_touches_both(self):
        res = one({"10:30": (100, 104.5, 97.5, 103)}, {"10:00": {"kind": "market", "stop": 98, "target": 104}})
        t = res["trades"][0]
        self.assertEqual((t["exit_price"], t["exit_reason"]), (98, "stop"))
        self.assertAlmostEqual(t["r_multiple"], -1.0, places=9)

    def test_gap_through_stop_fills_at_open(self):
        t = one({"10:30": (97, 97.5, 96.5, 97)}, {"10:00": {"kind": "market", "stop": 98, "target": 104}})["trades"][0]
        self.assertEqual((t["exit_price"], t["exit_reason"]), (97, "stop-gap"))
        self.assertLess(t["r_multiple"], -1.0)

    def test_entry_bar_can_stop_out_but_not_gap_through_its_own_stop(self):
        t = one({"10:05": (100, 100.5, 97.9, 99)}, {"10:00": {"kind": "market", "stop": 98, "target": 104}})["trades"][0]
        self.assertEqual((t["exit_reason"], t["bars_held"]), ("stop", 1))
        res = one({"10:05": (97.5, 97.8, 97, 97.5)}, {"10:00": {"kind": "market", "stop": 98, "target": 104}})
        self.assertEqual(res["trades"], [])
        self.assertEqual(res["events"]["gapped-through-stop"], 1)

    def test_no_fill_on_zero_volume_bar(self):
        res = one({"10:05": (100, 100, 100, 100, 0)}, {"10:00": {"kind": "market", "stop": 98, "target": 104}})
        self.assertEqual(res["trades"], [])
        self.assertEqual(res["events"]["no-volume"], 1)

    def test_flat_at_1515_open(self):
        t = one({"15:15": (100.7, 101, 100.5, 100.8)}, {"10:00": {"kind": "market", "stop": 98, "target": 104}})["trades"][0]
        self.assertEqual((t["exit_ts"].strftime("%H:%M"), t["exit_price"], t["exit_reason"]), ("15:15", 100.7, "flat-time"))

    def test_never_held_overnight_when_data_ends_early(self):
        data = {"AAA": day_bars(D1, until="14:00") + day_bars(D1 + timedelta(days=1))}
        res = ib.run(data, Scripted({"10:00": {"kind": "market", "stop": 98, "target": 104}}), cfg())
        t = res["trades"][0]
        self.assertEqual((t["exit_ts"], t["exit_reason"]), (datetime(2026, 9, 7, 13, 55), "data-end"))

    def test_slippage_on_both_fills(self):
        t = one({"11:00": (101, 104.5, 100.9, 104)}, {"10:00": {"kind": "market", "stop": 98, "target": 104}},
                cfg(slippage_bps=10))["trades"][0]
        self.assertAlmostEqual(t["entry_price"], 100 * 1.001)
        self.assertAlmostEqual(t["exit_price"], 104 * 0.999)
        self.assertAlmostEqual(t["slippage"], t["qty"] * (0.1 + 0.104))

    def test_manage_exit_signal_and_raised_stop(self):
        def mg(sym, v, pos):
            if v.ts.strftime("%H:%M") == "10:30":
                return {"stop": 99.9}
            return None
        data = {"AAA": day_bars(D1, {"10:40": (100, 100.1, 99.85, 100)})}
        s = Scripted({"10:00": {"kind": "market", "stop": 98, "target": 104}}, manage_fn=mg)
        t = ib.run(data, s, cfg())["trades"][0]
        self.assertEqual((t["exit_price"], t["exit_reason"], t["final_stop"]), (99.9, "stop", 99.9))
        s = Scripted({"10:00": {"kind": "market", "stop": 98, "target": 104}},
                     manage_fn=lambda sym, v, pos: {"exit": True} if v.ts.hour == 11 else None)
        t = ib.run({"AAA": day_bars(D1)}, s, cfg())["trades"][0]
        self.assertEqual((t["exit_ts"], t["exit_reason"]), (datetime(2026, 9, 7, 11, 5), "signal"))


class TestPilotRules(unittest.TestCase):
    def test_entry_window(self):
        s = Scripted({})
        ib.run({"AAA": day_bars(D1)}, s, cfg())
        starts = [ts.strftime("%H:%M") for _, ts in s.seen]
        self.assertEqual((starts[0], starts[-1]), ("09:25", "14:35"))     # next bar 09:30 ... 14:40

    def test_custom_window(self):
        s = Scripted({})
        ib.run({"AAA": day_bars(D1)}, s, cfg(no_entries_before="10:00", no_entries_after="13:00"))
        starts = [ts.strftime("%H:%M") for _, ts in s.seen]
        self.assertEqual((starts[0], starts[-1]), ("09:55", "12:50"))

    def quick_losses(self, c, days):
        """Every bar dips to 97.9, so each market entry with stop 98 loses about one full R."""
        base = (100.0, 100.2, 97.9, 100.0)
        data = {"AAA": [r for d in days for r in day_bars(d, base=base)]}
        s = Scripted({}, every=lambda sym, v: {"kind": "market", "stop": 98, "target": 104})
        return ib.run(data, s, c)

    def test_trades_per_day(self):
        res = self.quick_losses(cfg(max_trades_per_day=2), weekdays(2))
        per_day = [t["entry_ts"].date() for t in res["trades"]]
        self.assertEqual(len(per_day), 4)
        self.assertEqual(max(per_day.count(d) for d in set(per_day)), 2)
        self.assertIn("trades-per-day", {s["reason"] for s in res["skipped"]})

    def test_daily_loss_limit(self):
        res = self.quick_losses(cfg(daily_loss=200), weekdays(1))
        self.assertEqual(len(res["trades"]), 2)
        self.assertTrue(all(t["net_pnl"] > -100 - 1e-9 for t in res["trades"]))
        self.assertEqual(res["skipped"][-1]["reason"], "daily-loss")

    def test_weekly_loss_limit_resets_monday(self):
        res = self.quick_losses(cfg(weekly_loss=600, max_trades_per_day=3), weekdays(6))
        by_day = {}
        for t in res["trades"]:
            by_day[t["entry_ts"].date()] = by_day.get(t["entry_ts"].date(), 0) + 1
        days = weekdays(6)
        self.assertEqual([by_day.get(d, 0) for d in days], [3, 3, 0, 0, 0, 3])
        self.assertIn("weekly-loss", {s["reason"] for s in res["skipped"]})

    def test_monthly_loss_limit_resets_next_month(self):
        days = [date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 1)]
        res = self.quick_losses(cfg(monthly_loss=300, max_trades_per_day=2), days)
        counts = [sum(1 for t in res["trades"] if t["entry_ts"].date() == d) for d in days]
        self.assertEqual(counts, [2, 1, 2])                  # 3 losses of ~₹99.5 fit in ₹300, a 4th does not
        self.assertIn("monthly-loss", {s["reason"] for s in res["skipped"]})

    def test_reward_risk_after_costs(self):
        res = one({}, {"10:00": {"kind": "market", "stop": 98, "target": 104}}, cfg(min_rr=2))
        self.assertEqual(res["skipped"][0]["reason"], "reward-risk")     # 2R gross is under 2R after costs
        res = one({}, {"10:00": {"kind": "market", "stop": 98, "target": 104.5}}, cfg(min_rr=2))
        self.assertEqual(len(res["trades"]), 1)

    def test_sizing_spends_the_risk_budget_including_costs(self):
        e = ib.Engine({"AAA": day_bars(D1)}, Scripted({}), cfg(slippage_bps=5))
        plan = e.size(100, 98, 106, 25_000)
        c = e.cfg
        eb, ss = 100 * 1.0005, 98 * 0.9995
        q = plan["qty"]
        self.assertLessEqual(q * (eb - ss) + c.cost(eb, ss, q), 100 + 1e-9)
        self.assertGreater((q + 1) * (eb - ss) + c.cost(eb, ss, q + 1), 100)
        self.assertAlmostEqual(plan["risk_inr"], q * (eb - ss) + c.cost(eb, ss, q))

    def test_exposure_cap(self):
        e = ib.Engine({"AAA": day_bars(D1)}, Scripted({}), cfg())
        self.assertEqual(e.size(100, 99.95, 101, 25_000)["qty"], 250)
        self.assertEqual(e.size(100, 98, 110, 50)["reason"], "size-zero")
        self.assertEqual(e.size(100, 101, 110, 25_000)["reason"], "bad-levels")


class TestWatchlist(unittest.TestCase):
    def run_two(self, scores, **kw):
        data = {"AAA": day_bars(D1), "BBB": day_bars(D1)}
        s = Scripted({}, every=lambda sym, v: {"kind": "market", "stop": 98, "target": 104, "score": scores[sym]}
                     if v.ts.strftime("%H:%M") == "10:00" else None)
        return ib.run(data, s, cfg(**kw))

    def test_one_position_across_symbols_and_ranking(self):
        res = self.run_two({"AAA": 1, "BBB": 2})
        self.assertEqual([t["symbol"] for t in res["trades"]], ["BBB"])
        self.assertEqual(res["skipped"][0]["symbol"], "AAA")
        self.assertEqual(res["skipped"][0]["reason"], "position-open")
        res = self.run_two({"AAA": 3, "BBB": 2})
        self.assertEqual([t["symbol"] for t in res["trades"]], ["AAA"])

    def test_two_positions_when_allowed(self):
        res = self.run_two({"AAA": 1, "BBB": 2}, max_positions=2)
        self.assertEqual(sorted(t["symbol"] for t in res["trades"]), ["AAA", "BBB"])

    def test_mixed_intervals_refused(self):
        with self.assertRaises(ib.IntradayError):
            ib.run({"AAA": day_bars(D1), "BBB": day_bars(D1, interval=15)}, Scripted({}), cfg())


def synthetic(n_sessions=30, seed=11, sym_drift=0.0):
    rng = random.Random(seed)
    rows, px = [], 500.0
    for d in weekdays(n_sessions, date(2026, 6, 1)):
        px *= 1 + rng.uniform(-0.01, 0.01)
        t = datetime.combine(d, datetime.strptime("09:15", "%H:%M").time())
        for k in range(75):
            o = px
            c = o * (1 + rng.gauss(sym_drift, 0.003))
            h = max(o, c) * (1 + abs(rng.gauss(0, 0.0015)))
            l = min(o, c) * (1 - abs(rng.gauss(0, 0.0015)))
            v = 1000 * (3 if k < 6 or k > 68 else 1) * rng.uniform(0.5, 1.5)
            rows.append({"date": t, "open": o, "high": h, "low": l, "close": c, "volume": v})
            px, t = c, t + timedelta(minutes=5)
    return rows


def scramble_after(rows, cut, seed=99):
    rng = random.Random(seed)
    out = copy.deepcopy(rows)
    for r in out:
        if r["date"] >= cut:
            f = rng.uniform(0.9, 1.1)
            o, c = r["open"] * f, r["close"] * rng.uniform(0.9, 1.1)
            r.update(open=o, close=c, high=max(o, c) * 1.01, low=min(o, c) * 0.99, volume=r["volume"] * rng.uniform(0.1, 5))
    return out


def key(t):
    return (t["symbol"], t["entry_ts"], t["exit_ts"], t["qty"], round(t["entry_price"], 9), round(t["net_pnl"], 9))


class TestNoLookAhead(unittest.TestCase):
    def test_reading_a_future_bar_raises(self):
        s = Scripted({}, every=lambda sym, v: v("close", -1))
        with self.assertRaises(ib.LookAheadError):
            ib.run({"AAA": day_bars(D1)}, s, cfg())
        with self.assertRaises(ib.LookAheadError):
            ib.run({"AAA": day_bars(D1)}, Scripted({}, every=lambda sym, v: v.last("close", -2)), cfg())

    def test_view_today_stops_at_the_decision_bar(self):
        seen = []

        def look(sym, v):
            seen.append((v.ts, v.today("date")[-1], len(v.today("close")), v.bars_today))
            return None
        ib.run({"AAA": day_bars(D1)}, Scripted({}, every=look), cfg())
        for ts, last, n, bars in seen:
            self.assertEqual(ts, last)
            self.assertEqual(n, bars)

    def check_mutation(self, strat_factory):
        data = {"AAA": synthetic(30, 1), "BBB": synthetic(30, 2), "CCC": synthetic(30, 3)}
        base = ib.run(data, strat_factory(), ib.Config(min_rr=1.5))["trades"]
        self.assertGreater(len(base), 10)
        for cut in (datetime(2026, 6, 15, 11, 0), datetime(2026, 6, 26, 9, 15), datetime(2026, 7, 3, 13, 40)):
            mutated = {s: scramble_after(r, cut) for s, r in data.items()}
            got = ib.run(mutated, strat_factory(), ib.Config(min_rr=1.5))["trades"]
            before = [key(t) for t in base if t["exit_ts"] < cut]
            self.assertTrue(before)
            self.assertEqual(before, [key(t) for t in got if t["exit_ts"] < cut], cut)

    def test_future_mutation_leaves_earlier_trades_unchanged_random(self):
        self.check_mutation(lambda: ib.make_strategy("random", ["prob=0.05", "seed=4"]))

    def test_future_mutation_leaves_earlier_trades_unchanged_orb(self):
        self.check_mutation(lambda: ib.make_strategy("orb", ["target_r=2"]))


class TestReferenceStrategies(unittest.TestCase):
    def test_random_is_reproducible(self):
        data = {"AAA": synthetic(20, 5)}
        a = ib.run(data, ib.make_strategy("random", ["seed=3"]), ib.Config())["trades"]
        b = ib.run(data, ib.make_strategy("random", ["seed=3"]), ib.Config())["trades"]
        c = ib.run(data, ib.make_strategy("random", ["seed=8"]), ib.Config())["trades"]
        self.assertGreater(len(a), 5)                       # the defaults trade under the pilot rules
        self.assertEqual([key(t) for t in a], [key(t) for t in b])
        self.assertNotEqual([key(t) for t in a], [key(t) for t in c])

    def test_orb_levels(self):
        ov = {"09:15": (100, 101, 99.5, 100.5), "09:20": (100.5, 101.2, 100, 100.8), "09:25": (100.8, 101, 99, 100),
              "09:30": (100, 101.3, 99.9, 101.25)}
        res = ib.run({"AAA": day_bars(D1, ov)}, ib.make_strategy("orb"), cfg())
        t = res["trades"][0]
        self.assertEqual(t["entry_ts"], datetime(2026, 9, 7, 9, 30))
        self.assertEqual((t["entry_price"], t["stop"]), (101.2, 99))
        self.assertAlmostEqual(t["target"], 101.2 + 3 * 2.2)
        self.assertFalse(ib.OpeningRangeBreakout.candidate)

    def test_bad_params(self):
        for args in (("orb", ["range_min=7"]), ("random", ["prob=0"]), ("orb", ["nope=1"]), ("orb", ["target_r=x"])):
            with self.assertRaises(ib.IntradayError):
                s = ib.make_strategy(*args)
                s.reset(5)


class TestReport(unittest.TestCase):
    def test_report_metrics_and_gates(self):
        data = {"AAA": synthetic(30, 1), "BBB": synthetic(30, 2)}
        strat = ib.make_strategy("random", ["prob=0.05"])
        c = ib.Config(min_rr=1.5)
        res = ib.run(data, strat, c)
        rep = ib.report(res, strat, c, ib.parse_split("60/20/20"), sims=200)
        m = rep["metrics"]
        self.assertAlmostEqual(m["net_pnl"], sum(t["net_pnl"] for t in res["trades"]))
        self.assertAlmostEqual(m["final_equity"], 25_000 + m["net_pnl"])
        self.assertAlmostEqual(m["final_equity"], res["final_equity"])
        self.assertEqual({g["gate"] for g in rep["gates"]},
                         {"enough-trades", "positive-expectancy", "profit-factor", "drawdown", "beats-random"})
        self.assertEqual(sum(s["sessions"] for s in rep["split"]), m["sessions"])
        self.assertEqual(sum(s["trades"] for s in rep["split"]), m["trades"])
        self.assertEqual(sum(s["trades"] for s in rep["by_time"].values()), m["trades"])
        self.assertEqual([s["segment"] for s in rep["split"]], ["in-sample", "validation", "out-of-sample"])
        self.assertIsNotNone(rep["monte_carlo"])
        self.assertTrue(any("survivorship" in n for n in rep["notes"]))
        self.assertTrue(any("not a trading candidate" in n for n in rep["notes"]))

    def test_inr_drawdown(self):
        trades = [{"net_pnl": x} for x in (50, -100, -80, 40, -30, 200)]
        self.assertEqual(ib.inr_drawdown(1000, trades), 180)

    def test_split_parse(self):
        self.assertIsNone(ib.parse_split("off"))
        for bad in ("50/40", "a/b", "100/0", "10/10/10/70"):
            with self.assertRaises(ib.IntradayError):
                ib.parse_split(bad)

    def test_config_validation(self):
        for kw in ({"no_entries_before": "15:00", "no_entries_after": "14:45"}, {"flat_at": "15:45"},
                   {"risk_amt": 0}, {"broker": "nobody"}, {"daily_loss": -1}, {"max_positions": 0}):
            with self.assertRaises(ib.IntradayError):
                ib.Config(**kw)


def write_bars(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "open", "high", "low", "close", "volume"])
        for r in rows:
            w.writerow([r["date"].strftime("%Y-%m-%d %H:%M:%S"), r["open"], r["high"], r["low"], r["close"], r["volume"]])


class TestData(unittest.TestCase):
    def test_symbol_from_kite_file_names(self):
        self.assertEqual(ib.symbol_from_path("x/INFY-5minute.csv"), "INFY")
        self.assertEqual(ib.symbol_from_path("BAJAJ-AUTO-5minute.csv"), "BAJAJ-AUTO")
        self.assertEqual(ib.symbol_from_path("tcs.csv"), "TCS")

    def test_named_csv_with_a_space_is_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "M M-5minute.csv")
            write_bars(p, day_bars(D1))
            data, _ = ib.load_inputs([p])
            self.assertEqual(list(data), ["M M"])
            write_bars(os.path.join(tmp, "AAA-5minute.csv"), day_bars(D1))
            data, _ = ib.load_inputs(folder=tmp)                   # found by folder: an index-style name
            self.assertEqual(list(data), ["AAA"])

    def test_daily_and_end_stamped_refused(self):
        daily = [{"date": datetime(2026, 9, d), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1} for d in (7, 8, 9)]
        with self.assertRaises(ib.IntradayError):
            ib.prepare(daily, "D")
        shifted = [dict(r, date=r["date"] + timedelta(minutes=5)) for r in day_bars(D1)]
        with self.assertRaises(ib.IntradayError) as e:
            ib.prepare(shifted, "E")
        self.assertIn("end-stamped", str(e.exception))


class TestCli(unittest.TestCase):
    def test_run_json_and_trades_csv_reads_as_a_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            for sym, seed in (("AAA", 1), ("BBB", 2)):
                write_bars(os.path.join(tmp, f"{sym}-5minute.csv"), synthetic(25, seed))
            tcsv, scsv = os.path.join(tmp, "out", "t.csv"), os.path.join(tmp, "out", "s.csv")
            os.makedirs(os.path.dirname(tcsv))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = ib.main(["run", "--dir", tmp, "--strategy", "random", "--params", "prob=0.05", "--min-rr", "1.5",
                              "--trades-csv", tcsv, "--skipped-csv", scsv, "--sims", "100", "--json"])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["symbols"], ["AAA", "BBB"])
            journal = disc.load_journal(tcsv)
            self.assertEqual(len(journal), out["metrics"]["trades"])
            self.assertAlmostEqual(sum(t["pnl"] for t in journal), out["metrics"]["net_pnl"], places=0)
            with contextlib.redirect_stdout(io.StringIO()) as txt:
                self.assertEqual(ib.main(["run", "--dir", tmp, "--strategy", "orb", "--symbols", "AAA"]), 0)
            self.assertIn("Research gates", txt.getvalue())

    def test_errors_exit_2(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(ib.main(["run", "--strategy", "orb"]), 2)
        self.assertIn("--csv", err.getvalue())


if __name__ == "__main__":
    unittest.main()
