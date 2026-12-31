# FRIDAY (core)
Fully automated, **paper-only** trading system for India (NSE), US, UK (LSE) and **crypto** markets.
Crypto markets trade 24/7, so the data agent runs around the clock for them while the
stock jobs respect their sessions.

## Setup
    python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
    pip install -r requirements.txt
    cp .env.example .env        # keep PAPER_TRADING=true

## Try it
    python -m pytest -q         # run tests
    python main.py demo         # see the risk engine approve / reject orders
    python main.py status
    python main.py kill         # kill switch ON (blocks new buys)
    python main.py unkill
    python main.py resume       # clear a risk halt
    python main.py analytics   # portfolio + trade journal report
    python main.py markets      # live market status + next open times
    python main.py config       # effective limits, costs and FX from .env
    python main.py watchlist    # the scan universe per market
    python main.py orders       # the order log (filled + rejected)
    python main.py sentiment    # recent sentiment readings
    python main.py logs         # the event log
    python main.py agents       # last run status of every scheduled agent
    python main.py export trades    # export trade history to a CSV
    python main.py reset all     # clear paper positions (keeps trade history)
    python main.py backup        # timestamped SQLite backup into backups/ (safe while running)
    python main.py restore <f>   # restore a backup (safety backup taken first; stop FRIDAY first)
    python main.py sweep        # trend-rule sweep vs buy&hold over 2y daily prices (train/test split)
    python main.py clap-calibrate  # measure your clap to tune CLAP_SENSITIVITY / CLAP_MIN_CREST
    python main.py --version    # print the FRIDAY version and exit
    python main.py run          # start the always-on scheduler

## Design
- `friday/models.py`: `Market` (IN / US / CRYPTO / UK), `Side`, `OrderIntent`.
- `friday/engine.py`: hard-coded risk rules (no AI): mandatory stop-loss, position size,
  max open trades, per-market and global daily loss limits, kill switch, risk halt,
  and stop-loss monitoring that force-closes positions when the market hits the stop.
- `friday/brokers/`: common interface; `paper.py` simulator for all markets (positions
  and stops persist in the database).
- `friday/core.py` + `friday/scheduler.py`: the always-on job scheduler — 73 agents in
  total: 17 per market (data, news, research, signals, summary, heartbeat, stop-monitor,
  price-check, trend-scan, sentiment-check, pnl-report, position-audit, news-pulse,
  risk-scan, scoreboard, gap-report, research-digest) plus shared core/heartbeat/risk/
  weekly-digest agents. Stock jobs run in their sessions (IST / New York / London)
  and skip market holidays; crypto jobs run 24/7. A job never overlaps itself — if its previous run is still going, the tick is skipped, counted (see `python main.py agents`), logged, and every 5th skip raises a warn alert. Agent crashes raise a critical alert, not a crash.
- `friday/agents/`: data (prices + stop checks), news, research scoring (offline VADER,
  blended with Yahoo analyst ratings), signals (sentiment + trend, fundamental quality
  gate on PE/ROE/leverage).
- `friday/analytics.py`: portfolio analytics and trade journal — valuation across markets,
  win rate / expectancy of closed trades, FRIDAY vs buy-and-hold benchmark, and a per-market
  risk summary. Read-only: it never trades. Run with `python main.py analytics`.

