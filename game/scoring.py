"""Turning "how many players gave this answer" into a tier, at the end of the day.

Nothing is decided by hand. Every accepted answer in a question's pool is just an answer.
Once the day is over, the share of players who gave each answer sets its rarity: the more people
who wrote it, the more common it is, and the fewer, the rarer. Rarer answers score more.

`baseline_tiers` is the plain rule. The AI pass (game/llm.py) may nudge a tier by one step, and
`tidy_tiers` keeps the result fair: more popular answers are never rarer than less popular ones,
and answers with the same number of players always share a tier.
"""

import math

from .tiers import MAX_TIER

COMMON_SHARE = 0.5  # an answer given by half the players or more is "very common"
RARE_FLOOR = 0.01  # nothing is treated as rarer than "1 in 100 players"


def _value(share: float, rare: float) -> float:
    if rare >= COMMON_SHARE:
        return 1.0 if share >= COMMON_SHARE else float(MAX_TIER)
    clamped = min(max(share, rare), COMMON_SHARE)
    return 1 + (MAX_TIER - 1) * math.log(COMMON_SHARE / clamped) / math.log(COMMON_SHARE / rare)


def baseline_tiers(counts: dict[int, int]) -> dict[int, int]:
    """{answer_id: players who gave it} -> {answer_id: tier 1-5}. Answers nobody gave are left out."""
    given = {k: v for k, v in counts.items() if v > 0}
    total = sum(given.values())
    if total == 0:
        return {}
    # With few players, an answer only one person gave is as rare as it can possibly be.
    rare = max(RARE_FLOOR, 1.0 / total)
    return {k: max(1, min(MAX_TIER, int(_value(v / total, rare) + 0.5))) for k, v in given.items()}


def tidy_tiers(counts: dict[int, int], tiers: dict[int, int]) -> dict[int, int]:
    """Make tiers consistent with popularity (see module docstring)."""
    given = sorted((k for k in tiers if counts.get(k, 0) > 0), key=lambda k: (-counts[k], k))
    out: dict[int, int] = {}
    floor = 1
    index = 0
    while index < len(given):
        same = [k for k in given if counts[k] == counts[given[index]]]
        tier = max(floor, min(max(1, min(MAX_TIER, int(tiers[k]))) for k in same))
        for k in same:
            out[k] = tier
        floor = tier
        index += len(same)
    return out


def final_tiers(counts: dict[int, int], suggested: dict[int, int] | None = None) -> dict[int, int]:
    """Baseline, optionally nudged by `suggested` (at most one tier either way), then tidied."""
    base = baseline_tiers(counts)
    if not suggested:
        return tidy_tiers(counts, base)
    merged = {}
    for k, b in base.items():
        want = suggested.get(k)
        merged[k] = b if want is None else max(1, min(MAX_TIER, b + max(-1, min(1, int(want) - b))))
    return tidy_tiers(counts, merged)
