"""Answer pools: the big list of answers a question accepts.

Staff edit a pool as plain text, one answer per line:

    Hidden | HD, hid
    Hard Rock | HR
    Flashlight

Everything before the `|` is the answer; after it are other spellings, separated by commas.
Nothing about rarity is set here. That is worked out after the day, from what players wrote.
"""

from __future__ import annotations

from django.db import transaction

from .matching import compact
from .models import AcceptedAnswer, Question

MAX_POOL = 300
MAX_TEXT = 100


def parse_pool(text: str) -> tuple[list[dict], list[str]]:
    """Text -> ([{"text", "aliases": [...]}], warnings). Duplicate answers are merged, and an alias
    that is also another answer's spelling is dropped, because it could not be matched fairly."""
    rows: list[dict] = []
    warnings: list[str] = []
    owner: dict[str, int] = {}  # compact spelling -> row index

    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if not line:
            continue
        answer, _, rest = line.partition("|")
        answer = answer.strip()[:MAX_TEXT]
        key = compact(answer)
        if not key:
            continue
        aliases = [a.strip()[:MAX_TEXT] for a in rest.split(",") if a.strip()]
        if key in owner:
            row = rows[owner[key]]
        else:
            row = {"text": answer, "aliases": []}
            owner[key] = len(rows)
            rows.append(row)
        for alias in aliases:
            akey = compact(alias)
            if not akey or akey == compact(row["text"]):
                continue
            if owner.get(akey, owner[key]) != owner[key]:
                warnings.append(f"“{alias}” was left out of “{answer}” because it is also an answer to “{rows[owner[akey]]['text']}”.")
                continue
            owner[akey] = owner[key]
            if alias.casefold() not in {a.casefold() for a in row["aliases"]}:
                row["aliases"].append(alias)
    if len(rows) > MAX_POOL:
        warnings.append(f"Only the first {MAX_POOL} answers were kept.")
        rows = rows[:MAX_POOL]
    return rows, warnings


def rows_to_text(rows: list[dict]) -> str:
    lines = []
    for row in rows:
        aliases = ", ".join(row.get("aliases") or [])
        lines.append(f"{row['text']} | {aliases}" if aliases else row["text"])
    return "\n".join(lines)


def pool_text(question: Question | None) -> str:
    if question is None or not question.pk:
        return ""
    return rows_to_text([{"text": a.text, "aliases": a.alias_list()} for a in question.answers.order_by("id")])


def merge_rows(existing: list[dict], extra: list[dict]) -> tuple[list[dict], int]:
    """Add `extra` answers to `existing` (never removing anything). Returns (rows, new answers added)."""
    merged, _ = parse_pool(rows_to_text(existing))
    by_key = {compact(r["text"]): r for r in merged}
    taken = {compact(s) for r in merged for s in [r["text"], *r["aliases"]]}
    added = 0
    for item in extra:
        key = compact(item["text"])
        if not key:
            continue
        if key in by_key:
            row = by_key[key]
        elif key in taken:
            continue
        else:
            row = {"text": item["text"], "aliases": []}
            merged.append(row)
            by_key[key] = row
            taken.add(key)
            added += 1
        for alias in item.get("aliases") or []:
            akey = compact(alias)
            if akey and akey not in taken:
                row["aliases"].append(alias)
                taken.add(akey)
    return merged, added


@transaction.atomic
def save_pool(question: Question, rows: list[dict]) -> int:
    """Make the question's answers match `rows`. Answers keep their identity (and players' matches)
    when their text is unchanged; an answer players already gave is never deleted. Returns count."""
    existing = {compact(a.text): a for a in question.answers.all()}
    wanted = set()
    for row in rows:
        key = compact(row["text"])
        wanted.add(key)
        aliases = "\n".join(row.get("aliases") or [])
        answer = existing.get(key)
        if answer is None:
            AcceptedAnswer.objects.create(question=question, text=row["text"], aliases=aliases)
        elif (answer.text, answer.aliases) != (row["text"], aliases):
            answer.text, answer.aliases = row["text"], aliases
            answer.save()
    for key, answer in existing.items():
        if key in wanted:
            continue
        from .models import Response

        if Response.objects.filter(matched=answer).exists():
            continue  # players already gave it; keep it so their results stay intact
        answer.delete()
    return question.answers.count()


@transaction.atomic
def add_rows(question: Question, rows: list[dict]) -> int:
    """Like save_pool but only ever adds (new answers in one bulk insert, new spellings on old ones).
    Used by the AI filler, which can add dozens of answers at a time. Returns how many answers were created."""
    existing = {compact(a.text): a for a in question.answers.all()}
    fresh = []
    for row in rows:
        key = compact(row["text"])
        aliases = "\n".join(row.get("aliases") or [])
        answer = existing.get(key)
        if answer is None:
            item = AcceptedAnswer(question=question, text=row["text"], aliases=aliases)
            item.refresh_keys()
            fresh.append(item)
        elif answer.aliases != aliases:
            answer.aliases = aliases
            answer.save()
    AcceptedAnswer.objects.bulk_create(fresh)
    return len(fresh)