## Project structure
```
main.py                 CLI entry point: all commands (run, demo, analytics, trades,
                        orders, sentiment, logs, agents, backup, restore, reset, export, doctor, ...)
requirements.txt        core deps (requests, yfinance, vaderSentiment, defusedxml, ...)
requirements-voice.txt  optional sounddevice for voice wake-up
.env.example            every configurable key, commented
START_FRIDAY.bat        Windows: launch the always-on trading core
START_FRIDAY_APP.bat    Windows: launch the app window
friday/
  models.py             Market (IN/US/CRYPTO/UK), Side, OrderIntent
  config.py             .env -> typed Config; per-market limits, costs, FX
  db.py                 SQLite (events/orders/prices/trades/sentiment/scoreboard/state)
  engine.py             risk rules -> broker -> db -> alert; kill switch, risk halt
  core.py + scheduler.py always-on job scheduler (73 agents), market-hours logic
  holidays.py           deterministic IN/US/UK calendars (weekends + holidays)
  brokers/              base interface, paper simulator (all markets)
  agents/               data, news, research, signal agents
  analytics.py          portfolio + trade journal + risk summary (read-only)
  report.py             trade report builder
  digest.py             weekly report
  doctor.py             self-checks: config, database + integrity, Yahoo reachability, price freshness, core-alive last beat
  sentiment_check.py    sentiment-vs-move experiment
  watchlist.py          per-market scan universe (symbols + Yahoo mapping)
  lab.py                multi-rule strategy lab (train/test split)
  api.py                Local/Remote HTTP API for the app window + live dashboard page
  app.py                tkinter app window (dark desk theme, 5 tabs, chat box)
  dashboard.py          browser dashboard: dashboard.html writer + live page for `serve`
  viewmodel.py          shared pre-formatted UI rows for the app window and browser
  assistant.py          typed/voice command interpreter
  voice.py              clap wake-up + phrase listening (STT not bundled)
  notify.py / alerts.py alert fan-out (database record + desktop pop-ups)
  heartbeat.py          liveness stamp in the database
  lock.py               single-instance lock (one FRIDAY at a time)
  power.py              keep-PC-awake (Windows)
  autostart.py          Windows Run-key autostart
  appstate.py           app window state (last active, briefing throttle)
tests/test_friday.py    180 offline tests (engine, brokers, scheduler, analytics, CLI)
```

## Keyless commands
    python main.py prices | news | research | signals | backtest | holidays
    python main.py config | trades | markets | scoreboard | watchlist | analytics | report
    python main.py orders | sentiment | logs | agents | status | kill | unkill | resume | doctor
    python main.py reset | export | digest | backup | restore | sweep | clap-calibrate
No API keys needed for anything — prices, news, research scoring and paper trading all run on
free Yahoo data, the offline scorer and the built-in simulator.
`holidays` shows each market's next closures (holidays + weekends); `markets` shows live status and
when each market next opens; `config` shows the effective limits/costs/FX from .env; `trades` lists
recent closed trades with P&L; `orders` lists the order log (filled + rejected); `sentiment` lists
recent sentiment readings; `logs` shows the event log; `agents` shows the last run status of every
scheduled agent (runs, errors, skipped, timing); `scoreboard` shows FRIDAY vs buy&hold; `watchlist` shows the
scan universe; `analytics` gives the full portfolio + journal report (`--days N` sets the journal
window; includes win rate, profit factor and per-market breakdown).
`kill` / `unkill` toggle the kill switch; `resume` clears a risk halt after a daily-loss limit.
`reset <IN|US|CRYPTO|UK|all>` clears open paper positions (trade history is kept);
`export [trades|orders|sentiment|positions]` writes a CSV for Excel/pandas;
`digest --send` shows the weekly report as a desktop pop-up (default: print to console). Stale prices during a session (the `price-check` agent) and repeatedly skipped agent ticks also raise warn alerts. A `daily-backup` agent writes a timestamped backup into `backups/` once a day (14-day pruning), and `python main.py restore <backup-file>` restores one. `python main.py status` shows uptime, last downtime, and today's recorded per-market P&L. `sweep` sweeps the trend rule over 2 years of daily prices (a setting only qualifies if it beats buy&hold in both the train and test periods); `clap-calibrate` measures your clap so you can tune CLAP_SENSITIVITY / CLAP_MIN_CREST in .env.

## Alerts (database + desktop pop-ups, no keys)
Every alert is recorded in the database (see `python main.py logs`). On this Windows PC,
critical alerts also pop up on screen — set DESKTOP_ALERT_LEVEL=critical|all|off in .env
to change that. `python main.py alert-test` shows a test pop-up. Trades, stop-outs, errors
and daily summaries are recorded the same way; nothing leaves this PC.

## The FRIDAY app and browser dashboard, and voice
    python main.py app                 open the window; FRIDAY's trading core runs inside it
    python main.py app --minimized     start hidden in the taskbar, listening
    python main.py dashboard           write dashboard.html (open in any browser; snapshot, reloads every 60s)
    python main.py serve               also serves the LIVE dashboard at http://<host>:<port>/ (polls every 5s)
    python main.py voice-test          check speaker, microphone phrases and the clap meter, step by step
