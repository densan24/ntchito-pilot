
"""Small provider adapter for Gemini and Anthropic-compatible models."""
from __future__ import annotations

import time
import requests
from app.config import Config


# After a free-tier quota error, stop calling the API for a while so the local
# heuristic/template fallback runs immediately instead of hanging every listing.
_cooldown_until = 0.0


def generate(cfg: Config, prompt: str, max_tokens: int = 1200) -> str:
    global _cooldown_until
    if time.time() < _cooldown_until:
        raise RuntimeError("Gemini quota cooldown active; using local fallback")

    if cfg.llm_provider == "gemini":
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{cfg.llm_model}:generateContent"
        )

        for attempt in range(2):
            try:
                r = requests.post(
                    url,
                    params={"key": cfg.llm_key},
                    json={
                        "contents": [
                            {"role": "user", "parts": [{"text": prompt}]}
                        ],
                        "generationConfig": {
                            "maxOutputTokens": max_tokens,
                            "temperature": 0.25,
                        },
                    },
                    timeout=(8, 20),
                )
            except requests.exceptions.Timeout:
                _cooldown_until = time.time() + 5 * 60
                raise RuntimeError("Gemini timed out (paused for 5m; local fallback active)")
            except requests.RequestException as exc:
                _cooldown_until = time.time() + 2 * 60
                raise RuntimeError(f"Gemini unreachable ({type(exc).__name__}); local fallback active")

            if r.status_code == 503 and attempt < 1:
                time.sleep(2)
                continue

            if r.status_code == 429:
                _cooldown_until = time.time() + 15 * 60
                raise RuntimeError("Gemini API error 429: quota exceeded (paused for 15m; local writer active)")

            if not r.ok:
                raise RuntimeError(
                    f"Gemini API error {r.status_code}: {r.text[:400]}"
                )

            data = r.json()
            return "".join(
                p.get("text", "")
                for p in data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [])
            ).strip()

    r = requests.post(
        cfg.llm_url,
        headers={
            "x-api-key": cfg.llm_key or "",
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": cfg.llm_model,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=120,
    )
    r.raise_for_status()

    return "".join(
        b.get("text", "")
        for b in r.json().get("content", [])
        if b.get("type") == "text"
    ).strip()
