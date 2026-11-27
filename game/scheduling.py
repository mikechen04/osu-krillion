"""Putting approved questions on days. Nobody schedules by hand: when a day needs questions,
the oldest approved ones that haven't been used yet are dropped into its empty slots."""

from datetime import date, timedelta

from django.conf import settings
from django.db import IntegrityError, transaction

from . import clock
from .models import Question

MIN_POOL = 3  # a question needs at least this many accepted answers before it can go live


def _usable():
    return Question.objects.filter(status=Question.Status.APPROVED, date__isnull=True)


def free_positions(day: date) -> list[int]:
    used = set(Question.objects.filter(date=day).values_list("position", flat=True))
    return [p for p in range(1, settings.QUESTIONS_PER_DAY + 1) if p not in used]


def ensure_day(day: date) -> int:
    """Fill empty slots on `day` from the approved queue. Returns how many were placed."""
    free = free_positions(day)
    if not free:
        return 0
    placed = 0
    for question in _usable().prefetch_related("answers").order_by("created_at", "id"):
        if not free:
            break
        if question.answers.count() < MIN_POOL:
            continue
        try:
            with transaction.atomic():
                question.date, question.position = day, free[0]
                question.save(update_fields=["date", "position"])
        except IntegrityError:  # another request took that slot first
            question.date = question.position = None
            free = free_positions(day)
            continue
        free.pop(0)
        placed += 1
    return placed


def ensure_upcoming(days: int = 2) -> None:
    """Today plus the next few days, so the staff page can say how far ahead the queue reaches."""
    start = clock.today()
    for offset in range(days):
        ensure_day(start + timedelta(days=offset))


def queue_size() -> int:
    """Approved questions not yet placed on a day."""
    return _usable().count()


def days_covered() -> int:
    """How many full days (from today on) are already filled or can be filled from the queue."""
    n = settings.QUESTIONS_PER_DAY
    today = clock.today()
    placed = Question.objects.filter(date__gte=today, status=Question.Status.APPROVED).count()
    return (placed + queue_size()) // n


def next_unfilled_day() -> date:
    day = clock.today()
    for _ in range(366):
        if free_positions(day):
            return day
        day += timedelta(days=1)
    return day
