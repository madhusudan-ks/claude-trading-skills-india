#!/usr/bin/env python3
"""Read-only Kite Connect data adapter: login, instruments, historical candles, depth check.

Zero dependencies (Python 3.10+ stdlib). Needs a paid Kite Connect app (historical data is not in
the free Personal plan). This script NEVER places, modifies or cancels orders: it only calls the
session, profile, instruments and historical-candle endpoints.

Secrets come from the environment, never from arguments or files in the repo:
  KITE_API_KEY       app's API key                     (required)
  KITE_API_SECRET    app's API secret                  (only for `session`)
  KITE_ACCESS_TOKEN  today's access token              (optional: overrides the token file)
  KITE_TOKEN_FILE    where `session` saves the token   (default ~/.kite/access_token)
  KITE_DATA_DIR      where candles and instruments go  (default ~/.kite/data)

Daily flow (access tokens expire every day):
  python3 kite_data.py login-url                      # open it, log in, copy request_token from the redirect
  python3 kite_data.py session --request-token XXXX   # exchanges it and saves today's token
  python3 kite_data.py status                         # checks the token works
  python3 kite_data.py history INFY --interval 5minute --from 2025-01-01
  python3 kite_data.py depth INFY --interval 5minute  # how far back does history go? limits? data OK?
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

API_ROOT = "https://api.kite.trade"
LOGIN_URL = "https://kite.zerodha.com/connect/login"
REPO_ROOT = Path(__file__).resolve().parents[3]
SKILLS_DIR = Path(__file__).resolve().parents[2]

# Days per historical request. Not stated on Kite's historical-API page (checked Dec 2026); these
# are the commonly reported limits. `depth` probes the 5-minute limit; override with --chunk-days.
MAX_DAYS = {"minute": 60, "3minute": 100, "5minute": 100, "10minute": 100, "15minute": 200,
            "30minute": 200, "60minute": 400, "day": 2000}
INTERVAL_MIN = {"minute": 1, "3minute": 3, "5minute": 5, "10minute": 10, "15minute": 15,
                "30minute": 30, "60minute": 60, "day": None}
MIN_GAP_S = 0.35            # Kite allows about 3 historical requests a second
RETRIES = 3
QUOTE_MAX = 500


def _sibling(skill: str, script: str):
    name = f"_kite_dep_{script}"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SKILLS_DIR / skill / "scripts" / f"{script}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ta = _sibling("technical-analysis", "ta")


class KiteError(RuntimeError):
    """A clear one-line problem the CLI prints as `error: ...` (never contains a secret)."""


# --------------------------------------------------------------------------- secrets and paths
def mask(secret: str | None) -> str:
    if not secret:
        return "(not set)"
    return f"set ({len(secret)} chars, ends …{secret[-2:]})" if len(secret) > 6 else "set"


def env(name: str, required: bool = True) -> str | None:
    val = (os.environ.get(name) or "").strip()
    if required and not val:
        raise KiteError(f"{name} is not set. Set it as an environment variable (see the skill's setup "
                        "section); never paste it into chat or a file in the repo.")
    return val or None


def _home_path(var: str, default: Path) -> Path:
    p = Path(os.environ.get(var) or default).expanduser().resolve()
    if p == REPO_ROOT or REPO_ROOT in p.parents:
        raise KiteError(f"{var} points inside the repository ({p}). Keep tokens and downloaded data "
                        "outside it so they can never be committed.")
    return p


def token_file() -> Path:
    return _home_path("KITE_TOKEN_FILE", Path.home() / ".kite" / "access_token")


def data_dir() -> Path:
    return _home_path("KITE_DATA_DIR", Path.home() / ".kite" / "data")


def save_token(token: str, path: Path | None = None) -> Path:
    path = path or token_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"access_token": token, "created": datetime.now().isoformat(timespec="seconds")})
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(payload)
    return path


def load_token() -> tuple[str, str]:
    """(access_token, source). KITE_ACCESS_TOKEN wins over the token file."""
    tok = env("KITE_ACCESS_TOKEN", required=False)
    if tok:
        return tok, "KITE_ACCESS_TOKEN"
    path = token_file()
    if not path.exists():
        raise KiteError("No access token: run `kite_data.py session --request-token ...` after logging in "
                        "(or set KITE_ACCESS_TOKEN).")
    try:
        tok = json.loads(path.read_text(encoding="utf-8"))["access_token"]
    except (ValueError, KeyError) as e:
        raise KiteError(f"Token file {path} is unreadable; run `session` again.") from e
    return tok, str(path)


def checksum(api_key: str, request_token: str, api_secret: str) -> str:
    return hashlib.sha256((api_key + request_token + api_secret).encode()).hexdigest()


def login_url(api_key: str) -> str:
    return f"{LOGIN_URL}?{urllib.parse.urlencode({'v': 3, 'api_key': api_key})}"


# --------------------------------------------------------------------------- HTTP client
def _urlopen(req: urllib.request.Request, timeout: float = 30):
    return urllib.request.urlopen(req, timeout=timeout)


class KiteClient:
    """Minimal read-only client. `opener`, `sleep` and `clock` are injectable for offline tests."""

    def __init__(self, api_key: str, access_token: str | None = None, opener=None,
                 sleep=time.sleep, clock=time.monotonic):
        self.api_key, self.access_token = api_key, access_token
        self.opener, self.sleep, self.clock = opener, sleep, clock
        self._last = None
        self.requests = 0

    def _headers(self) -> dict:
        h = {"X-Kite-Version": "3", "User-Agent": "india-trading-skills/kite_data"}
        if self.access_token:
            h["Authorization"] = f"token {self.api_key}:{self.access_token}"
        return h

    def _throttle(self) -> None:
        if self._last is not None:
            wait = MIN_GAP_S - (self.clock() - self._last)
            if wait > 0:
                self.sleep(wait)
        self._last = self.clock()

    def request(self, method: str, path: str, params: dict | None = None, form: dict | None = None,
                raw: bool = False):
        url = API_ROOT + path + (("?" + urllib.parse.urlencode(params, doseq=True)) if params else "")
        body = urllib.parse.urlencode(form).encode() if form else None
        for attempt in range(RETRIES + 1):
            self._throttle()
            self.requests += 1
            req = urllib.request.Request(url, data=body, method=method, headers=self._headers())
            try:
                with (self.opener or _urlopen)(req) as resp:
                    data = resp.read()
                break
            except urllib.error.HTTPError as e:
                info = _kite_message(e)
                if e.code == 429 and attempt < RETRIES:
                    self.sleep(1.0 * (attempt + 1))
                    continue
                if "TokenException" in info:
                    raise KiteError("Kite rejected the access token (expired or invalid). Tokens expire "
                                    "daily: run `login-url` and `session` again.") from None
                if "PermissionException" in info:
                    raise KiteError(f"Kite refused {path}: {info}. Your app is not allowed this data "
                                    "(historical candles and quotes need the paid Connect plan); logging in "
                                    "again will not fix it. Check the app's plan on developers.kite.trade.") from None
                if e.code == 403:
                    raise KiteError(f"Kite answered HTTP 403 for {path}: {info}. Either the token expired "
                                    "(run `login-url` and `session` again) or the app lacks permission for "
                                    "this data.") from None
                raise KiteError(f"Kite answered HTTP {e.code} for {path}: {info}") from None
            except urllib.error.URLError as e:
                if attempt < RETRIES:
                    self.sleep(1.0 * (attempt + 1))
                    continue
                raise KiteError(f"Could not reach Kite ({getattr(e, 'reason', e)}).") from None
        if raw:
            return data.decode("utf-8")
        try:
            obj = json.loads(data)
        except ValueError:
            raise KiteError(f"Kite sent a non-JSON reply for {path}.") from None
        if obj.get("status") != "success":
            raise KiteError(f"Kite error for {path}: {obj.get('error_type', '')} {obj.get('message', '')}".strip())
        return obj.get("data")

    # -- endpoints (read-only)
    def create_session(self, request_token: str, api_secret: str) -> str:
        data = self.request("POST", "/session/token", form={
            "api_key": self.api_key, "request_token": request_token,
            "checksum": checksum(self.api_key, request_token, api_secret)})
        tok = (data or {}).get("access_token")
        if not tok:
            raise KiteError("Kite did not return an access token.")
        self.access_token = tok
        return tok

    def profile(self) -> dict:
        return self.request("GET", "/user/profile")

    def instruments_csv(self, exchange: str = "NSE") -> str:
        return self.request("GET", f"/instruments/{exchange}", raw=True)

    def candles(self, token: int, interval: str, start: datetime, end: datetime) -> list:
        data = self.request("GET", f"/instruments/historical/{token}/{interval}", params={
            "from": start.strftime("%Y-%m-%d %H:%M:%S"), "to": end.strftime("%Y-%m-%d %H:%M:%S"),
            "continuous": 0, "oi": 0})
        return (data or {}).get("candles") or []

    def quote(self, instruments: list) -> dict:
        """Full market quotes (last price, 5-level depth) for up to 500 'NSE:SYMBOL' names. Read-only."""
        names = list(dict.fromkeys(instruments))
        if not names:
            return {}
        if len(names) > QUOTE_MAX:
            raise KiteError(f"at most {QUOTE_MAX} instruments per quote call; got {len(names)}")
        return self.request("GET", "/quote", params={"i": names}) or {}


def _kite_message(e: urllib.error.HTTPError) -> str:
    try:
        obj = json.loads(e.read() or b"{}")
        return f"{obj.get('error_type', '')} {obj.get('message', '')}".strip() or e.reason
    except (ValueError, OSError):
        return str(e.reason)
    finally:
        e.close()


def spread(q: dict | None) -> dict:
    """Best bid/ask and the spread as % of the mid from one quote. An empty side (price 0) = unknown."""
    depth = (q or {}).get("depth") or {}
    bid = next((float(x["price"]) for x in depth.get("buy") or [] if x.get("price")), None)
    ask = next((float(x["price"]) for x in depth.get("sell") or [] if x.get("price")), None)
    ts = (q or {}).get("timestamp")
    out = {"bid": bid, "ask": ask, "last_price": (q or {}).get("last_price"), "spread_pct": None,
           "timestamp": ta.parse_ts(ts) if ts else None}
    if bid and ask and ask >= bid:
        out["spread_pct"] = (ask - bid) / ((ask + bid) / 2) * 100
    return out


# --------------------------------------------------------------------------- instruments
def parse_instruments(text: str) -> list[dict]:
    return list(csv.DictReader(text.splitlines()))


def instruments(client: KiteClient, exchange: str = "NSE", refresh: bool = False,
                max_age_h: float = 20) -> list[dict]:
    """Instrument dump, cached once a day in KITE_DATA_DIR (tokens can change after corporate actions)."""
    path = data_dir() / f"instruments-{exchange}.csv"
    if not refresh and path.exists() and time.time() - path.stat().st_mtime < max_age_h * 3600:
        return parse_instruments(path.read_text(encoding="utf-8"))
    text = client.instruments_csv(exchange)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return parse_instruments(text)


def find_token(rows: list[dict], symbol: str, exchange: str = "NSE") -> tuple[int, dict]:
    sym = symbol.strip().upper()
    hits = [r for r in rows if r.get("tradingsymbol", "").upper() == sym and r.get("exchange", exchange) == exchange]
    eq = [r for r in hits if r.get("instrument_type") == "EQ"] or [r for r in hits if r.get("segment") == "INDICES"]
    pick = eq or hits
    if not pick:
        near = sorted({r["tradingsymbol"] for r in rows if r.get("tradingsymbol", "").upper().startswith(sym[:3])})[:5]
        raise KiteError(f"{sym} not found on {exchange}." + (f" Close matches: {', '.join(near)}" if near else ""))
    return int(pick[0]["instrument_token"]), pick[0]


# --------------------------------------------------------------------------- history
def windows(start: date, end: date, chunk_days: int) -> list[tuple[datetime, datetime]]:
    """Inclusive day ranges of at most chunk_days days each, oldest first."""
    if chunk_days < 1:
        raise KiteError("--chunk-days must be at least 1")
    out, d = [], start
    while d <= end:
        last = min(end, d + timedelta(days=chunk_days - 1))
        out.append((datetime.combine(d, datetime.min.time()), datetime.combine(last, datetime.max.time().replace(microsecond=0))))
        d = last + timedelta(days=1)
    return out


def to_rows(candles: list) -> list[dict]:
    rows = []
    for c in candles:
        ts, o, h, l, cl = c[:5]
        v = c[5] if len(c) > 5 else 0
        rows.append({"date": ta.parse_ts(ts), "open": float(o), "high": float(h), "low": float(l),
                     "close": float(cl), "volume": float(v or 0)})
    return rows


def drop_forming(rows: list[dict], interval: str, now: datetime) -> tuple[list[dict], int]:
    """Remove candles that had not closed by `now` (Kite returns the current, still-forming one)."""
    mins = INTERVAL_MIN.get(interval)
    if mins is None:
        keep = [r for r in rows if r["date"].date() < now.date() or now.time() >= ta.SESSION_CLOSE]
    else:
        keep = [r for r in rows if r["date"] + timedelta(minutes=mins) <= now]
    return keep, len(rows) - len(keep)


def fetch_history(client: KiteClient, token: int, interval: str, start: date, end: date,
                  chunk_days: int | None = None, now: datetime | None = None, progress=None) -> dict:
    if interval not in MAX_DAYS:
        raise KiteError(f"interval must be one of {', '.join(MAX_DAYS)}")
    chunk = chunk_days or MAX_DAYS[interval] - 1          # one day of headroom under the limit
    allrows: list = []
    wins = windows(start, end, chunk)
    for k, (a, b) in enumerate(wins, 1):
        allrows += to_rows(client.candles(token, interval, a, b))
        if progress:
            progress(k, len(wins), a, b)
    rows = ta._clean(allrows)
    now = now or datetime.now(ta.IST).replace(tzinfo=None)
    rows, dropped = drop_forming(rows, interval, now)
    return {"rows": rows, "requests": len(wins), "forming_dropped": dropped}


def write_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["Date", "Open", "High", "Low", "Close", "Volume"])
        for r in rows:
            w.writerow([r["date"].isoformat(sep=" "), r["open"], r["high"], r["low"], r["close"], int(r["volume"])])


def merge(old: list[dict], new: list[dict]) -> list[dict]:
    by = {r["date"]: r for r in old}
    by.update({r["date"]: r for r in new})        # fresh data wins (late corrections)
    return [by[k] for k in sorted(by)]


# --------------------------------------------------------------------------- depth check
def depth_check(client: KiteClient, token: int, interval: str = "5minute", max_years: int = 10,
                today: date | None = None, now: datetime | None = None, probe_limit: bool = True,
                progress=None) -> dict:
    """Walk back chunk by chunk until history runs out; probe the per-request limit; check the data."""
    today = today or datetime.now(ta.IST).date()
    chunk = MAX_DAYS[interval] - 1
    earliest, empty_run, end, req = None, 0, today, 0
    floor = today - timedelta(days=365 * max_years)
    while end > floor and empty_run < 2:
        start = max(floor, end - timedelta(days=chunk - 1))
        c = client.candles(token, interval, datetime.combine(start, datetime.min.time()),
                           datetime.combine(end, datetime.max.time().replace(microsecond=0)))
        req += 1
        if c:
            earliest = to_rows(c[:1])[0]["date"]
            empty_run = 0
        else:
            empty_run += 1
        if progress:
            progress(start, end, len(c))
        end = start - timedelta(days=1)
    limit = None
    if probe_limit:
        over = MAX_DAYS[interval] + 1
        a = datetime.combine(today - timedelta(days=over - 1), datetime.min.time())
        b = datetime.combine(today, datetime.max.time().replace(microsecond=0))
        try:
            client.candles(token, interval, a, b)
            limit = f"a {over}-day request was accepted: the limit is above {MAX_DAYS[interval]} days"
        except KiteError as e:
            limit = f"a {over}-day request was refused, so {MAX_DAYS[interval]} days is the cap ({e})"
        req += 1
    recent = fetch_history(client, token, interval, today - timedelta(days=45), today, now=now)
    req += recent["requests"]
    check = ta.check_intraday(recent["rows"], now) if recent["rows"] else None
    years = ((datetime.combine(today, datetime.min.time()) - earliest).days / 365.25) if earliest else 0
    return {"interval": interval, "earliest": earliest, "years_available": round(years, 2),
            "hit_floor": bool(earliest) and earliest.date() <= floor + timedelta(days=chunk),
            "enough_for_backtest": years >= 2, "per_request_limit": limit, "requests": req,
            "recent_bars": len(recent["rows"]), "recent_check": check}


# --------------------------------------------------------------------------- CLI
def _client(need_token: bool = True) -> tuple[KiteClient, str]:
    key = env("KITE_API_KEY")
    if not need_token:
        return KiteClient(key), ""
    tok, src = load_token()
    return KiteClient(key, tok), src


def _date(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a date (YYYY-MM-DD): {text!r}") from None


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Read-only Kite Connect data adapter (no order endpoints)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login-url", help="print the Kite login URL for your app")
    s = sub.add_parser("session", help="exchange a request_token for today's access token")
    s.add_argument("--request-token", required=True)
    sub.add_parser("status", help="show which secrets are set and test the token")
    i = sub.add_parser("instruments", help="download and cache the instrument list")
    i.add_argument("--exchange", default="NSE")
    i.add_argument("--find", help="look up one symbol's instrument token")
    for name in ("history", "depth"):
        h = sub.add_parser(name)
        h.add_argument("symbol")
        h.add_argument("--exchange", default="NSE")
        h.add_argument("--interval", default="5minute", choices=list(MAX_DAYS))
        h.add_argument("--json", action="store_true")
    hist = sub.choices["history"]
    hist.add_argument("--from", dest="start", type=_date, help="YYYY-MM-DD (default: continue the saved file, "
                      "else 365 days back)")
    hist.add_argument("--to", dest="end", type=_date, help="YYYY-MM-DD (default today)")
    hist.add_argument("--chunk-days", type=int, help="days per request (default: the interval's limit - 1)")
    hist.add_argument("--out", help="CSV path (default KITE_DATA_DIR/SYMBOL-INTERVAL.csv)")
    sub.choices["depth"].add_argument("--max-years", type=int, default=10)
    q = sub.add_parser("quote", help="best bid/ask and spread (read-only market quote)")
    q.add_argument("symbols", nargs="+")
    q.add_argument("--exchange", default="NSE")
    q.add_argument("--json", action="store_true")
    a = p.parse_args(argv)

    try:
        if a.cmd == "login-url":
            print(login_url(env("KITE_API_KEY")))
            print("Log in, then copy `request_token` from the redirect URL and run:\n"
                  "  kite_data.py session --request-token <value>")
            return 0
        if a.cmd == "session":
            client, _ = _client(need_token=False)
            tok = client.create_session(a.request_token.strip(), env("KITE_API_SECRET"))
            path = save_token(tok)
            print(f"Access token saved to {path} ({mask(tok)}). It expires daily; repeat login each trading day.")
            return 0
        if a.cmd == "status":
            print(f"KITE_API_KEY      {mask(env('KITE_API_KEY', required=False))}")
            print(f"KITE_API_SECRET   {mask(env('KITE_API_SECRET', required=False))}")
            print(f"KITE_ACCESS_TOKEN {mask(env('KITE_ACCESS_TOKEN', required=False))}")
            print(f"Token file        {token_file()}{' (exists)' if token_file().exists() else ' (none)'}")
            print(f"Data dir          {data_dir()}")
            client, src = _client()
            client.profile()
            print(f"Token from {src}: valid (profile call succeeded).")
            return 0
        if a.cmd == "instruments":
            client, _ = _client()
            rows = instruments(client, a.exchange, refresh=True)
            print(f"{len(rows)} {a.exchange} instruments cached in {data_dir()}")
            if a.find:
                tok, row = find_token(rows, a.find, a.exchange)
                print(f"{row['tradingsymbol']}: instrument_token {tok} ({row.get('name', '')}, "
                      f"{row.get('instrument_type', '')}, tick {row.get('tick_size', '')})")
            return 0

        if a.cmd == "quote":
            client, _ = _client()
            names = [f"{a.exchange}:{x.strip().upper()}" for x in a.symbols]
            data = client.quote(names)
            out = {n: spread(data.get(n)) for n in names}
            if a.json:
                print(json.dumps(out, indent=2, default=str))
            else:
                for n, r in out.items():
                    if r["bid"] is None and r["ask"] is None and n not in data:
                        print(f"{n}: no quote returned")
                        continue
                    sp = "n/a" if r["spread_pct"] is None else f"{r['spread_pct']:.3f}%"
                    print(f"{n}: last {r['last_price']} bid {r['bid']} ask {r['ask']} spread {sp} "
                          f"(exchange time {r['timestamp']})")
            return 0
        client, _ = _client()
        token, row = find_token(instruments(client, a.exchange), a.symbol, a.exchange)
        if a.cmd == "history":
            out = Path(a.out).expanduser().resolve() if a.out else data_dir() / f"{row['tradingsymbol']}-{a.interval}.csv"
            old = ta.load_csv(str(out)) if out.exists() else []
            end = a.end or datetime.now(ta.IST).date()
            start = a.start or (old[-1]["date"].date() if old else end - timedelta(days=365))
            res = fetch_history(client, token, a.interval, start, end, a.chunk_days,
                                progress=lambda k, n, x, y: print(f"  {k}/{n} {x:%Y-%m-%d} to {y:%Y-%m-%d}",
                                                                  file=sys.stderr))
            rows = merge(old, res["rows"])
            write_csv(rows, out)
            summary = {"symbol": row["tradingsymbol"], "instrument_token": token, "interval": a.interval,
                       "file": str(out), "bars": len(rows), "new_bars": len(res["rows"]),
                       "requests": res["requests"], "forming_dropped": res["forming_dropped"],
                       "first": rows[0]["date"] if rows else None, "last": rows[-1]["date"] if rows else None}
            if a.json:
                print(json.dumps(summary, indent=2, default=str))
            else:
                print(f"{summary['symbol']} {a.interval}: {summary['bars']} bars in {out} "
                      f"({summary['first']} to {summary['last']}); {res['requests']} request(s)"
                      + (f", left out {res['forming_dropped']} forming candle(s)" if res["forming_dropped"] else ""))
                print(f"Next: python3 skills/technical-analysis/scripts/ta.py intraday --csv \"{out}\"")
            return 0
        if a.cmd == "depth":
            res = depth_check(client, token, a.interval, a.max_years,
                              progress=lambda x, y, n: print(f"  {x} to {y}: {n} candles", file=sys.stderr))
            if a.json:
                print(json.dumps(res, indent=2, default=str))
                return 0
            print(f"\nKite {a.interval} history for {row['tradingsymbol']} (token {token}):")
            if res["earliest"]:
                print(f"  Earliest candle  : {res['earliest']:%Y-%m-%d %H:%M} ({res['years_available']} years"
                      + (f", stopped at the {a.max_years}-year probe limit" if res["hit_floor"] else "") + ")")
            else:
                print("  No candles returned at all: check the symbol, interval and subscription.")
            print(f"  Enough for a backtest (2+ years): {'yes' if res['enough_for_backtest'] else 'NO'}")
            print(f"  Per-request limit: {res['per_request_limit']}")
            chk = res["recent_check"]
            if chk:
                print(f"  Last 45 days: {res['recent_bars']} bars, data {chk['status']}")
                for it in chk["issues"]:
                    print(f"    ⚠ {it['kind']}: {it['detail']}")
            print(f"  {res['requests']} requests made. Nothing was stored.")
            return 0
    except KiteError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
