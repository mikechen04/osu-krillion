"""End-of-day scoring.

When a day is over (12 am Eastern = 9 pm Pacific), every player's answers are in. For each of the day's questions we count
how many players gave each answer, work out each answer's rarity (game/scoring.py, with an AI pass
from game/llm.py that may nudge a tier by one), then give every response its tier and points and
total each player's score. Players then watch the result on /results/.

`settle_day` is safe to call from several workers at once: creating the DayResult row is the claim.
It can be run by `manage.py settle_day`, the token-guarded /internal/settle/ URL (for a cron
pinger), or by the site itself: a once-a-minute background check, and also the first visit after the day ends.
"""

import logging
import threading
import time
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, close_old_connections, transaction
from django.db.models import Count, F, Sum

from . import clock, llm, scoring
from .models import AcceptedAnswer, Attempt, DayResult, Question, Response
from .tiers import tier_info

log = logging.getLogger(__name__)

STALE_AFTER = timedelta(minutes=10)


def unsettled_days() -> list:
    """Finished days that still have unscored attempts, oldest first."""
    return list(
        Attempt.objects.filter(settled=False, date__lt=clock.today())
        .order_by("date")
        .values_list("date", flat=True)
        .distinct()
    )


def _claim(day, force: bool) -> DayResult | None:
    result, created = DayResult.objects.get_or_create(date=day)
    if created:
        return result
    if force:
        DayResult.objects.filter(pk=result.pk).update(status=DayResult.Status.RUNNING, settled_at=None, started_at=clock.now())
        return result
    if result.status == DayResult.Status.DONE:
        # A late straggler (e.g. attempt created just before midnight) still gets scored.
        return result if Attempt.objects.filter(date=day, settled=False).exists() else None
    if clock.now() - result.started_at < STALE_AFTER:
        return None  # another worker is on it
    DayResult.objects.filter(pk=result.pk).update(started_at=clock.now())
    return result


def _plan_question(question: Question, use_llm: bool) -> tuple[dict[int, int], dict[int, int], str]:
    """-> (plays per answer id, final tier per answer id, method)"""
    counts = {
        row["matched"]: row["n"]
        for row in Response.objects.filter(question=question, matched__isnull=False, attempt__date=question.date)
        .values("matched")
        .annotate(n=Count("id"))
    }
    if not counts:
        return {}, {}, "rules"
    suggested = None
    method = "rules"
    if use_llm and not llm.llm_configured():
        method = "nokey"
    elif use_llm and len(counts) < 2:
        method = "solo"  # one distinct answer: nothing to compare, so the AI isn't asked
    elif use_llm:
        answers = {a.pk: a for a in question.answers.all()}
        base = scoring.baseline_tiers(counts)
        by_text = {answers[pk].text: pk for pk in counts if pk in answers}
        rows = sorted(((answers[pk].text, counts[pk]) for pk in by_text.values()), key=lambda r: (-r[1], r[0]))
        said = llm.suggest_tiers(question.prompt, rows, {answers[pk].text: base[pk] for pk in base if pk in answers})
        if said:
            suggested = {by_text[text]: tier for text, tier in said.items() if text in by_text}
        method = "llm" if suggested else "failed"
    tiers = scoring.final_tiers(counts, suggested)
    return counts, tiers, method


def _note(methods: set, use_llm: bool) -> str:
    """Why the AI wasn't used, in words staff can read. Empty when it was used or wasn't wanted."""
    if not use_llm or "llm" in methods:
        return ""
    if "failed" in methods:
        return "ai_failed"
    if "nokey" in methods:
        return "no_key"
    if "solo" in methods:
        return "nothing_to_compare"
    return ""


