"""LLM helpers (Groq or any OpenAI-compatible chat API).

Two jobs:
  - staff: grow a question's answer pool (more answers plus other spellings players might type)
  - end of day: look at how many players gave each answer and suggest each answer's rarity tier
Every call has a plain fallback, so the site keeps working with no key or when the API is down.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import requests
from django.conf import settings

from .tiers import MAX_TIER

log = logging.getLogger(__name__)

RARITY_WORDS = {
    "very common": 1,
    "osu chud": 1,
    "chud": 1,
    "common": 2,
    "average": 2,
    "average player": 2,
    "uncommon": 3,
    "mechanically gifted": 3,
    "gifted": 3,
    "rare": 4,
    "genetics abuser": 4,
    "genetics": 4,
    "very rare": 5,
    "gay": 5,
    "veiny": 5,
}

# Longer phrases first so "very common" wins over "common".
_RARITY_PATTERNS = sorted(RARITY_WORDS.keys(), key=len, reverse=True)

_SPLIT = re.compile(
    r"""
    \s*(?:—+|–+|-+|:|\|)\s*   # em/en/hyphen dash, colon, pipe
    | \s*[(\[]\s*              # open paren/bracket (rarity inside)
    """,
    re.VERBOSE,
)


def parse_example_line(line: str) -> tuple[str, int | None]:
    """Split `HD — common` / `HD (common)` into (text, tier_or_None)."""
    raw = " ".join((line or "").split()).strip()
    if not raw:
        return "", None

    lower = raw.lower()
    for word in _RARITY_PATTERNS:
        # trailing " — rarity" / " - rarity" / " (rarity)" / " [rarity]"
        for sep in (" — ", " – ", " - ", " —", " –", " -", ": ", " | "):
            needle = f"{sep}{word}"
            if lower.endswith(needle):
                text = raw[: -len(needle)].strip(" -—–:|")
                return text, RARITY_WORDS[word]
        for open_c, close_c in (("(", ")"), ("[", "]")):
            suffix = f"{open_c}{word}{close_c}"
            if lower.endswith(suffix):
                text = raw[: -len(suffix)].strip()
                return text, RARITY_WORDS[word]

    # rarity alone after a split
    parts = _SPLIT.split(raw, maxsplit=1)
    if len(parts) == 2:
        left, right = parts[0].strip(), parts[1].strip(" )]")
        right_l = right.lower()
        for word in _RARITY_PATTERNS:
            if right_l == word or right_l.startswith(word):
                return left, RARITY_WORDS[word]
    return raw, None


# ---------------------------------------------------------------------------
# Calling the model
# ---------------------------------------------------------------------------


def llm_configured() -> bool:
    return bool(settings.LLM_API_KEY)


def _extract_json(text: str) -> Any:
    """Parse a JSON object out of a model reply, tolerating code fences and chatter."""
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    try:
        return json.loads(text)
    except ValueError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except ValueError:
            return None
    return None


def _chat_json(system: str, user: str, *, attempts: int = 3, timeout: int = 45, max_tokens: int = 4000) -> dict | None:
    """Ask for a JSON object. Retries, and falls back to a plain call if JSON mode is rejected.
    Returns None when there is no key or nothing usable came back (callers fall back)."""
    if not llm_configured():
        return None
    url = settings.LLM_BASE_URL.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {settings.LLM_API_KEY}", "Content-Type": "application/json"}
    for attempt in range(attempts):
        body: dict[str, Any] = {
            "model": settings.LLM_MODEL,
            "temperature": 0.2,
            "max_tokens": max_tokens,  # Groq counts this against the per-minute token limit, so keep it modest
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if "gpt-oss" in str(settings.LLM_MODEL):
            body["reasoning_effort"] = "low"  # less hidden "thinking", so replies are faster and use less quota
        if attempt == 0:  # JSON mode first; some models reject it intermittently, so later tries go without
            body["response_format"] = {"type": "json_object"}
        try:
            resp = requests.post(url, headers=headers, json=body, timeout=timeout)
            if resp.status_code == 429:
                log.warning("LLM rate limited (HTTP 429)")
                time.sleep(2 + attempt * 2)
                continue
            if resp.status_code >= 400:
                log.warning("LLM call failed with HTTP %s", resp.status_code)
                continue
            data = _extract_json(resp.json()["choices"][0]["message"]["content"])
        except (requests.RequestException, KeyError, IndexError, ValueError, TypeError):
            log.warning("LLM call errored", exc_info=True)
            continue
        if isinstance(data, dict):
            return data
    return None


def _clean(text: Any, limit: int = 100) -> str:
    return " ".join(str(text or "").split())[:limit]


# ---------------------------------------------------------------------------
# Staff: grow an answer pool
# ---------------------------------------------------------------------------

POOL_SYSTEM = (
    "You help write answer pools for an osu! (the rhythm game) trivia site. Players are shown a "
    "question that has many valid answers and type one from memory. Given the question and the "
    "answers already accepted, list more valid answers (real, well-known ones that fit the "
    "question) and, for each answer, other ways a player might spell or abbreviate it. "
    'Reply with JSON only: {"answers": [{"text": "...", "aliases": ["..."]}]}. '
    "Never repeat an existing answer. Do not invent things. Keep each answer short."
)


def expand_pool(prompt: str, existing: list[dict], want: int = 20) -> list[dict] | None:
    """Suggest extra answers. `existing` is [{"text", "aliases": [...]}]. Returns only NEW entries
    (plus extra aliases for existing ones under the same text), or None if the model is unavailable."""
    have = ", ".join(row["text"] for row in existing) or "(none yet)"
    data = _chat_json(
        POOL_SYSTEM,
        f"Question: {prompt}\nAlready accepted: {have}\nGive up to {want} more answers.",
        max_tokens=2800,
    )
    if not data or not isinstance(data.get("answers"), list):
        return None
    out: list[dict] = []
    for item in data["answers"]:
        if not isinstance(item, dict):
            continue
        text = _clean(item.get("text"))
        if not text:
            continue
        raw_aliases = item.get("aliases")
        aliases = [_clean(a) for a in raw_aliases] if isinstance(raw_aliases, list) else []
        out.append({"text": text, "aliases": [a for a in aliases if a and a.lower() != text.lower()][:8]})
    return out[: want * 2]


# ---------------------------------------------------------------------------
# End of day: suggest rarities
# ---------------------------------------------------------------------------

RARITY_SYSTEM = (
    "You score a daily circle!krillion question after the day is over. You are given how many players "
    "gave each accepted answer. Give each answer a rarity tier from 1 (very common) to 5 (very "
    "rare). The player counts matter most: the more players gave an answer, the more common it "
    "is. Use your own sense of how obscure an answer is only to break close calls. Answers with "
    "equal counts must get equal tiers and a more popular answer must never be rarer than a less "
    'popular one. Reply with JSON only: {"tiers": {"<answer text>": <1-5>}} including every answer.'
)


def suggest_tiers(prompt: str, rows: list[tuple[str, int]], baseline: dict[str, int]) -> dict[str, int] | None:
    """rows = [(answer text, players)]. Returns {answer text: tier} or None. The caller clamps and
    tidies it, so a bad reply can only ever nudge the rules, never override them."""
    lines = "\n".join(f"- {text}: {count} players (rule-of-thumb tier {baseline.get(text, '?')})" for text, count in rows)
    data = _chat_json(RARITY_SYSTEM, f"Question: {prompt}\nAnswers:\n{lines}")
    tiers = data.get("tiers") if data else None
    if not isinstance(tiers, dict):
        return None
    out: dict[str, int] = {}
    wanted = {text.casefold(): text for text, _ in rows}
    for key, value in tiers.items():
        text = wanted.get(str(key).casefold())
        try:
            tier = int(value)
        except (TypeError, ValueError):
            continue
        if text and 1 <= tier <= MAX_TIER:
            out[text] = tier
    return out or None