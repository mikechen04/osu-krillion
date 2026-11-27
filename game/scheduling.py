"""Putting approved questions on days. Nobody schedules by hand: when a day needs questions,
the oldest approved ones that haven't been used yet are dropped into its empty slots."""

from datetime import date, timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count

from . import clock
from .models import Question

MIN_POOL = 3  # a question needs at least this many accepted answers before it can go live


def _usable():
    return Question.objects.filter(status=Question.Status.APPROVED, date__isnull=True)


def free_positions(day: date) -> list[int]:
    used = set(Question.objects.filter(date=day).values_list("position", flat=True))
    return [p for p in range(1, settings.QUESTIONS_PER_DAY + 1) if p not in used]


RANDOM_NOTE = "Picked at random: nothing was approved for this day."


def _place(question: Question, day: date, position: int, *, approve: bool = False) -> bool:
    try:
        with transaction.atomic():
            question.date, question.position = day, position
            fields = ["date", "position"]
            if approve:
                question.status = Question.Status.APPROVED
                question.notes = (question.notes + "\n" + RANDOM_NOTE).strip()
                fields += ["status", "notes"]
            question.save(update_fields=fields)
        return True
    except IntegrityError:  # another request took that slot first
        question.date = question.position = None
        return False


def ensure_day(day: date, *, allow_random: bool = False) -> int:
    """Fill empty slots on `day` from the approved queue. Returns how many were placed.

    With allow_random (used only for the day that is actually being played): if the approved queue runs out,
    the rest of the slots are filled with random questions that are still waiting for review (and have a big
    enough pool), which count as approved from then on. So the game never has an empty day."""
    free = free_positions(day)
    if not free:
        return 0
    placed = 0
    for question in _usable().prefetch_related("answers").order_by("created_at", "id"):
        if not free:
            break
        if question.answers.count() < MIN_POOL:
            continue
        if not _place(question, day, free[0]):
            free = free_positions(day)
            continue
        free.pop(0)
        placed += 1
    if free and allow_random:
        waiting = (
            Question.objects.filter(status=Question.Status.PENDING, date__isnull=True)
            .exclude(source="player")  # unreviewed player submissions are never auto-published
            .annotate(n=Count("answers"))
            .filter(n__gte=MIN_POOL)
            .order_by("?")
        )
        for question in waiting:
            if not free:
                break
            if _place(question, day, free[0], approve=True):
                free.pop(0)
                placed += 1
            else:
                free = free_positions(day)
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
