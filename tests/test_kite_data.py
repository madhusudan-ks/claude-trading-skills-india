"""Kite Connect data adapter, fully offline: a fake Kite server stands in for api.kite.trade."""
import contextlib
import hashlib
import io
import json
import os
import pathlib
import re
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import date, datetime, timedelta
from unittest import mock

from _load import ROOT, load
from test_ta_intraday import make_rows

kd = load("broker-integration", "kite_data")
ta = load("technical-analysis", "ta")

INSTRUMENTS = (
    "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,"
    "instrument_type,segment,exchange\n"
    "408065,1594,INFY,INFOSYS,0,,0,0.05,1,EQ,NSE,NSE\n"
    "256265,1001,NIFTY 50,NIFTY 50,0,,0,0,0,EQ,INDICES,NSE\n"
    "2953217,11536,TCS,TATA CONSULTANCY SERV LT,0,,0,0.05,1,EQ,NSE,NSE\n"
)


class Resp:
    def __init__(self, body: bytes):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(url, code, obj):
    return urllib.error.HTTPError(url, code, "err", {}, io.BytesIO(json.dumps(obj).encode()))


QUOTE = {"instrument_token": 408065, "timestamp": "2026-12-10 10:36:01", "last_price": 1500.5,
         "depth": {"buy": [{"price": 1500.4, "quantity": 120, "orders": 3}] + [{"price": 0, "quantity": 0, "orders": 0}] * 4,
                   "sell": [{"price": 1500.6, "quantity": 80, "orders": 2}] + [{"price": 0, "quantity": 0, "orders": 0}] * 4}}


class FakeKite:
    """Serves 5-minute candles from `rows`, refuses ranges over `limit` days, logs every request."""

    def __init__(self, rows=(), limit=100, fail=None):
        self.rows, self.limit, self.fail = list(rows), limit, list(fail or [])
        self.log = []

    def __call__(self, req, timeout=30):
        u = urllib.parse.urlparse(req.full_url)
        q = dict(urllib.parse.parse_qsl(u.query))
        form = dict(urllib.parse.parse_qsl(req.data.decode())) if req.data else {}
        self.log.append({"method": req.get_method(), "path": u.path, "query": q, "query_raw": u.query, "form": form,
                         "headers": {k.lower(): v for k, v in req.header_items()}})
        if self.fail:
            code, obj = self.fail.pop(0)
            raise http_error(req.full_url, code, obj)
        if u.path == "/session/token":
            return Resp(json.dumps({"status": "success", "data": {"access_token": "tok-abcdef123"}}).encode())
        if u.path == "/user/profile":
            return Resp(json.dumps({"status": "success", "data": {"user_id": "AB1234"}}).encode())
        if u.path.startswith("/instruments/historical/"):
            a = datetime.strptime(q["from"], "%Y-%m-%d %H:%M:%S")
            b = datetime.strptime(q["to"], "%Y-%m-%d %H:%M:%S")
            if (b.date() - a.date()).days + 1 > self.limit:
                raise http_error(req.full_url, 400, {"status": "error", "error_type": "InputException",
                                                     "message": "interval exceeds max limit"})
            candles = [[r["date"].strftime("%Y-%m-%dT%H:%M:%S+0530"), r["open"], r["high"], r["low"],
                        r["close"], int(r["volume"])] for r in self.rows if a <= r["date"] <= b]
            return Resp(json.dumps({"status": "success", "data": {"candles": candles}}).encode())
        if u.path.startswith("/instruments/"):
            return Resp(INSTRUMENTS.encode())
        if u.path == "/quote":
            names = urllib.parse.parse_qs(u.query).get("i", [])
            data = {n: QUOTE for n in names if n != "NSE:NOPE"}
            return Resp(json.dumps({"status": "success", "data": data}).encode())
        raise AssertionError(f"unexpected path {u.path}")


