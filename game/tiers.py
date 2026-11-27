"""Rarity tiers. Higher tier = rarer answer = more points. Tier 0 means "not on the list"."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Tier:
    level: int
    name: str
    points: int
    emoji: str
    rarity: str  # plain staff/player label: very common → very rare


TIERS = {
    0: Tier(0, "miss", 0, "⬛", "miss"),
    1: Tier(1, "osu chud", 10, "🟥", "very common"),
    2: Tier(2, "average player", 30, "🟨", "common"),
    3: Tier(3, "mechanically gifted", 60, "🟩", "uncommon"),
    4: Tier(4, "genetics abuser", 85, "🟦", "rare"),
    5: Tier(5, "gay", 100, "🟪", "very rare"),
}
MAX_TIER = 5
MAX_POINTS = TIERS[MAX_TIER].points

TIER_CHOICES = [
    (t.level, f"{t.rarity} · {t.name} · {t.points} pts") for t in TIERS.values() if t.level > 0
]


def tier_info(level: int) -> Tier:
    return TIERS[max(0, min(MAX_TIER, int(level)))]