The window and the browser page share one layout: FRIDAY wordmark with the status badges
(running / paper mode / kill switch / voice) and five tabs — Overview (per-market P&L cards,
summary line, sentiment-experiment progress bars), Agents, Positions and stop-losses
(Qty / Bought at / Price now / Stop-loss / Above stop / Unrealized), Scoreboard vs holding
(FRIDAY vs buy-&-hold plus the trade journal), and Alerts. The kill-switch badge is a button:
click it to toggle. Typed commands always work in the chat box at the bottom.
Clap once and the window jumps to the front; then type a command (or speak it, when
speech-to-text is installed) — status, agents, analysis agent,
stop loss, positions, profit, alerts, progress, kill switch. Closing the window with X
minimises it; quit from the Menu button (top-right). `pip install -r requirements-voice.txt` enables clap detection.
Settings: FRIDAY_VOICE=off, CLAP_SENSITIVITY=1.0 (higher = easier to trigger).
On the live browser page the command box posts to the server's /command endpoint; if the
server has FRIDAY_API_TOKEN set, the page asks for it once and remembers it.

## Ask FRIDAY (typed or spoken after a clap)
    status / positions / profit / alerts / progress / stop loss
    kill switch / kill switch on / kill switch off / resume / brief me (once per 10 min)
Typed commands always work. Voice wake-up is clap-based (`CLAP_SENSITIVITY` in .env);
after a clap the window comes to the front and you type a command
(or speak it, when the optional SpeechRecognition package from
`requirements-voice.txt` is installed).
`pip install -r requirements-voice.txt` enables the microphone; `python main.py voice-test`
checks speaker and microphone step by step.

## Crypto
Crypto (12 traded coins plus 20 watch-only — 32 scanned in all) is a third market in the same
engine: its own risk limits (`CRYPTO_MAX_*` in .env, in USD), 24/7 data collection, and the
same stop-loss and sentiment rules. Set `CRYPTO_MAX_POSITION_VALUE` etc. to your comfort
level — crypto is always "open", so FRIDAY watches it around the clock.

## UK (LSE)
The UK is a fourth market in the same engine: its own risk limits (`UK_MAX_*` in .env, in
GBP), LSE session hours (Mon–Fri 08:00–16:30 London), 12 traded + 20 watch-only symbols
(Yahoo tickers carry the `.L` suffix), and GBP→INR conversion via `GBPINR` for the global
loss guard. It uses the same paper simulator, stop-loss and sentiment rules as the others.

## Scan universe
FRIDAY scans a broad universe in every market: 12 traded symbols plus 20 watch-only
symbols (mid- and small caps included) per market — 32 symbols per market, ~128 total
(4 markets). The data, news and research agents cover the full list; only the traded tier
can be bought or sold. Turn the watch-only tier off with `WATCH_EXTRA=false` in .env.

## 24/7 on a server
See deploy/DEPLOY.md. The server runs `python main.py serve` (it prints the live browser
dashboard URL — open `http://<host>:8765/` in any browser); the laptop app connects with
`python main.py app --server http://100.x.y.z:8765` (private Tailscale network, token required).

## Holiday calendars
`friday/holidays.py` computes exchange closures for NSE, NYSE and LSE so the
scheduler, gap-report and weekly digest skip holidays (not just weekends). Holidays
are derived deterministically — Easter via computus, weekday rules for movable
holidays (Thanksgiving, bank holidays), and observed/substitute-day rules for
fixed holidays that land on weekends. Crypto has no holidays. Run
`python main.py holidays` to see the next closures per market.

## Development
CI (GitHub Actions, Python 3.11 + 3.12) runs on every push and pull request: `ruff check .` (gate pinned in `ruff.toml` — the codebase is clean under both that config and Ruff's full default ruleset), `compileall`, a coverage report (uploaded as a CI artifact), and the offline test suite (`python -m pytest -q --cov=friday`, no network or API keys). To run the same gates locally: `pip install ruff`, then `ruff check .` and `python -m pytest -q`.

## Not built yet
Live trading (intentionally blocked — paper mode only), Upstox adapter,
offline speech-to-text is optional (install `SpeechRecognition` from
`requirements-voice.txt`; typed commands and clap wake-up always work).
