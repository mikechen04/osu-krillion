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

# Staff can paste a second OpenAI-compatible key in the UI. These presets fill base URL + model;
# anything else is "custom". Keys are never stored server-side — they ride along on each request.
# New AI Studio keys get HTTP 404 on Gemini 2.5 ("no longer available to new users").
GEMINI_DEFAULT_MODEL = "gemini-3.5-flash-lite"
GEMINI_MODEL_ALIASES = {
    "gemini-2.5-flash-lite": GEMINI_DEFAULT_MODEL,
    "gemini-2.5-flash": "gemini-3.8-flash",
    "gemini-2.5-pro": "gemini-3.1-pro-preview",
    "gemini-2.0-flash-lite": GEMINI_DEFAULT_MODEL,
    "gemini-2.0-flash": "gemini-3.8-flash",
    "gemini-1.5-flash": GEMINI_DEFAULT_MODEL,
    "gemini-1.5-pro": "gemini-3.1-pro-preview",
}

PROVIDER_PRESETS = {
    "gemini": {
        "label": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": GEMINI_DEFAULT_MODEL,
    },
    "openai": {"label": "OpenAI", "base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini"},
    "openrouter": {
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "openai/gpt-oss-20b:free",
    },
    "together": {"label": "Together", "base_url": "https://api.together.ai/v1", "model": "meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo"},
    "groq": {"label": "Groq", "base_url": "https://api.groq.com/openai/v1", "model": "openai/gpt-oss-20b"},
}


def _normalize_gemini_model(model: str) -> str:
    name = (model or "").strip()
    return GEMINI_MODEL_ALIASES.get(name, name) or GEMINI_DEFAULT_MODEL


def _provider(key: str, base_url: str, model: str) -> dict[str, str] | None:
    key = (key or "").strip()
    if not key:
        return None
    base = (base_url or "https://api.openai.com/v1").strip().rstrip("/") or "https://api.openai.com/v1"
    model = (model or "gpt-4o-mini").strip() or "gpt-4o-mini"
    if "generativelanguage.googleapis.com" in base or model.lower().startswith("gemini"):
        model = _normalize_gemini_model(model)
    return {"api_key": key, "base_url": base, "model": model}


def primary_provider() -> dict[str, str] | None:
    return _provider(settings.LLM_API_KEY, settings.LLM_BASE_URL, settings.LLM_MODEL)


def fallback_provider() -> dict[str, str] | None:
    """Optional second key from the environment (works alongside the primary / UI key)."""
    return _provider(
        getattr(settings, "LLM_FALLBACK_API_KEY", "") or "",
        getattr(settings, "LLM_FALLBACK_BASE_URL", "") or "https://api.openai.com/v1",
        getattr(settings, "LLM_FALLBACK_MODEL", "") or "gpt-4o-mini",
    )


def parse_extra_provider(payload: dict | None) -> dict[str, str] | None:
    """Pull a staff-supplied secondary provider out of a JSON body. Returns None if incomplete.

    Named presets (gemini, openai, …) lock base URL + model to the known-good values so a stale
    browser field can't send a dead model id. Only `custom` honours free-form URL/model.
    """
    if not isinstance(payload, dict):
        return None
    key = payload.get("api_key") or payload.get("llm_api_key") or ""
    if not str(key).strip():
        return None
    name = str(payload.get("provider") or "").strip().lower()
    preset = PROVIDER_PRESETS.get(name)
    if preset and name != "custom":
        return _provider(str(key), preset["base_url"], preset["model"])
    base = payload.get("base_url") or payload.get("llm_base_url") or ""
    model = payload.get("model") or payload.get("llm_model") or ""
    return _provider(str(key), str(base or ""), str(model or ""))


def provider_label(provider: dict[str, str]) -> str:
    """Short host name for status lines (never includes the key)."""
    host = provider.get("base_url", "").removeprefix("https://").removeprefix("http://").split("/")[0]
    return host or provider.get("model", "ai")


def providers(*, extra: dict[str, str] | None = None) -> list[dict[str, str]]:
    """Staff-pasted key first (so it actually gets used), then server primary, then env fallback."""
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for provider in (extra, primary_provider(), fallback_provider()):
        if not provider:
            continue
        stamp = (provider["base_url"], provider["api_key"])
        if stamp in seen:
            continue
        seen.add(stamp)
        out.append(provider)
    return out


