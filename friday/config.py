"""Loading of .env configuration into a typed Config object.

Every limit is per-market so the risk engine can apply the right currency's rules.
Crypto limits are expressed in USD (crypto is priced in USD on Yahoo) and converted
to INR with USDINR where a global, INR-denominated guard is needed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

try:
    from dotenv import load_dotenv
except Exception:  # dotenv is optional: fall back to plain environment variables
    def load_dotenv(*_a, **_k):
        return False


def _b(v, default=False):
    if v is None:
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _i(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


@dataclass
class Config:
    # global
    paper_trading: bool = True
    db_path: str = "friday.db"
    usdinr: float = 88.0
    gbpinr: float = 105.0
    global_daily_loss_inr: float = 5000.0
    stop_loss_max_pct: float = 0.05

    # per-market limits (native currency: INR for IN, USD for US/CRYPTO, GBP for UK)
    in_max_position_value: float = 50000.0
    in_max_open_trades: int = 5
    in_max_daily_loss: float = 3000.0
    us_max_position_value: float = 500.0
    us_max_open_trades: int = 5
    us_max_daily_loss: float = 50.0
    crypto_max_position_value: float = 100.0
    crypto_max_open_trades: int = 3
    crypto_max_daily_loss: float = 10.0
    uk_max_position_value: float = 400.0
    uk_max_open_trades: int = 5
    uk_max_daily_loss: float = 30.0

    # brokers
    use_alpaca: bool = False
    alpaca_key: str = ""
    alpaca_secret: str = ""

    # AI research (optional; offline scorer is the default)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    anthropic_api_key: str = ""
    research_model: str = "claude-haiku-4-5-20251001"
    research_max_age_min: float = 180.0

    # signal rules
    signal_stop_pct: float = 0.03
    signal_buy_sentiment: float = 0.4
    signal_sma_days: int = 100
    signal_min_headlines: int = 3

    # research fundamentals: analyst-rating blend + quality gate (Yahoo)
    analyst_weight: float = 0.3
    analyst_min_opinions: int = 3
    fundamentals_gate: bool = True
    fund_max_pe: float = 40.0
    fund_min_roe: float = 0.05
    fund_max_debt_equity: float = 2.0

    # optional providers (blank/off = built-in path; each degrades gracefully)
    finbert_enabled: bool = False
    finbert_model: str = "ProsusAI/finbert"
    eodhd_api_key: str = ""
    finnhub_api_key: str = ""

    # round-trip costs (fraction of position value per buy+sell)
    cost_in_pct: float = 0.0025
    cost_us_pct: float = 0.001
    cost_crypto_pct: float = 0.002
    cost_uk_pct: float = 0.0015

    # alerts
    telegram_token: str = ""
    telegram_chat_id: str = ""
    email_user: str = ""
    email_password: str = ""
    email_to: str = ""
    desktop_alert_level: str = "critical"
    healthcheck_url: str = ""

    # watch
    watch_extra: bool = False

    def limits_for(self, market: str) -> tuple[float, int, float]:
        """(max position value, max open trades, max daily loss) in the market's native currency."""
        m = str(market).upper()
        if m == "IN":
            return self.in_max_position_value, self.in_max_open_trades, self.in_max_daily_loss
        if m == "CRYPTO":
            return self.crypto_max_position_value, self.crypto_max_open_trades, self.crypto_max_daily_loss
        if m == "UK":
            return self.uk_max_position_value, self.uk_max_open_trades, self.uk_max_daily_loss
        return self.us_max_position_value, self.us_max_open_trades, self.us_max_daily_loss

    def cost_for(self, market: str) -> float:
        m = str(market).upper()
        if m == "IN":
            return self.cost_in_pct
        if m == "CRYPTO":
            return self.cost_crypto_pct
        if m == "UK":
            return self.cost_uk_pct
        return self.cost_us_pct

    def to_inr(self, amount: float, currency: str = "USD") -> float:
        if currency.upper() == "GBP":
            return amount * self.gbpinr
        return amount * self.usdinr


