"""Research agent: scores every watchlist symbol's news into a sentiment score.

Default is a free offline scorer (VADER on the headlines). If GEMINI_API_KEY or
ANTHROPIC_API_KEY is set, the same headlines are scored by the AI model instead,
with the offline scorer as fallback when the API call fails.
"""

from __future__ import annotations


import requests

from ..config import Config
from ..db import DB
from ..models import Market
from ..notify import Notifier
from ..watchlist import all_watch
from .news import _REGION, yf_news
from .fundamentals import analyst_score, get_fundamentals
from .fundamentals import summary as fund_summary
from .finbert_sentiment import headlines_score as _finbert_headlines_score
from .finnhub import merge_news as _finnhub_merge_news

try:
    from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

    _analyzer = SentimentIntensityAnalyzer()
except Exception:  # pragma: no cover - vader is in requirements
    _analyzer = None

_BULLISH = 0.30
_BEARISH = -0.30


def _label(score: float) -> str:
    if score >= _BULLISH:
        return "bullish"
    if score <= _BEARISH:
        return "bearish"
    return "neutral"


def _offline_score(headlines: list[dict]) -> tuple[float, str]:
    if _analyzer is None or not headlines:
        return 0.0, "no headlines"
    texts = [h["title"] for h in headlines if h.get("title")]
    if not texts:
        return 0.0, "no headlines"
    scores = [_analyzer.polarity_scores(t)["compound"] for t in texts]
    score = sum(scores) / len(scores)
    return score, f"{len(texts)} headlines"


def _llm_score(cfg: Config, symbol: str, headlines: list[dict]) -> tuple[float, str] | None:
    text = "\n".join(h["title"] for h in headlines[:12] if h.get("title"))
    if not text:
        return None
    try:
        if cfg.gemini_api_key:
            url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
                   f"{cfg.gemini_model}:generateContent?key={cfg.gemini_api_key}")
            prompt = (f"Score the market sentiment of these headlines about {symbol} "
                      f"as a single number between -1 (very bearish) and +1 (very bullish). "
                      f"Reply with just the number and one short reason.\n\n{text}")
            r = requests.post(url, json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=60)
            r.raise_for_status()
            reply = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            score = float(reply.strip().split()[0])
            score = max(-1.0, min(1.0, score))
            reason = reply.strip().split("\n", 1)[-1][:120]
            return score, reason
        if cfg.anthropic_api_key:
            url = "https://api.anthropic.com/v1/messages"
            headers = {"x-api-key": cfg.anthropic_api_key,
                       "anthropic-version": "2023-06-01",
                       "content-type": "application/json"}
            prompt = (f"Score the market sentiment of these headlines about {symbol} "
                      f"as a single number between -1 (very bearish) and +1 (very bullish). "
                      f"Reply with just the number and one short reason.\n\n{text}")
            r = requests.post(url, headers=headers, timeout=60,
                              json={"model": cfg.research_model, "max_tokens": 64,
                                    "messages": [{"role": "user", "content": prompt}]})
            r.raise_for_status()
            reply = r.json()["content"][0]["text"]
            score = float(reply.strip().split()[0])
            score = max(-1.0, min(1.0, score))
            return score, reply.strip().split("\n", 1)[-1][:120]
    except Exception:
        return None
    return None


class ResearchAgent:
    def __init__(self, cfg: Config, db: DB, notifier: Notifier, llm_fn=None):
        self.cfg = cfg
        self.db = db
        self.notifier = notifier
        self.llm_fn = llm_fn  # set when an AI key is configured

    def _default_score(self, headlines):
        """Built-in scorer chain: FinBERT (when enabled) -> VADER offline.

        FinBERT being enabled but unavailable (optional deps missing,
        model download failed) returns None from the FinBERT layer and
        lands here on the same VADER score as always.
        """
        if getattr(self.cfg, "finbert_enabled", False):
            scored = _finbert_headlines_score(self.cfg.finbert_model, headlines)
            if scored is not None:
                return scored
        return _offline_score(headlines)

    @classmethod
    def from_config(cls, cfg: Config, db: DB, notifier: Notifier) -> "ResearchAgent":
        llm_fn = None
        if cfg.gemini_api_key or cfg.anthropic_api_key:
            def llm_fn(sym, heads):
                return _llm_score(cfg, sym, heads)
        return cls(cfg, db, notifier, llm_fn)

    def run(self, market: Market) -> dict[str, dict]:
        watch = all_watch(self.cfg.watch_extra)[market]
        results: dict[str, dict] = {}
        for sym in watch:
            # Prefer the headlines the news agent stored on its last pass
            # (refreshed every 5 min) — no second Yahoo fetch per symbol.
            # Fetch directly only when storage has too few, and fall back
            # to storage when the direct fetch has nothing fresh.
            stored = self.db.get_state_json(f"news:{market.value}:{sym}") or []
            stored = [h for h in stored if isinstance(h, dict) and h.get("title")]
            if len(stored) >= self.cfg.signal_min_headlines:
                fresh = stored
            else:
                try:
                    headlines = yf_news(_ticker(market, sym), count=8, region=_REGION.get(market.value, "US"))
                except Exception:
                    headlines = []
                if market == Market.US and getattr(self.cfg, "finnhub_api_key", ""):
                    try:
                        headlines = _finnhub_merge_news(
                            self.cfg.finnhub_api_key, sym, headlines, count=8)
                    except Exception:
                        pass
                max_age = self.cfg.research_max_age_min
                fresh = [h for h in headlines
                         if h.get("age_min") is None or h["age_min"] <= max_age]
                if not fresh:
                    fresh = stored
            # Refresh the cached fundamentals snapshot (24h TTL) regardless
            # of the headline outcome: the signal quality gate reads it.
            info = get_fundamentals(self.db, _ticker(market, sym), cfg=self.cfg)
            if not fresh:
                results[sym] = {"label": "neutral", "score": 0.0,
                                "reason": "no fresh headlines", "n_headlines": 0,
                                "fundamentals": info}
                continue
            if self.llm_fn:
                scored = self.llm_fn(sym, fresh)
                if scored is not None:
                    score, reason = scored
                    n = len(fresh)
                else:
                    score, reason = self._default_score(fresh)
                    n = len(fresh)
                    reason = f"fallback: {reason}"
            else:
                score, reason = self._default_score(fresh)
                n = len(fresh)
            if n < self.cfg.signal_min_headlines:
                results[sym] = {"label": "neutral", "score": score,
                                "reason": f"too few headlines ({n})", "n_headlines": n}
                continue
            # Blend the Yahoo analyst consensus into the headline score:
            # final = (1-w) * headlines + w * analyst, w=ANALYST_WEIGHT.
            a_score = analyst_score(info, self.cfg.analyst_min_opinions)
            extra = ""
            if a_score is not None:
                w = min(1.0, max(0.0, self.cfg.analyst_weight))
                score = (1 - w) * score + w * a_score
                extra = f" | analyst {a_score:+.2f} (n={info.get('n_analysts')})"
            fund = fund_summary(info)
            if fund:
                extra += f" | {fund}"
            if extra:
                reason = f"{reason}{extra}"[:200]
            self.db.record_sentiment(market.value, sym, score, _label(score), reason, n)
            results[sym] = {"label": _label(score), "score": score, "reason": reason,
                            "n_headlines": n, "analyst_score": a_score,
                            "fundamentals": info}
        return results


def _ticker(market: Market, symbol: str) -> str:
    from ..watchlist import yf_symbol

    return yf_symbol(market, symbol)
