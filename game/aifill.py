"""Grow answer pools with the AI, a little at a time.

The staff "Add answers with AI" button calls `step()` again and again from the page. Each call asks the model
for one batch of new answers for one approved question, saves them, and says how far along we are. That keeps
every request short (it works on hosts that pause the server between requests) and lets staff stop any time.
Only approved questions that haven't been played yet are touched, and answers are only ever added.
"""

import random

from django.db.models import Count, Q

from . import clock, llm, pool
from .models import Question

TARGETS = (100, 300, 1000)
DEFAULT_TARGET = 100
MAX_POOL = 1000
BATCH = 40  # answers asked for per call; the model's reply is limited, so bigger batches get cut off
BATCH_GEMINI = 12  # smaller batches keep Gemini under the short request timeout
SHOWN = 120  # how many existing answers the model is shown (all of them would blow the token limit)
STALL_BELOW = 3  # a batch that adds fewer new answers than this counts as a stall
STALL_LIMIT = 3  # this many stalls in a row and the AI is considered out of ideas for the question


def _approved_and_unplayed():
    return Question.objects.filter(status=Question.Status.APPROVED).filter(
        Q(date__isnull=True) | Q(date__gte=clock.today())
    )


def clean_exclude(value) -> set[int]:
    """Accept a list/tuple of ids (or a single id) from JSON. Invalid entries are ignored."""
    if value is None:
        return set()
    if isinstance(value, (int, str)):
        value = [value]
    if not isinstance(value, (list, tuple, set)):
        return set()
    out: set[int] = set()
    for item in value:
        try:
            out.add(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _below(target: int, exclude: set[int] | None = None):
    qs = _approved_and_unplayed().annotate(n=Count("answers")).filter(n__lt=min(target, MAX_POOL))
    if exclude:
        qs = qs.exclude(pk__in=exclude)
    return qs


def _todo(target: int, retry_full: bool = False, exclude: set[int] | None = None):
    qs = _below(target, exclude)
    if not retry_full:
        qs = qs.filter(ai_stalls__lt=STALL_LIMIT)
    return qs


def _question_rows(qs, limit: int = 80) -> list[dict]:
    rows = []
    for q in qs.order_by("n", "id")[:limit]:
        rows.append(
            {
                "id": q.pk,
                "prompt": q.prompt,
                "size": q.n,
                "stuck": q.ai_stalls >= STALL_LIMIT,
            }
        )
    return rows


def overview(target: int, retry_full: bool = False, exclude: set[int] | None = None) -> dict:
    exclude = exclude or set()
    below = _below(target, exclude)
    all_below = _below(target)  # full list for the exclude picker (ignores current excludes)
    return {
        "total": _approved_and_unplayed().count(),
        "below": below.count(),  # questions with fewer than `target` answers (after excludes)
        "stuck": below.filter(ai_stalls__gte=STALL_LIMIT).count(),  # of those, ones the AI has run dry on
        "todo": _todo(target, retry_full, exclude).count(),
        "target": target,
        "excluded": len(exclude),
        "questions": _question_rows(all_below),
    }


def clean_target(value) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TARGET
    return value if value in TARGETS else DEFAULT_TARGET


def step(
    target: int,
    retry_full: bool = False,
    *,
    provider: dict | None = None,
    exclude: set[int] | None = None,
) -> dict:
    """One batch for one question. -> {"state": "working" | "retry" | "done", ...progress}"""
    target = clean_target(target)
    exclude = exclude or set()
    question = _todo(target, retry_full, exclude).order_by("n", "id").first()
    if question is None:
        return {"state": "done", **overview(target, retry_full, exclude)}

    rows, _ = pool.parse_pool(pool.pool_text(question))
    size = len(rows)
    batch = BATCH_GEMINI if (provider and llm._is_gemini(provider)) else BATCH
    want = min(batch, max(5, min(target, MAX_POOL) - size))
    shown = rows if size <= SHOWN else random.sample(rows, SHOWN)
    suggestions, via, err = llm.expand_pool_result(question.prompt, shown, want=want, extra=provider)
    if suggestions is None:
        # No answer from the model. Surface the real reason; page waits briefly then tries again.
        wait = 8 if err and "429" not in err else 25
        return {
            "state": "retry",
            "wait": wait,
            "question": question.prompt,
            "size": size,
            "error": err or "The AI didn't answer",
            **overview(target, retry_full, exclude),
        }

    merged, added = pool.merge_rows(rows, suggestions)
    if added:
        pool.add_rows(question, merged)
    stalled = added < STALL_BELOW
    stalls = question.ai_stalls + 1 if stalled else 0
    used_up = stalls >= STALL_LIMIT or len(merged) >= MAX_POOL
    if stalls != question.ai_stalls:
        Question.objects.filter(pk=question.pk).update(ai_stalls=stalls)
    return {
        "state": "working",
        "question": question.prompt,
        "size": len(merged),
        "added": added,
        "used_up": used_up,
        "via": via,
        **overview(target, retry_full, exclude),
    }