def client(fake, token="tok-abcdef123"):
    clock = iter(range(0, 10_000_000)).__next__          # 1 s between calls: no throttle sleeps
    return kd.KiteClient("key123", token, opener=fake, sleep=lambda s: None, clock=lambda: float(clock()))


class TestAuth(unittest.TestCase):
    def test_checksum_and_login_url(self):
        self.assertEqual(kd.checksum("k", "r", "s"), hashlib.sha256(b"krs").hexdigest())
        self.assertEqual(kd.login_url("key123"), "https://kite.zerodha.com/connect/login?v=3&api_key=key123")

    def test_create_session(self):
        fake = FakeKite()
        c = kd.KiteClient("key123", opener=fake, sleep=lambda s: None)
        self.assertEqual(c.create_session("rt9", "sec"), "tok-abcdef123")
        call = fake.log[0]
        self.assertEqual((call["method"], call["path"]), ("POST", "/session/token"))
        self.assertEqual(call["form"]["checksum"], kd.checksum("key123", "rt9", "sec"))
        self.assertNotIn("sec", json.dumps(call))                 # the secret itself is never sent
        self.assertNotIn("authorization", call["headers"])

    def test_headers_on_data_calls(self):
        fake = FakeKite()
        client(fake).profile()
        h = fake.log[0]["headers"]
        self.assertEqual((h["x-kite-version"], h["authorization"]), ("3", "token key123:tok-abcdef123"))


class TestHistory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = make_rows(n_sessions=30)
        cls.first, cls.last = cls.rows[0]["date"].date(), cls.rows[-1]["date"].date()

    def test_windows_cover_range_without_gaps(self):
        w = kd.windows(date(2025, 1, 1), date(2025, 12, 31), 99)
        self.assertEqual(len(w), 4)
        self.assertEqual((w[0][0], w[-1][1]), (datetime(2025, 1, 1), datetime(2025, 12, 31, 23, 59, 59)))
        for (a, b), (c, _) in zip(w, w[1:]):
            self.assertEqual(c.date(), b.date() + timedelta(days=1))
        self.assertTrue(all((b.date() - a.date()).days + 1 <= 99 for a, b in w))

    def test_fetch_matches_source_and_stays_under_limit(self):
        fake = FakeKite(self.rows, limit=10)
        res = kd.fetch_history(client(fake), 408065, "5minute", self.first, self.last, chunk_days=7,
                               now=datetime.combine(self.last, datetime.min.time()) + timedelta(hours=18))
        self.assertEqual(res["rows"], self.rows)
        self.assertEqual(res["forming_dropped"], 0)
        self.assertEqual(res["requests"], len(kd.windows(self.first, self.last, 7)))
        self.assertTrue(all(c["path"] == "/instruments/historical/408065/5minute" for c in fake.log))

    def test_forming_candle_dropped(self):
        fake = FakeKite(self.rows)
        now = datetime.combine(self.last, datetime.min.time()) + timedelta(hours=10, minutes=3)
        res = kd.fetch_history(client(fake), 408065, "5minute", self.last, self.last, now=now)
        self.assertEqual(res["rows"][-1]["date"].strftime("%H:%M"), "09:55")   # 10:00 bar still forming
        self.assertGreater(res["forming_dropped"], 0)

    def test_throttle(self):
        sleeps, t = [], [0.0]
        c = kd.KiteClient("k", "t", opener=FakeKite(self.rows), sleep=lambda s: (sleeps.append(s), t.__setitem__(0, t[0] + s)),
                          clock=lambda: t[0])
        for _ in range(3):
            c.profile()
        self.assertEqual(len(sleeps), 2)
        self.assertTrue(all(abs(s - kd.MIN_GAP_S) < 1e-9 for s in sleeps))

    def test_merge_prefers_fresh(self):
        old = self.rows[:10]
        fresh = [dict(r, close=r["close"] + 1) for r in self.rows[5:15]]
        m = kd.merge(old, fresh)
        self.assertEqual(len(m), 15)
        self.assertEqual(m[7]["close"], self.rows[7]["close"] + 1)