def settle_day(day, *, use_llm: bool = True, force: bool = False) -> DayResult | None:
    """Score `day`. Returns the DayResult, or None if the day isn't over / someone else has it."""
    if day >= clock.today() and not force:
        return None
    claim = _claim(day, force)
    if claim is None:
        return None

    questions = list(Question.objects.filter(date=day).prefetch_related("answers"))
    plans = {q.pk: _plan_question(q, use_llm) for q in questions}  # may call the LLM; no transaction held
    methods = {method for _, _, method in plans.values()}

    with transaction.atomic():
        # Anything still open belongs to a day that's over: it's a miss.
        Response.objects.filter(attempt__date=day, answered_at__isnull=True).update(
            answered_at=F("served_at"), timed_out=True
        )
        Attempt.objects.filter(date=day, finished_at__isnull=True).update(finished_at=clock.now())
        if force:  # re-scoring: start from a clean slate
            Response.objects.filter(attempt__date=day).update(tier=0, points=0)
        for question in questions:
            counts, tiers, _ = plans[question.pk]
            for answer in question.answers.all():
                plays, tier = counts.get(answer.pk, 0), tiers.get(answer.pk)
                if (answer.plays, answer.final_tier) != (plays, tier):
                    AcceptedAnswer.objects.filter(pk=answer.pk).update(plays=plays, final_tier=tier)
            for answer_id, tier in tiers.items():
                Response.objects.filter(question=question, matched_id=answer_id, attempt__date=day).update(
                    tier=tier, points=tier_info(tier).points
                )
        totals = {
            row["attempt"]: row["points"] or 0
            for row in Response.objects.filter(attempt__date=day).values("attempt").annotate(points=Sum("points"))
        }
        for attempt in Attempt.objects.filter(date=day):
            Attempt.objects.filter(pk=attempt.pk).update(score=totals.get(attempt.pk, 0), settled=True)
        players = Attempt.objects.filter(date=day).count()
        DayResult.objects.filter(date=day).update(
            status=DayResult.Status.DONE,
            settled_at=clock.now(),
            players=players,
            method="llm" if "llm" in methods else "rules",
            note=_note(methods, use_llm),
        )
    log.info("Settled %s: %s players", day, players)
    return DayResult.objects.get(date=day)


def settle_all(**kwargs) -> list:
    done = []
    for day in unsettled_days():
        if settle_day(day, **kwargs):
            done.append(day)
    return done


# --- lazy trigger ------------------------------------------------------------

_lock = threading.Lock()
_last_try = 0.0


def _worker():
    try:
        settle_all()
    except Exception:  # never let a scoring hiccup break page loads
        log.exception("Background settlement failed")
    finally:
        close_old_connections()
        _lock.release()


def kick() -> None:
    """Cheap check, called on page loads: if a finished day is waiting to be scored, start doing it in
    a background thread (at most once every 30 seconds per process)."""
    global _last_try
    if not settings.SETTLE_IN_BACKGROUND:
        return
    now = time.monotonic()
    if now - _last_try < 30:
        return
    _last_try = now
    try:
        if not unsettled_days():
            return
    except Exception:
        return
    if _lock.acquire(blocking=False):
        threading.Thread(target=_worker, daemon=True, name="settle-days").start()


_ticker_started = False


def tick() -> list:
    """One check: score every finished day that still has unscored players, and make sure today has its
    questions (picking random waiting ones if nothing was approved). Never raises."""
    try:
        from . import scheduling

        scheduling.ensure_day(clock.today(), allow_random=True)
        return settle_all() if unsettled_days() else []
    except Exception:
        log.exception("Scheduled settlement failed")
        return []
    finally:
        close_old_connections()


def _tick_forever():
    while True:
        time.sleep(60)
        tick()


def start_ticker() -> None:
    """Check once a minute whether a day has just ended, so scoring starts on time even if nobody is visiting.
    Safe with several workers: creating the DayResult row is the claim."""
    global _ticker_started
    if _ticker_started or not settings.SETTLE_IN_BACKGROUND:
        return
    _ticker_started = True
    threading.Thread(target=_tick_forever, daemon=True, name="settle-ticker").start()
