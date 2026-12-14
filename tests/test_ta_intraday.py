"""Intraday indicators in technical-analysis/ta.py: VWAP, relative volume, resampling, data checks.

The look-ahead tests are the important ones: a value at bar i may use bars 0..i only.
"""
import contextlib
import csv
import io
import json
import os
import random
import tempfile
import unittest
from datetime import date, datetime, timedelta

from _load import load

ta = load("technical-analysis", "ta")


def bar(ts, o, h, l, c, v):
    return {"date": datetime.fromisoformat(ts), "open": o, "high": h, "low": l, "close": c, "volume": v}


def trading_days(n, start=date(2026, 9, 1)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def make_rows(n_sessions=25, seed=7, interval=5):
    """Deterministic synthetic NSE session bars: 09:15 to 15:25 starts, U-shaped volume."""
    rng = random.Random(seed)
    rows, price = [], 500.0
    per = ta.SESSION_MINUTES // interval
    for d in trading_days(n_sessions):
        price *= 1 + rng.uniform(-0.01, 0.01)               # overnight gap
        for b in range(per):
            t = datetime(d.year, d.month, d.day, 9, 15) + timedelta(minutes=interval * b)
            o = price
            c = o * (1 + rng.uniform(-0.004, 0.004))
            h, l = max(o, c) * (1 + rng.uniform(0, 0.002)), min(o, c) * (1 - rng.uniform(0, 0.002))
            u = abs(b - per / 2) / (per / 2)                  # 1 at the open and close, 0 at midday
            v = round((2000 + 6000 * u * u) * rng.uniform(0.6, 1.4))
            rows.append({"date": t, "open": o, "high": h, "low": l, "close": c, "volume": float(v)})
            price = c
    return rows


def three_bar_sessions(vols_per_session):
    """Sessions of 09:15 / 09:20 / 09:25 bars with the given volumes (None = bar missing)."""
    rows = []
    for d, vols in zip(trading_days(len(vols_per_session)), vols_per_session):
        for k, v in enumerate(vols):
            if v is None:
                continue
            t = datetime(d.year, d.month, d.day, 9, 15) + timedelta(minutes=5 * k)
            rows.append({"date": t, "open": 100, "high": 101, "low": 99, "close": 100, "volume": float(v)})
    return rows


class TestVwap(unittest.TestCase):
    def test_by_hand_and_session_reset(self):
        rows = [bar("2026-12-01 09:15", 9, 10, 8, 9, 100),       # typical price 9
                bar("2026-12-01 09:20", 11, 12, 10, 11, 300),    # typical price 11 -> 4200/400
                bar("2026-12-01 09:25", 11, 12, 10, 11, 0),      # no volume: keeps 10.5
                bar("2026-12-02 09:15", 20, 21, 19, 20, 0),      # new session, nothing traded yet
                bar("2026-12-02 09:20", 20, 21, 19, 20, 10)]
        self.assertEqual(ta.session_vwap(rows), [9.0, 10.5, 10.5, None, 20.0])

    def test_prev_day_levels(self):
        rows = [bar("2026-12-01 09:15", 10, 12, 9, 11, 1), bar("2026-12-01 09:20", 11, 13, 10, 12, 1),
                bar("2026-12-02 09:15", 12, 12.5, 11, 12, 1)]
        pdh, pdl, pdc = ta.prev_day_levels(rows)
        self.assertEqual((pdh, pdl, pdc), ([None, None, 13], [None, None, 9], [None, None, 12]))


class TestRelativeVolume(unittest.TestCase):
    def test_by_hand(self):
        rows = three_bar_sessions([[100, 50, 50]] * 11 + [[200, 50, 50]])
        rv, brv = ta.relative_volume(rows, days=20, min_days=10)
        self.assertTrue(all(x is None for x in rv[:30]))          # sessions 1-10: under 10 earlier days
        self.assertEqual(rv[30:33], [1.0, 1.0, 1.0])              # session 11: 10 earlier days, all equal
        self.assertAlmostEqual(rv[33], 200 / 100)
        self.assertAlmostEqual(rv[34], 250 / 150)
        self.assertAlmostEqual(rv[35], 300 / 200)
        self.assertEqual((brv[33], brv[34], brv[35]), (2.0, 1.0, 1.0))

    def test_missing_bar_uses_clock_time(self):
        rows = three_bar_sessions([[100, 50, 50]] * 11 + [[200, None, 50]])
        rv, brv = ta.relative_volume(rows, days=20, min_days=10)
        self.assertAlmostEqual(rv[-1], 250 / 200)                 # 09:25: 200+50 today vs 200 usual
        self.assertEqual(brv[-1], 1.0)

    def test_short_session_left_out(self):
        normal = ta.relative_volume(three_bar_sessions([[100, 50, 50]] * 11 + [[200, 50, 50]]))[0]
        with_half_day = three_bar_sessions([[100, 50, 50]] * 5 + [[9000, None, None]] + [[100, 50, 50]] * 6
                                           + [[200, 50, 50]])
        self.assertEqual(ta.relative_volume(with_half_day)[0][-3:], normal[-3:])

    def test_lookback_window(self):
        # 15 quiet sessions, then 10 at double volume: with days=10 only the busy ones count
        rows = three_bar_sessions([[100, 50, 50]] * 15 + [[200, 100, 100]] * 10 + [[200, 100, 100]])
        self.assertAlmostEqual(ta.relative_volume(rows, days=10, min_days=10)[0][-1], 1.0)
        with self.assertRaises(ValueError):
            ta.relative_volume(rows, days=5, min_days=10)


class TestNoLookAhead(unittest.TestCase):
    """Every intraday feature at bar k must be identical whatever happens after bar k."""

    @classmethod
    def setUpClass(cls):
        cls.rows = make_rows()
        cls.full = ta.compute_intraday(cls.rows)
        per = ta.SESSION_MINUTES // 5
        n = len(cls.rows)
        cls.cuts = [0, 1, per - 1, per, per + 1, 10 * per + 37, 11 * per - 1, 11 * per, 20 * per + 5, n - 2]

    def test_rvol_is_populated(self):
        self.assertTrue(any(x is not None for x in self.full["rvol"]))
        self.assertTrue(any(x is not None for x in self.full["bar_rvol"]))

    def test_truncation(self):
        for k in self.cuts:
            part = ta.compute_intraday(self.rows[:k + 1])
            for key, vals in self.full.items():
                with self.subTest(cut=k, key=key):
                    self.assertEqual(part[key], vals[:k + 1])

    def test_mutating_the_future(self):
        rng = random.Random(99)
        for k in self.cuts:
            rows = [dict(r) for r in self.rows]
            for r in rows[k + 1:]:
                f = rng.uniform(0.5, 1.5)
                r.update(open=r["open"] * f, high=r["high"] * f * 1.01, low=r["low"] * f * 0.99,
                         close=r["close"] * f, volume=r["volume"] * rng.uniform(0, 5))
            mut = ta.compute_intraday(rows)
            for key, vals in self.full.items():
                with self.subTest(cut=k, key=key):
                    self.assertEqual(mut[key][:k + 1], vals[:k + 1])

    def test_resample_has_no_look_ahead(self):
        full = ta.resample_intraday(self.rows, 15)
        part = ta.resample_intraday(self.rows[:76], 15)      # day 2's 09:15 bar only
        self.assertEqual(part[:-1], full[:len(part) - 1])
        self.assertTrue(part[-1]["partial"])
        self.assertEqual(part[-1]["close"], self.rows[75]["close"])


class TestResample(unittest.TestCase):
    def setUp(self):
        self.rows = make_rows(n_sessions=2)

    def test_15_minute(self):
        out = ta.resample_intraday(self.rows, 15)
        day1 = [b for b in out if b["date"].date() == self.rows[0]["date"].date()]
        self.assertEqual(len(day1), 25)
        self.assertEqual((day1[0]["date"].strftime("%H:%M"), day1[-1]["date"].strftime("%H:%M")), ("09:15", "15:15"))
        first = self.rows[:3]
        b = day1[0]
        self.assertEqual((b["open"], b["close"], b["bars"]), (first[0]["open"], first[2]["close"], 3))
        self.assertEqual(b["high"], max(r["high"] for r in first))
        self.assertEqual(b["low"], min(r["low"] for r in first))
        self.assertEqual(b["volume"], sum(r["volume"] for r in first))
        self.assertFalse(any(x["partial"] for x in out))

    def test_partial_and_last_bucket(self):
        self.assertTrue(ta.resample_intraday(self.rows[:-2], 15)[-1]["partial"])
        thirty = ta.resample_intraday(self.rows, 30)
        last = [b for b in thirty if b["date"].date() == self.rows[0]["date"].date()][-1]
        self.assertEqual((last["date"].strftime("%H:%M"), last["bars"], last["partial"]), ("15:15", 3, False))

    def test_bad_sizes(self):
        with self.assertRaises(ValueError):
            ta.resample_intraday(self.rows, 7)
        with self.assertRaises(ValueError):
            ta.resample_intraday([bar("2026-12-01 00:00", 1, 1, 1, 1, 1), bar("2026-12-02 00:00", 1, 1, 1, 1, 1)])


class TestCheckIntraday(unittest.TestCase):
    def setUp(self):
        self.rows = make_rows(n_sessions=3)
        self.after_close = datetime.combine(self.rows[-1]["date"].date(), datetime.min.time()) + timedelta(hours=16)

    def kinds(self, rows, now):
        return {i["kind"] for i in ta.check_intraday(rows, now)["issues"]}

    def test_clean_data(self):
        r = ta.check_intraday(self.rows, self.after_close)
        self.assertEqual(r["status"], "OK", r["issues"])
        self.assertEqual((r["interval_min"], r["bars_per_session"], r["sessions"]), (5, 75, 3))
        self.assertEqual(r["last_bar_closes"].strftime("%H:%M"), "15:30")
        self.assertIn("complete at 15:30", r["convention"])

    def test_problems_found(self):
        rows = [dict(r) for r in self.rows]
        del rows[100:104]                                      # gap on day 2
        rows[10]["volume"] = 0
        rows[20]["high"] = rows[20]["low"] - 1
        rows.insert(0, dict(rows[0], date=rows[0]["date"].replace(hour=9, minute=0)))
        self.assertEqual(self.kinds(rows, self.after_close),
                         {"missing-bars", "zero-volume", "bad-ohlc", "outside-session"})

    def test_end_stamped_bars(self):
        shifted = [dict(r, date=r["date"] + timedelta(minutes=5)) for r in self.rows]
        self.assertIn("end-stamped", self.kinds(shifted, self.after_close + timedelta(minutes=5)))

    def test_daily_data(self):
        daily = [bar(f"2026-12-0{d} 00:00", 1, 2, 1, 1.5, 10) for d in (1, 2, 3)]
        self.assertIn("not-intraday", self.kinds(daily, datetime(2026, 12, 4, 10, 0)))

    def test_stale_and_forming(self):
        day = self.rows[-1]["date"].date()
        today = [r for r in self.rows if r["date"].date() == day]
        upto_1000 = self.rows[:len(self.rows) - len(today)] + [r for r in today if r["date"].strftime("%H:%M") <= "10:00"]
        at = lambda hh, mm: datetime(day.year, day.month, day.day, hh, mm)
        self.assertEqual(ta.check_intraday(upto_1000, at(10, 6))["status"], "OK")    # 10:00 bar closed 10:05
        self.assertIn("forming-bar", self.kinds(upto_1000, at(10, 3)))             # 10:00 bar still forming
        self.assertIn("stale", self.kinds(upto_1000, at(11, 0)))                   # nothing since 10:05


class TestCli(unittest.TestCase):
    def test_intraday_command(self):
        rows = make_rows(n_sessions=12)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bars.csv")
            with open(path, "w", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["Date", "Open", "High", "Low", "Close", "Volume"])
                for r in rows:
                    w.writerow([r["date"].isoformat(sep=" "), r["open"], r["high"], r["low"], r["close"], r["volume"]])
            last_day = rows[-1]["date"].date()
            now = f"{last_day} 16:00"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = ta.main(["intraday", "--csv", path, "--now", now, "--rows", "3", "--json"])
            self.assertEqual(code, 0)
            res = json.loads(out.getvalue())
            self.assertEqual(res["check"]["status"], "OK")
            self.assertEqual(len(res["bars"]), 3)
            self.assertIsNotNone(res["bars"][-1]["rvol"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = ta.main(["intraday", "--csv", path, "--now", now, "--resample", "15"])
            self.assertEqual(code, 0)
            self.assertIn("Resampled to 15-minute bars", out.getvalue())
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(ta.main(["intraday", "--csv", path, "--resample", "7"]), 2)
            # At 15:27 the 15:25 bar is still forming: it is left out, and the 15:15 15-minute bar is partial
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ta.main(["intraday", "--csv", path, "--now", f"{last_day} 15:27", "--resample", "15", "--json"])
            res = json.loads(out.getvalue())
            self.assertTrue(res["check"]["dropped_forming_bar"].endswith("15:25:00"))
            last = res["bars"][-1]
            self.assertEqual((last["date"][-8:], last["partial"]), ("15:15:00", True))


class TestBarsPerSession(unittest.TestCase):
    def session(self, interval, drop=None):
        rows, t = [], datetime(2026, 9, 1, 9, 15)
        while t.hour * 60 + t.minute < 15 * 60 + 30:
            if t.strftime("%H:%M") != drop:
                rows.append({"date": t, "open": 100, "high": 101, "low": 99, "close": 100, "volume": 1000})
            t += timedelta(minutes=interval)
        return rows

    def test_intervals_that_do_not_divide_the_session(self):
        for iv, n in ((10, 38), (60, 7), (5, 75), (15, 25)):
            rows = self.session(iv)
            self.assertEqual(len(rows), n)
            chk = ta.check_intraday(rows, now=datetime(2026, 9, 2, 20, 0))
            self.assertEqual(chk["bars_per_session"], n, iv)
            self.assertNotIn("missing-bars", {i["kind"] for i in chk["issues"]}, iv)
        for iv, drop in ((10, "15:25"), (60, "15:15")):
            chk = ta.check_intraday(self.session(iv, drop), now=datetime(2026, 9, 2, 20, 0))
            self.assertIn("missing-bars", {i["kind"] for i in chk["issues"]}, iv)


if __name__ == "__main__":
    unittest.main()
