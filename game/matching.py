"""Answer normalising and matching.

A typed answer is snapped to the closest accepted answer in the question's pool (exact spelling,
alias, small typo, or a clear near-match). Anything that is not clearly close to one answer is
rejected, so far-fetched guesses never get credited.
"""

import re
import unicodedata
from difflib import SequenceMatcher

MAX_ANSWER_LEN = 100
_LEADING_ARTICLE = re.compile(r"^(the|a|an)\s+")

# "Closest answer" stage: how similar (0-1) a guess must be to a pool entry, and how much
# better than the runner-up it has to be, before we snap to it.
CLOSE_RATIO = 0.84
CLOSE_MARGIN = 0.06
CLOSE_MIN_LEN = 5


def normalize(text: str) -> str:
    """Lowercase, strip accents and punctuation, collapse whitespace.
    "  Half-Time!! " -> "half time"."""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    text = "".join(c if c.isalnum() else " " for c in text)
    text = " ".join(text.split())
    return _LEADING_ARTICLE.sub("", text)


def compact(text: str) -> str:
    """Normalised and with spaces removed, so "double time" == "doubletime"."""
    return normalize(text).replace(" ", "")


def osa_distance(a: str, b: str, limit: int) -> int:
    """Edit distance where a swap of two neighbours counts as one edit.
    Returns limit + 1 as soon as it is clear the distance exceeds `limit`."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2 = None
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[-1]


def allowed_typos(target: str) -> int:
    """Short answers must be exact ("hd" is not "hr"); longer ones get 1-2 slips."""
    if target.isdigit() or len(target) <= 4:
        return 0
    return 1 if len(target) <= 8 else 2


def _closest(key: str, answers):
    """Best fuzzy candidate by similarity, or None if nothing is clearly closest."""
    if len(key) < CLOSE_MIN_LEN or key.isdigit():
        return None
    scores: dict[int, tuple[float, object]] = {}
    for answer in answers:
        for target in answer.match_keys:
            if len(target) < CLOSE_MIN_LEN or target.isdigit():
                continue
            if abs(len(target) - len(key)) > max(4, len(target) // 2):
                continue
            ratio = SequenceMatcher(None, key, target).ratio()
            if ratio > scores.get(answer.pk, (0.0, None))[0]:
                scores[answer.pk] = (ratio, answer)
    if not scores:
        return None
    ranked = sorted(scores.values(), key=lambda item: -item[0])
    best_ratio, best = ranked[0]
    if best_ratio < CLOSE_RATIO:
        return None
    if len(ranked) > 1 and best_ratio - ranked[1][0] < CLOSE_MARGIN:
        return None
    return best


def match_answer(raw: str, answers):
    """Return (matched_answer_or_None, normalised_text).

    `answers` need `.pk` and `.match_keys` (compact forms of the answer and its aliases).
    Exact matches win. Then a typo match, which only counts if exactly one answer is the
    closest. Then a clear near-match by overall similarity. Otherwise None (rejected)."""
    normalized = normalize(raw)
    key = normalized.replace(" ", "")
    if not key:
        return None, normalized

    for answer in answers:
        if key in answer.match_keys:
            return answer, normalized

    best = None
    best_answers = set()
    by_pk = {}
    for answer in answers:
        by_pk[answer.pk] = answer
        for target in answer.match_keys:
            limit = allowed_typos(target)
            if limit == 0:
                continue
            dist = osa_distance(key, target, limit)
            if dist > limit:
                continue
            if best is None or dist < best:
                best, best_answers = dist, {answer.pk}
            elif dist == best:
                best_answers.add(answer.pk)

    if best is not None and len(best_answers) == 1:
        return by_pk[next(iter(best_answers))], normalized
    if best is not None:
        return None, normalized  # tied typo between two answers: do not guess

    return _closest(key, answers), normalized
