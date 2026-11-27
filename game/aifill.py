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
BATCH = 45  # answers asked for per call; the model's reply is limited, so bigger batches get cut off
SHOWN = 150  # how many existing answers the model is shown (all of them would blow the token limit)
STALL_BELOW = 4  # fewer new answers than this in a batch means the topic is used up


def _approved_and_unplayed():
    return Question.objects.filter(status=Question.Status.APPROVED).filter(
        Q(date__isnull=True) | Q(date__gte=clock.today())
    )


def _todo(target: int, retry_full: bool = False):
    qs = _approved_and_unplayed().annotate(n=Count("answers")).filter(n__lt=min(target, MAX_POOL))
    if not retry_full:
        qs = qs.filter(ai_full=False)
    return qs


def overview(target: int, retry_full: bool = False) -> dict:
    return {
        "total": _approved_and_unplayed().count(),
        "todo": _todo(target, retry_full).count(),
        "target": target,
    }


def clean_target(value) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TARGET
    return value if value in TARGETS else DEFAULT_TARGET


def step(target: int, retry_full: bool = False) -> dict:
    """One batch for one question. -> {"state": "working" | "retry" | "done", ...progress}"""
    target = clean_target(target)
    question = _todo(target, retry_full).order_by("n", "id").first()
    if question is None:
        return {"state": "done", **overview(target, retry_full)}

    rows, _ = pool.parse_pool(pool.pool_text(question))
    size = len(rows)
    want = min(BATCH, max(5, min(target, MAX_POOL) - size))
    shown = rows if size <= SHOWN else random.sample(rows, SHOWN)
    extra = llm.expand_pool(question.prompt, shown, want=want)
    if extra is None:
        # No answer from the model (busy, or out of quota for this minute). The page waits and tries again.
        return {"state": "retry", "wait": 20, "question": question.prompt, "size": size, **overview(target, retry_full)}

    merged, added = pool.merge_rows(rows, extra)
    if added:
        pool.add_rows(question, merged)
    used_up = added < STALL_BELOW or len(merged) >= MAX_POOL
    if used_up and not question.ai_full:
        Question.objects.filter(pk=question.pk).update(ai_full=True)
    elif not used_up and question.ai_full:
        Question.objects.filter(pk=question.pk).update(ai_full=False)
    return {
        "state": "working",
        "question": question.prompt,
        "size": len(merged),
        "added": added,
        "used_up": used_up,
        **overview(target, retry_full),
    }
