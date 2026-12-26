# FRIDAY (core)
Fully automated, **paper-only** trading system for India (NSE) and US markets.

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
    python main.py run          # start the always-on scheduler

## Design
- `risk.py`: hard-coded rules (no AI): mandatory stop-loss, position size, max open trades,
  per-market and global daily loss limits, kill switch.
- `brokers/`: common interface; `paper.py` simulator, `alpaca.py` paper API, `upstox.py` stub.
- `engine.py`: intent -> risk -> broker -> database -> alert.
- `scheduler.py`: IST and New York sessions; agent crashes raise a critical alert, not a crash.

## Keyless commands
    python main.py prices | news | research | signals | backtest
No API keys needed. `research` uses an offline scorer (optional GEMINI_API_KEY / ANTHROPIC_API_KEY for AI scoring).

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

## The FRIDAY app (replaces the browser dashboard) and voice
    python main.py app                 open the window; FRIDAY's trading core runs inside it
    python main.py app --minimized     start hidden in the taskbar, listening
    python main.py voice-test          check speaker, microphone phrases and the clap meter, step by step
Say "Friday" (or clap twice) and the window jumps to the front; then ask: status, agents, analysis agent,
stop loss, positions, profit, alerts, progress, kill switch. Typed commands always work. Closing the window with X
minimises it; quit from the FRIDAY menu. `pip install -r requirements-voice.txt` enables clap detection.
Settings: FRIDAY_VOICE=off, CLAP_SENSITIVITY=1.0 (higher = easier to trigger).

## Ask FRIDAY (typed or spoken after 'Friday')
    catch me up / what did I miss     what happened since you last looked (trades, alerts, times FRIDAY was off)
    why did you sell HDFC bank        the real reason, from FRIDAY's own records (also: why didn't you buy Apple)
    scoreboard / how am I doing       FRIDAY against simply holding the same stocks, after costs
Safety rules for voice: one app window per PC; after 'Friday' it listens a fixed 12 seconds; anything that changes
a setting (kill switch, resume) needs 'Friday' in the same sentence; FRIDAY never speaks its own trigger phrases.

## 24/7 on a server
See deploy/DEPLOY.md. The server runs `python main.py serve`; the laptop app connects with
`python main.py app --server http://100.x.y.z:8765` (private Tailscale network, token required).

## Not built yet
Data/research/signal agents, Twilio/email alerts, Upstox adapter, holiday calendars,
persistent paper positions, backtesting. Live trading is intentionally blocked.
