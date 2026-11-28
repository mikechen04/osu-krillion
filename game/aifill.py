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
SHOWN = 120  # how many existing answers the model is shown (all of them would blow the token limit)
STALL_BELOW = 3  # a batch that adds fewer new answers than this counts as a stall
STALL_LIMIT = 3  # this many stalls in a row and the AI is considered out of ideas for the question


def _approved_and_unplayed():
    return Question.objects.filter(status=Question.Status.APPROVED).filter(
        Q(date__isnull=True) | Q(date__gte=clock.today())
    )


def _below(target: int):
    return _approved_and_unplayed().annotate(n=Count("answers")).filter(n__lt=min(target, MAX_POOL))


def _todo(target: int, retry_full: bool = False):
    qs = _below(target)
    if not retry_full:
        qs = qs.filter(ai_stalls__lt=STALL_LIMIT)
    return qs


def overview(target: int, retry_full: bool = False) -> dict:
    below = _below(target)
    return {
        "total": _approved_and_unplayed().count(),
        "below": below.count(),  # questions with fewer than `target` answers
        "stuck": below.filter(ai_stalls__gte=STALL_LIMIT).count(),  # of those, ones the AI has run dry on
        "todo": _todo(target, retry_full).count(),
        "target": target,
    }


def clean_target(value) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TARGET
    return value if value in TARGETS else DEFAULT_TARGET


def step(target: int, retry_full: bool = False, *, provider: dict | None = None) -> dict:
    """One batch for one question. -> {"state": "working" | "retry" | "done", ...progress}"""
    target = clean_target(target)
    question = _todo(target, retry_full).order_by("n", "id").first()
    if question is None:
        return {"state": "done", **overview(target, retry_full)}

    rows, _ = pool.parse_pool(pool.pool_text(question))
    size = len(rows)
    want = min(BATCH, max(5, min(target, MAX_POOL) - size))
    shown = rows if size <= SHOWN else random.sample(rows, SHOWN)
    suggestions, via = llm.expand_pool_result(question.prompt, shown, want=want, extra=provider)
    if suggestions is None:
        # No answer from the model (busy, or out of quota for this minute). The page waits and tries again.
        return {"state": "retry", "wait": 25, "question": question.prompt, "size": size, **overview(target, retry_full)}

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
        **overview(target, retry_full),
    }
