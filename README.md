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
    python main.py run          # start the always-on scheduler

## Design
- `friday/models.py`: `Market` (IN / US / CRYPTO / UK), `Side`, `OrderIntent`.
- `friday/engine.py`: hard-coded risk rules (no AI): mandatory stop-loss, position size,
  max open trades, per-market and global daily loss limits, kill switch, risk halt,
  and stop-loss monitoring that force-closes positions when the market hits the stop.
- `friday/brokers/`: common interface; `paper.py` simulator (positions and stops persist
  in the database), `alpaca.py` paper API for US stocks. India, UK and crypto use the simulator.
- `friday/core.py` + `friday/scheduler.py`: the always-on job scheduler — 72 agents in
  total: 17 per market (data, news, research, signals, summary, heartbeat, stop-monitor,
  price-check, trend-scan, sentiment-check, pnl-report, position-audit, news-pulse,
  risk-scan, scoreboard, gap-report, research-digest) plus shared core/heartbeat/risk/
  weekly-digest agents. Stock jobs run in their sessions (IST / New York / London)
  and skip market holidays; crypto jobs run 24/7. Agent crashes raise a critical alert, not a crash.
- `friday/agents/`: data (prices + stop checks; optional EODHD fallback prices when Yahoo
  has a gap), news (Yahoo, plus optional Finnhub US headlines merged in), research scoring
  (offline VADER by default, optional Gemini/Anthropic, optional FinBERT via
  `pip install -r requirements-ai.txt`, blended with Yahoo analyst ratings — the Finnhub
  consensus fills gaps for US tickers), signals (sentiment + trend, fundamental quality
  gate on PE/ROE/leverage).
- `friday/analytics.py`: portfolio analytics and trade journal — valuation across markets,
  win rate / expectancy of closed trades, FRIDAY vs buy-and-hold benchmark, and a per-market
  risk summary. Read-only: it never trades. Run with `python main.py analytics`.

## Project structure
```
main.py                 CLI entry point: all commands (run, demo, analytics, trades,
                        orders, sentiment, logs, agents, reset, export, doctor, ...)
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
  core.py + scheduler.py always-on job scheduler (72 agents), market-hours logic
  holidays.py           deterministic IN/US/UK calendars (weekends + holidays)
  brokers/              base interface, paper simulator, Alpaca paper (US)
  agents/               data, news, research, signal agents
  analytics.py          portfolio + trade journal + risk summary (read-only)
  report.py             trade report builder
  digest.py             weekly report
  sentiment_check.py    sentiment-vs-move experiment
  lab.py                multi-rule strategy lab (train/test split)
  api.py                Local/Remote HTTP API for the app window + live dashboard page
  app.py                tkinter app window (dark desk theme, 5 tabs, chat box)
  dashboard.py          browser dashboard: dashboard.html writer + live page for `serve`
  viewmodel.py          shared pre-formatted UI rows for the app window and browser
  assistant.py          typed/voice command interpreter
  voice.py              clap wake-up + phrase listening (STT not bundled)
  telegram.py           Telegram bot (alerts + phone control)
  notify.py / alerts.py alert fan-out + email/desktop channels
  heartbeat.py          liveness + healthchecks.io ping
  lock.py               single-instance lock (one FRIDAY at a time)
  power.py              keep-PC-awake (Windows)
  autostart.py          Windows Run-key autostart
  appstate.py           app window state (last active, briefing timestamps)
tests/test_friday.py    145 offline tests (engine, brokers, scheduler, analytics, CLI, providers)
```

## Keyless commands
    python main.py prices | news | research | signals | backtest | holidays
    python main.py config | trades | markets | scoreboard | watchlist | analytics | report
    python main.py orders | sentiment | logs | agents | status | kill | unkill | resume | doctor
    python main.py reset | export | digest
No API keys needed. `research` uses an offline scorer (optional GEMINI_API_KEY / ANTHROPIC_API_KEY for AI scoring).
Optional providers (EODHD_API_KEY fallback prices, FINNHUB_API_KEY US news/analysts, FINBERT_ENABLED
FinBERT sentiment) degrade to the built-in paths when unset or unavailable; `doctor` reports their status.
`holidays` shows each market's next closures (holidays + weekends); `markets` shows live status and
when each market next opens; `config` shows the effective limits/costs/FX from .env; `trades` lists
recent closed trades with P&L; `orders` lists the order log (filled + rejected); `sentiment` lists
recent sentiment readings; `logs` shows the event log; `agents` shows the last run status of every
scheduled agent (runs, errors, timing); `scoreboard` shows FRIDAY vs buy&hold; `watchlist` shows the
scan universe; `analytics` gives the full portfolio + journal report (`--days N` sets the journal
window; includes win rate, profit factor and per-market breakdown).
`kill` / `unkill` toggle the kill switch; `resume` clears a risk halt after a daily-loss limit.
`reset <IN|US|CRYPTO|UK|all>` clears open paper positions (trade history is kept);
`export [trades|orders|sentiment|positions]` writes a CSV for Excel/pandas;
`digest --send` delivers the weekly report through your alert channels (default: print to console).

## Phone alerts + control (free, Telegram)
    1. In Telegram, message @BotFather, send /newbot, copy the token.
    2. Put it in .env as TELEGRAM_BOT_TOKEN=...   (never share it)
    3. Open your new bot, press Start, send 'hi'.
    4. python main.py telegram-setup     (saves TELEGRAM_CHAT_ID for you)
    Then `python main.py run` and use /status /positions /kill /unkill /resume from your phone.

## Email + desktop alerts (free)
    1. Turn on 2-Step Verification for your Google account.
    2. Create an App password at myaccount.google.com/apppasswords.
    3. In .env set EMAIL_USER=you@gmail.com and EMAIL_APP_PASSWORD=<16 letters>.
    4. python main.py alert-test       (sends a test email + pop-up)
    Trades, stop-outs, errors and daily summaries then arrive by email; critical alerts pop up on screen.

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
    kill switch / kill switch on / kill switch off / resume / brief me
Typed commands always work. Voice wake-up is clap-based (`CLAP_SENSITIVITY` in .env);
after a clap the window comes to the front and you type a command
(or speak it, when the optional SpeechRecognition package from
`requirements-voice.txt` is installed).
`pip install -r requirements-voice.txt` enables the microphone; `python main.py voice-test`
checks speaker and microphone step by step.

## Crypto
Crypto (BTC, ETH, BNB, SOL, XRP plus 5 watch-only coins) is a third market in the same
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

## Not built yet
Live trading (intentionally blocked — paper mode only), Upstox adapter,
offline speech-to-text is optional (install `SpeechRecognition` from
`requirements-voice.txt`; typed commands and clap wake-up always work).