class TestErrors(unittest.TestCase):
    def test_expired_token(self):
        fake = FakeKite(fail=[(403, {"status": "error", "error_type": "PermissionException",
                                     "message": "Insufficient permission for that call."})])
        with self.assertRaises(kd.KiteError) as e:
            client(fake).profile()
        self.assertIn("not allowed this data", str(e.exception))
        self.assertIn("Insufficient permission", str(e.exception))
        self.assertNotIn("expired or invalid", str(e.exception))
        fake = FakeKite(fail=[(403, {"status": "error", "error_type": "TokenException", "message": "expired"})])
        with self.assertRaisesRegex(kd.KiteError, "expire"):
            client(fake).profile()

    def test_rate_limit_retried(self):
        fake = FakeKite(fail=[(429, {"status": "error", "message": "Too many requests"})])
        self.assertEqual(client(fake).profile()["user_id"], "AB1234")
        self.assertEqual(len(fake.log), 2)

    def test_input_error_reported(self):
        fake = FakeKite(make_rows(2), limit=5)
        with self.assertRaisesRegex(kd.KiteError, "interval exceeds max limit"):
            client(fake).candles(1, "5minute", datetime(2026, 1, 1), datetime(2026, 3, 1))

    def test_bad_interval_and_chunk(self):
        with self.assertRaises(kd.KiteError):
            kd.fetch_history(client(FakeKite()), 1, "7minute", date(2026, 1, 1), date(2026, 1, 2))
        with self.assertRaises(kd.KiteError):
            kd.windows(date(2026, 1, 1), date(2026, 1, 2), 0)


class TestInstruments(unittest.TestCase):
    def test_find_token(self):
        rows = kd.parse_instruments(INSTRUMENTS)
        self.assertEqual(kd.find_token(rows, "infy")[0], 408065)
        self.assertEqual(kd.find_token(rows, "NIFTY 50")[0], 256265)
        with self.assertRaisesRegex(kd.KiteError, "Close matches: INFY"):
            kd.find_token(rows, "INFOSYS")


class TestDepth(unittest.TestCase):
    def test_depth_finds_start_and_limit(self):
        rows = make_rows(n_sessions=40)
        today = rows[-1]["date"].date()
        res = kd.depth_check(client(FakeKite(rows, limit=100)), 408065, today=today,
                             now=datetime.combine(today, datetime.min.time()) + timedelta(hours=18))
        self.assertEqual(res["earliest"], rows[0]["date"])
        self.assertFalse(res["enough_for_backtest"])
        self.assertIn("refused", res["per_request_limit"])
        self.assertEqual(res["recent_check"]["status"], "OK", res["recent_check"]["issues"])


class TestSecretsAndSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {"KITE_TOKEN_FILE": os.path.join(self.tmp.name, "tok"),
                    "KITE_DATA_DIR": os.path.join(self.tmp.name, "data")}

    def run_cli(self, argv, env, fake):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(kd, "_urlopen", fake), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for k in ("KITE_API_KEY", "KITE_API_SECRET", "KITE_ACCESS_TOKEN"):
                if k not in env:
                    os.environ.pop(k, None)
            code = kd.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_missing_key(self):
        code, _, err = self.run_cli(["login-url"], self.env, FakeKite())
        self.assertEqual(code, 2)
        self.assertIn("KITE_API_KEY is not set", err)

    def test_session_saves_token_and_never_prints_secrets(self):
        env = dict(self.env, KITE_API_KEY="key123", KITE_API_SECRET="supersecret99")
        code, out, err = self.run_cli(["session", "--request-token", "rt9"], env, FakeKite())
        self.assertEqual(code, 0)
        self.assertNotIn("tok-abcdef123", out + err)
        self.assertNotIn("supersecret99", out + err)
        saved = json.loads(pathlib.Path(env["KITE_TOKEN_FILE"]).read_text())["access_token"]
        self.assertEqual(saved, "tok-abcdef123")
        code, out, _ = self.run_cli(["status"], env, FakeKite())
        self.assertEqual(code, 0)
        self.assertIn("valid", out)
        self.assertNotIn("supersecret99", out)
        self.assertNotIn("tok-abcdef123", out)

    def test_env_token_wins(self):
        with mock.patch.dict(os.environ, dict(self.env, KITE_ACCESS_TOKEN="envtok")):
            self.assertEqual(kd.load_token(), ("envtok", "KITE_ACCESS_TOKEN"))

    def test_paths_inside_repo_refused(self):
        with mock.patch.dict(os.environ, {"KITE_TOKEN_FILE": str(ROOT / "tok"), "KITE_DATA_DIR": str(ROOT / "data")}):
            with self.assertRaisesRegex(kd.KiteError, "inside the repository"):
                kd.token_file()
            with self.assertRaisesRegex(kd.KiteError, "inside the repository"):
                kd.data_dir()

    def test_history_cli_writes_and_updates(self):
        rows = make_rows(n_sessions=12)
        last = rows[-1]["date"].date()
        env = dict(self.env, KITE_API_KEY="key123", KITE_ACCESS_TOKEN="envtok")
        fake = FakeKite(rows)
        code, out, _ = self.run_cli(["history", "INFY", "--from", str(rows[0]["date"].date()), "--to", str(last),
                                     "--json"], env, fake)
        self.assertEqual(code, 0)
        res = json.loads(out)
        self.assertEqual(res["bars"], len(rows))
        saved = ta.load_csv(res["file"])
        self.assertEqual([r["date"] for r in saved], [r["date"] for r in rows])
        code, out, _ = self.run_cli(["history", "INFY", "--to", str(last), "--json"], env, fake)  # update run
        self.assertEqual(json.loads(out)["bars"], len(rows))                                  # no duplicates

    def test_quote_and_spread(self):
        fake = FakeKite()
        data = client(fake).quote(["NSE:INFY", "NSE:TCS", "NSE:INFY", "NSE:NOPE"])
        self.assertEqual(fake.log[-1]["path"], "/quote")
        self.assertIn("i=NSE%3AINFY&i=NSE%3ATCS&i=NSE%3ANOPE", fake.log[-1]["query_raw"])
        self.assertEqual(sorted(data), ["NSE:INFY", "NSE:TCS"])
        sp = kd.spread(data["NSE:INFY"])
        self.assertEqual((sp["bid"], sp["ask"]), (1500.4, 1500.6))
        self.assertAlmostEqual(sp["spread_pct"], 0.2 / 1500.5 * 100)
        self.assertEqual(sp["timestamp"], datetime(2026, 12, 10, 10, 36, 1))
        empty = {"depth": {"buy": [{"price": 0}], "sell": [{"price": 1500.6}]}}
        self.assertIsNone(kd.spread(empty)["spread_pct"])
        self.assertIsNone(kd.spread(None)["spread_pct"])
        with self.assertRaises(kd.KiteError):
            client(FakeKite()).quote([f"NSE:S{k}" for k in range(501)])

    def test_no_order_endpoints(self):
        src = (ROOT / "skills/broker-integration/scripts/kite_data.py").read_text(encoding="utf-8")
        paths = set(re.findall(r'self\.request\("(?:GET|POST)", f?"([^"]+)"', src))
        allowed = ("/session/token", "/user/profile", "/instruments/", "/quote")
        self.assertTrue(paths and all(p.startswith(allowed) for p in paths), paths)
        for banned in ("/orders", "/gtt", "/portfolio", "DELETE", "PUT"):
            self.assertNotIn(banned, src)


if __name__ == "__main__":
    unittest.main()
