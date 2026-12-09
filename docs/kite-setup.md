# Kite Connect data setup (read-only)

This sets up `skills/broker-integration/scripts/kite_data.py` to download Kite candles for the
indicators and backtests. It only reads data: there are no order endpoints in it, and a test
enforces that. You keep placing orders yourself in Kite.

## 1. Subscribe and create an app (once)

1. Go to the Kite Connect developer console (developers.kite.trade) and create a **Connect** app.
   Historical candles need the paid Connect plan (₹500/month at the time of writing); the free
   Personal plan has no market data.
2. Set the app's **Redirect URL** to `http://127.0.0.1/`. After login, Kite sends you to that address
   with `request_token=...` in the URL. The page will not load, which is fine: you only need the URL.
3. Copy the app's **API key** and **API secret**.
4. Read the Kite Connect terms on storing and using historical data, and check they cover personal
   backtesting and paper trading.

## 2. Put the secrets in environment variables (once)

| Variable | What | Needed for |
|---|---|---|
| `KITE_API_KEY` | App API key | Everything |
| `KITE_API_SECRET` | App API secret | The daily `session` step only |
| `KITE_ACCESS_TOKEN` | Today's access token | Optional: overrides the token file |
| `KITE_TOKEN_FILE` | Where `session` saves the token | Optional, default `~/.kite/access_token` |
| `KITE_DATA_DIR` | Where candles and instrument lists are saved | Optional, default `~/.kite/data` |

**Windows (PowerShell):** these persist for your user account. Open a new terminal afterwards.

```powershell
[Environment]::SetEnvironmentVariable("KITE_API_KEY", "your_api_key", "User")
[Environment]::SetEnvironmentVariable("KITE_API_SECRET", "your_api_secret", "User")
```

**macOS / Linux:** add these to `~/.bashrc` or `~/.zshrc`:

```bash
export KITE_API_KEY="your_api_key"
export KITE_API_SECRET="your_api_secret"
```

Rules:
- Never paste the secret or a token into a chat, a ticket or a file inside the repository.
- The script refuses a token file or data folder inside the repository, so neither can be committed.
- It never prints a secret or a token: `status` only shows whether each one is set.
- User environment variables are readable by programs running as you. If that is not enough, keep
  the secret in a password manager and set it only for the terminal session.

## 3. Log in each trading day

Kite access tokens expire every day, so repeat this each morning before using data:

```bash
python3 skills/broker-integration/scripts/kite_data.py login-url
# open the printed URL, log in, then copy the request_token value from the redirect URL
python3 skills/broker-integration/scripts/kite_data.py session --request-token PASTE_IT_HERE
python3 skills/broker-integration/scripts/kite_data.py status       # "valid" = ready
```

`session` saves the token to `KITE_TOKEN_FILE`. A request token works once and only for a few
minutes, so run `session` straight after logging in.

## 4. First check: how much history is there?

```bash
python3 skills/broker-integration/scripts/kite_data.py depth INFY --interval 5minute
```

It reports the earliest 5-minute candle, whether there are 2+ years (needed for in-sample,
validation and out-of-sample periods), whether a request over the assumed 100-day limit is refused,
and a data-quality check on the last 45 days. It stores nothing.

## 5. Download candles

```bash
python3 skills/broker-integration/scripts/kite_data.py history INFY --interval 5minute --from 2024-01-01
python3 skills/broker-integration/scripts/kite_data.py history INFY --interval 5minute     # later: adds new bars
python3 skills/technical-analysis/scripts/ta.py intraday --csv ~/.kite/data/INFY-5minute.csv
```

History is fetched in chunks under the per-request limit, at about 3 requests a second. A candle
that has not closed yet is left out. Re-running without `--from` continues from the last saved bar.