def load_config(path: str = ".env") -> Config:
    load_dotenv(path)

    def g(name, default=""):
        return os.getenv(name, default)

    return Config(
        paper_trading=_b(g("PAPER_TRADING"), True),
        db_path=g("DB_PATH", "friday.db"),
        usdinr=_f(g("USDINR"), 88.0),
        gbpinr=_f(g("GBPINR"), 105.0),
        global_daily_loss_inr=_f(g("GLOBAL_DAILY_LOSS_INR"), 5000.0),
        stop_loss_max_pct=_f(g("STOP_LOSS_MAX_PCT"), 0.05),
        in_max_position_value=_f(g("IN_MAX_POSITION_VALUE"), 50000.0),
        in_max_open_trades=_i(g("IN_MAX_OPEN_TRADES"), 5),
        in_max_daily_loss=_f(g("IN_MAX_DAILY_LOSS"), 3000.0),
        us_max_position_value=_f(g("US_MAX_POSITION_VALUE"), 500.0),
        us_max_open_trades=_i(g("US_MAX_OPEN_TRADES"), 5),
        us_max_daily_loss=_f(g("US_MAX_DAILY_LOSS"), 50.0),
        crypto_max_position_value=_f(g("CRYPTO_MAX_POSITION_VALUE"), 100.0),
        crypto_max_open_trades=_i(g("CRYPTO_MAX_OPEN_TRADES"), 3),
        crypto_max_daily_loss=_f(g("CRYPTO_MAX_DAILY_LOSS"), 10.0),
        uk_max_position_value=_f(g("UK_MAX_POSITION_VALUE"), 400.0),
        uk_max_open_trades=_i(g("UK_MAX_OPEN_TRADES"), 5),
        uk_max_daily_loss=_f(g("UK_MAX_DAILY_LOSS"), 30.0),
        use_alpaca=_b(g("USE_ALPACA")),
        alpaca_key=g("ALPACA_KEY"),
        alpaca_secret=g("ALPACA_SECRET"),
        gemini_api_key=g("GEMINI_API_KEY"),
        gemini_model=g("GEMINI_MODEL", "gemini-2.5-flash"),
        anthropic_api_key=g("ANTHROPIC_API_KEY"),
        research_model=g("RESEARCH_MODEL", "claude-haiku-4-5-20251001"),
        research_max_age_min=_f(g("RESEARCH_MAX_AGE_MIN"), 180.0),
        signal_stop_pct=_f(g("SIGNAL_STOP_PCT"), 0.03),
        signal_buy_sentiment=_f(g("SIGNAL_BUY_SENTIMENT"), 0.4),
        signal_sma_days=_i(g("SIGNAL_SMA_DAYS"), 100),
        signal_min_headlines=_i(g("SIGNAL_MIN_HEADLINES"), 3),
        analyst_weight=_f(g("ANALYST_WEIGHT"), 0.3),
        analyst_min_opinions=_i(g("ANALYST_MIN_OPINIONS"), 3),
        fundamentals_gate=_b(g("FUNDAMENTALS_GATE"), True),
        fund_max_pe=_f(g("FUND_MAX_PE"), 40.0),
        fund_min_roe=_f(g("FUND_MIN_ROE"), 0.05),
        fund_max_debt_equity=_f(g("FUND_MAX_DEBT_EQUITY"), 2.0),
        finbert_enabled=_b(g("FINBERT_ENABLED")),
        finbert_model=g("FINBERT_MODEL", "ProsusAI/finbert"),
        eodhd_api_key=g("EODHD_API_KEY"),
        finnhub_api_key=g("FINNHUB_API_KEY"),
        cost_in_pct=_f(g("COST_IN_PCT"), 0.0025),
        cost_us_pct=_f(g("COST_US_PCT"), 0.001),
        cost_crypto_pct=_f(g("COST_CRYPTO_PCT"), 0.002),
        cost_uk_pct=_f(g("COST_UK_PCT"), 0.0015),
        telegram_token=g("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=g("TELEGRAM_CHAT_ID"),
        email_user=g("EMAIL_USER"),
        email_password=g("EMAIL_APP_PASSWORD"),
        email_to=g("EMAIL_TO"),
        desktop_alert_level=g("DESKTOP_ALERT_LEVEL", "critical"),
        healthcheck_url=g("HEALTHCHECK_URL"),
        watch_extra=_b(g("WATCH_EXTRA")),
    )