def llm_configured(*, extra: dict[str, str] | None = None) -> bool:
    return bool(providers(extra=extra))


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


def _is_gemini(provider: dict[str, str]) -> bool:
    host = provider.get("base_url", "")
    model = str(provider.get("model", "")).lower()
    return "generativelanguage.googleapis.com" in host or model.startswith("gemini")


def _http_error_detail(resp: requests.Response) -> str:
    """Short, key-free reason from an error body."""
    try:
        payload = resp.json()
    except ValueError:
        text = (resp.text or "").strip().replace("\n", " ")
        return text[:160] or f"HTTP {resp.status_code}"
    err = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err, dict):
        msg = err.get("message") or err.get("status") or ""
        return f"HTTP {resp.status_code}: {msg}"[:200]
    if isinstance(err, str):
        return f"HTTP {resp.status_code}: {err}"[:200]
    return f"HTTP {resp.status_code}"


# Keep each staff HTTP request short: long multi-attempt chains get killed by the host/proxy and
# show up in the browser as a bare "NetworkError when attempting to fetch resource".
GEMINI_ATTEMPTS = 2
GEMINI_TIMEOUT = 18
GEMINI_MAX_TOKENS = 2048
DEFAULT_ATTEMPTS = 2
DEFAULT_TIMEOUT = 20
DEFAULT_MAX_TOKENS = 2800


def _call_profile(provider: dict[str, str], *, attempts: int, timeout: int, max_tokens: int) -> tuple[int, int, int]:
    """Concrete per-provider budgets (Gemini is stricter so the page request finishes cleanly)."""
    if _is_gemini(provider):
        return (
            min(attempts, GEMINI_ATTEMPTS),
            min(timeout, GEMINI_TIMEOUT),
            min(max_tokens, GEMINI_MAX_TOKENS),
        )
    return attempts, timeout, max_tokens


