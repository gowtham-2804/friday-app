"""Optional FinBERT headline sentiment (finance-aware transformer).

The default research scorer is VADER: instant, offline, no download.
FinBERT (ProsusAI/finbert) understands financial phrasing ("beats
estimates", "guidance cut") that VADER's generic lexicon misses, at the
cost of a model download and CPU inference per batch. It is therefore
OFF by default (FINBERT_ENABLED=false) and needs the optional deps:

    pip install -r requirements-ai.txt   # transformers + torch

When enabled but unavailable (libs missing, download failed), scoring
returns None and research falls back to VADER — never an exception.
Per-headline score = P(positive) - P(negative), in [-1, +1].
"""

from __future__ import annotations

import threading

_lock = threading.Lock()
_cache: dict[str, tuple] = {}
_failed: set[str] = set()


def available() -> bool:
    """True when transformers+torch import cleanly (does not load a model)."""
    try:
        import torch  # noqa: F401
        import transformers  # noqa: F401
        return True
    except Exception:
        return False


def reset() -> None:
    """Drop cached models/failures (tests, or after installing the deps)."""
    with _lock:
        _cache.clear()
        _failed.clear()


def _load(model_name: str):
    with _lock:
        if model_name in _cache:
            return _cache[model_name]
        if model_name in _failed:
            return None
    try:
        import torch
        from transformers import (AutoModelForSequenceClassification,
                                  AutoTokenizer)

        tokenizer = AutoTokenizer.from_pretrained(model_name)
        model = AutoModelForSequenceClassification.from_pretrained(model_name)
        model.eval()
        pair = (tokenizer, model, torch)
        with _lock:
            _cache[model_name] = pair
        return pair
    except Exception:
        with _lock:
            _failed.add(model_name)
        return None


def _label_index(model, *names) -> int | None:
    try:
        id2label = model.config.id2label or {}
        for idx, label in id2label.items():
            if str(label).lower() in names:
                return int(idx)
    except Exception:
        pass
    return None


def score_texts(texts, model_name: str = "ProsusAI/finbert"):
    """Per-text sentiment scores in [-1, 1]; None when FinBERT is unavailable."""
    texts = list(texts or [])
    if not texts:
        return []
    loaded = _load(model_name)
    if loaded is None:
        return None
    tokenizer, model, torch = loaded
    try:
        pos_i = _label_index(model, "positive", "label_2", "pos")
        neg_i = _label_index(model, "negative", "label_0", "neg")
        if pos_i is None or neg_i is None:
            return None
        scores: list[float] = []
        for start in range(0, len(texts), 16):
            chunk = texts[start:start + 16]
            enc = tokenizer(chunk, padding=True, truncation=True,
                            max_length=128, return_tensors="pt")
            with torch.no_grad():
                logits = model(**enc).logits
            probs = torch.softmax(logits, dim=-1)
            for row in probs.tolist():
                scores.append(max(-1.0, min(1.0, row[pos_i] - row[neg_i])))
        return scores
    except Exception:
        return None


def headlines_score(model_name: str, headlines):
    """(score, reason) for the research agent, or None -> VADER fallback."""
    texts = [h.get("title") for h in (headlines or [])
             if isinstance(h, dict) and h.get("title")]
    if not texts:
        return None
    scores = score_texts(texts, model_name)
    if not scores:
        return None
    return sum(scores) / len(scores), f"FinBERT {len(texts)} headlines"