def _chat_one(provider: dict[str, str], system: str, user: str, *, attempts: int, timeout: int, max_tokens: int) -> tuple[dict | None, str]:
    """Ask one provider. Returns (data, error). Retries; drops JSON mode if rejected."""
    url = provider["base_url"] + "/chat/completions"
    headers = {"Authorization": f"Bearer {provider['api_key']}", "Content-Type": "application/json"}
    model = provider["model"]
    gemini = _is_gemini(provider)
    attempts, timeout, max_tokens = _call_profile(provider, attempts=attempts, timeout=timeout, max_tokens=max_tokens)
    last_error = ""
    for attempt in range(attempts):
        body: dict[str, Any] = {
            "model": model,
            "temperature": 0.2,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if "gpt-oss" in str(model):
            body["reasoning_effort"] = "low"  # less hidden "thinking", so replies are faster and use less quota
        elif gemini:
            # Concrete Gemini OpenAI-compat knobs. 3.x can't fully disable thinking; keep it minimal.
            body["reasoning_effort"] = "none" if model.startswith("gemini-2.5") else "minimal"
        # Gemini is happier without response_format (prompt already demands JSON). Others try JSON mode first.
        if not gemini and attempt == 0:
            body["response_format"] = {"type": "json_object"}
        try:
            resp = requests.post(url, headers=headers, json=body, timeout=timeout)
            if resp.status_code == 429:
                last_error = f"{provider_label(provider)} rate limited (HTTP 429)"
                log.warning("LLM rate limited (HTTP 429) at %s", provider["base_url"])
                time.sleep(0.4)  # brief pause then hand off / retry — don't burn the request budget
                continue
            if resp.status_code in (401, 403):
                last_error = f"{provider_label(provider)} {_http_error_detail(resp)}"
                log.warning("LLM auth failed with HTTP %s at %s", resp.status_code, provider["base_url"])
                return None, last_error  # bad key — don't burn retries
            if resp.status_code == 404 and gemini and model != GEMINI_DEFAULT_MODEL:
                # Stale model id in the browser (e.g. gemini-2.5-flash-lite) — swap and retry once.
                log.warning("LLM Gemini model %s 404; retrying as %s", model, GEMINI_DEFAULT_MODEL)
                model = GEMINI_DEFAULT_MODEL
                last_error = f"{provider_label(provider)} model not found; retrying {GEMINI_DEFAULT_MODEL}"
                continue
            if resp.status_code >= 400:
                last_error = f"{provider_label(provider)} {_http_error_detail(resp)}"
                log.warning("LLM call failed with HTTP %s at %s", resp.status_code, provider["base_url"])
                continue
            message = resp.json()["choices"][0]["message"]
            content = message.get("content") if isinstance(message, dict) else None
            if not content:
                last_error = f"{provider_label(provider)} returned an empty reply"
                log.warning("LLM empty content at %s", provider["base_url"])
                continue
            data = _extract_json(content)
            if not isinstance(data, dict):
                last_error = f"{provider_label(provider)} reply wasn't usable JSON"
                continue
            return data, ""
        except requests.Timeout:
            last_error = f"{provider_label(provider)} timed out after {timeout}s"
            log.warning("LLM timed out at %s after %ss", provider["base_url"], timeout)
            continue
        except (requests.RequestException, KeyError, IndexError, ValueError, TypeError) as exc:
            last_error = f"{provider_label(provider)} error: {exc.__class__.__name__}"
            log.warning("LLM call errored at %s", provider["base_url"], exc_info=True)
            continue
    return None, last_error or f"{provider_label(provider)} gave no usable reply"


def _chat_with_via(
    system: str,
    user: str,
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    timeout: int = DEFAULT_TIMEOUT,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    extra: dict[str, str] | None = None,
) -> tuple[dict | None, str, str]:
    """Ask for a JSON object. Tries each configured provider in turn (UI key first, then server).
    Returns (data, host_label, error)."""
    chain = providers(extra=extra)
    if not chain:
        return None, "", "No AI key configured"
    errors: list[str] = []
    for provider in chain:
        data, err = _chat_one(provider, system, user, attempts=attempts, timeout=timeout, max_tokens=max_tokens)
        if data is not None:
            return data, provider_label(provider), ""
        if err:
            errors.append(err)
    return None, "", " · ".join(errors)[:300]


def _chat_json(
    system: str,
    user: str,
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    timeout: int = DEFAULT_TIMEOUT,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    extra: dict[str, str] | None = None,
) -> dict | None:
    data, _via, _err = _chat_with_via(
        system, user, attempts=attempts, timeout=timeout, max_tokens=max_tokens, extra=extra
    )
    return data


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


def expand_pool(
    prompt: str,
    existing: list[dict],
    want: int = 20,
    *,
    extra: dict[str, str] | None = None,
) -> list[dict] | None:
    """Suggest extra answers. `existing` is [{"text", "aliases": [...]}]. Returns only NEW entries
    (plus extra aliases for existing ones under the same text), or None if the model is unavailable."""
    rows, _via, _err = expand_pool_result(prompt, existing, want=want, extra=extra)
    return rows


def expand_pool_result(
    prompt: str,
    existing: list[dict],
    want: int = 20,
    *,
    extra: dict[str, str] | None = None,
) -> tuple[list[dict] | None, str, str]:
    """Like expand_pool, plus host label and a short error when nothing usable came back."""
    have = ", ".join(row["text"] for row in existing) or "(none yet)"
    # Concrete budgets so one staff click can't hang long enough for the proxy to drop the socket.
    gemini = bool(extra and _is_gemini(extra))
    data, via, err = _chat_with_via(
        POOL_SYSTEM,
        f"Question: {prompt}\nAlready accepted: {have}\nGive up to {want} more answers.",
        attempts=GEMINI_ATTEMPTS if gemini else DEFAULT_ATTEMPTS,
        timeout=GEMINI_TIMEOUT if gemini else DEFAULT_TIMEOUT,
        max_tokens=GEMINI_MAX_TOKENS if gemini else DEFAULT_MAX_TOKENS,
        extra=extra,
    )
    if not data or not isinstance(data.get("answers"), list):
        return None, "", err or "The AI returned no answers list"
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
    return out[: want * 2], via, ""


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